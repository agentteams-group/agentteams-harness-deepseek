#!/usr/bin/env python3
"""Minimal Matrix channel loop for an AgentTeams-managed DSH worker."""

from __future__ import annotations

try:
    from autonomous_checks import tracks_native_activity
except ModuleNotFoundError as error:
    if error.name != "autonomous_checks":
        raise

    def tracks_native_activity(target):
        return target

from contextlib import nullcontext
import hashlib
import json
import os
import re
import signal
import shutil
import socket
import subprocess
import sys
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import uuid
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
from pathlib import Path

import yaml

from assistant_topics import TopicLifecycle, room_digest, remove_sessions, topic_owner
from bridge_state import BridgeState
from runtime_env import desired_model, deepseek_base_url, worker_environment
from worker_runtime_config import WORKER_CONFIG_REFRESH_SECONDS, refresh_worker_snapshot
from matrix_channel import (
    MatrixClient,
    matrix_events,
    matrix_transaction_id,
    outbox_transaction_key,
    text_events,
    visible_matrix_user_ids,
)

STOP = threading.Event()
try:
    from runtime_observability import event as trace_event
except ImportError:
    def trace_event(*args, **kwargs):
        pass  # Standalone packages can run without container logging.


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def runtime_section(path: Path, section: str) -> dict[str, str]:
    """Read scalar values from one top-level controller-generated YAML section."""
    values: dict[str, str] = {}
    active = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw == f"{section}:":
            active = True
            continue
        if active and raw and not raw.startswith(" "):
            break
        if not active or not raw.startswith("  ") or raw.startswith("    "):
            continue
        key, separator, value = raw.strip().partition(":")
        if separator:
            values[key] = value.strip().strip("'\"")
    return values


def runtime_matrix_context(runtime_path: Path, worker_name: str, matrix_domain: str) -> tuple[str, dict[str, str]]:
    member = runtime_section(runtime_path, "member")
    team = runtime_section(runtime_path, "team")
    own_user_id = member.get("matrixUserId") or f"@{worker_name}:{matrix_domain}"
    room_types: dict[str, str] = {}
    if member.get("personalRoomId"):
        room_types[member["personalRoomId"]] = "personal"
    if team.get("teamRoomId"):
        room_types[team["teamRoomId"]] = "team"
    return own_user_id, room_types


def runtime_agent_user_ids(runtime_path: Path) -> set[str]:
    """Read agent Matrix IDs from the controller-generated team.members list."""
    agent_roles = {"team_leader", "team-leader", "teamleader", "leader", "worker", "remote", "remote-member"}
    members: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    in_team = False
    members_indent: int | None = None
    item_indent: int | None = None

    for raw in runtime_path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))
        if raw == "team:":
            in_team = True
            continue
        if in_team and stripped and indent == 0:
            break
        if not in_team:
            continue
        if members_indent is None:
            if stripped == "members:":
                members_indent = indent
            continue

        if stripped.startswith("- ") and indent >= members_indent:
            if current is not None:
                members.append(current)
            current = {}
            item_indent = indent
            field = stripped[2:]
        elif current is not None and item_indent is not None and indent > item_indent:
            field = stripped
        else:
            if current is not None:
                members.append(current)
            break

        key, separator, value = field.partition(":")
        if separator:
            current[key.strip()] = value.strip().strip("'\"")
    else:
        if current is not None:
            members.append(current)

    return {
        member["matrixUserId"]
        for member in members
        if member.get("role", "").strip().lower().replace("_", "-") in agent_roles
        and member.get("matrixUserId")
    }


def source_agent_reply_user_id(event: dict[str, object], agent_user_ids: set[str], own_user_id: str) -> str:
    sender = str(event.get("sender") or "").strip()
    if sender != own_user_id and sender in agent_user_ids and event.get("auto_source_mention") is not True:
        return sender
    return ""


def manager_allowed_senders(runtime_path: Path, matrix_domain: str, policy_key="groupAllowExtra") -> set[str]:
    """Resolve the Controller-owned Manager allow-list without a YAML dependency."""
    allowed = {f"@{os.getenv('AGENTTEAMS_ADMIN_USER', 'admin')}:{matrix_domain}"}
    in_policy = False
    in_group = False
    for line in runtime_path.read_text(encoding="utf-8").splitlines():
        if line == "  channelPolicy:":
            in_policy = True
            continue
        if in_policy and line and not line.startswith("    "):
            break
        if not in_policy:
            continue
        if line.strip() == policy_key + ":":
            in_group = True
            continue
        if in_group:
            value = line.strip()
            if not value.startswith("- "):
                break
            allowed.add(value[2:].strip().strip("'\""))
    return allowed


def discover_manager_rooms(client, payload, rooms, own, runtime_path, domain):
    """Apply projected DM/group policy to verified Matrix room membership."""
    group = manager_allowed_senders(runtime_path, domain)
    direct = manager_allowed_senders(runtime_path, domain, "dmAllowExtra")
    transport = {"groupPolicy": "allowlist", "groupAllowFrom": list(group),
                 "dm": {"policy": "allowlist", "allowFrom": list(direct)}}
    # A newly created topic is joined by its assistant before its owner.
    # Reclassify dynamic rooms on membership changes instead of freezing "team".
    for room, data in payload.get("rooms", {}).get("join", {}).items():
        changes = data.get("state", {}).get("events", []) + data.get("timeline", {}).get("events", [])
        if any(e.get("type") == "m.room.member" for e in changes):
            if room != runtime_section(runtime_path, "member").get("personalRoomId"):
                rooms.pop(room, None)
    joined = managed_rooms(client, payload, rooms, own, transport)
    for room in joined:
        rooms.setdefault(room, "team")
    return {"personal": direct, "team": group}, group - direct


def reply_mention_user_ids(
    event: dict[str, object],
    text: str,
    agent_user_ids: set[str],
    own_user_id: str,
) -> list[str]:
    """Target the source Agent, plus any known Agent visibly named in the reply."""
    allowed = agent_user_ids - {own_user_id}
    mentioned = set(visible_matrix_user_ids(text, allowed))
    source_agent = source_agent_reply_user_id(event, agent_user_ids, own_user_id)
    if source_agent:
        mentioned.add(source_agent)
    return sorted(mentioned)


def safe_filename(value: str) -> str:
    leaf = value.replace("\\", "/").rsplit("/", 1)[-1].strip()
    leaf = re.sub(r"[\x00-\x1f<>:\"|?*]", "_", leaf)
    if leaf in ("", ".", ".."):
        leaf = "attachment.bin"
    return leaf[:180]


def workspace_subdirectory(workspace: Path, name: str, *, create: bool = False) -> tuple[Path, Path]:
    workspace_root = workspace.resolve()
    directory_path = workspace_root / name
    if create:
        directory_path.mkdir(parents=True, exist_ok=True)
    directory = directory_path.resolve()
    if not directory.is_relative_to(workspace_root):
        raise RuntimeError(f"Workspace {name} escapes the Workspace through a symbolic link")
    return workspace_root, directory


def materialize_attachment(
    event: dict[str, str],
    client: MatrixClient,
    workspace: Path,
    max_bytes: int,
) -> tuple[str, Path]:
    data, downloaded_type = client.download_media(event["mxc_url"], max_bytes)
    room_key = hashlib.sha256(event["room_id"].encode("utf-8")).hexdigest()[:16]
    event_key = hashlib.sha256(event["event_id"].encode("utf-8")).hexdigest()[:16]
    workspace_root, inbox = workspace_subdirectory(workspace, "inbox", create=True)
    destination = inbox / room_key / event_key / safe_filename(event.get("filename") or event["body"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    resolved = destination.resolve()
    if not resolved.is_relative_to(inbox) or not resolved.is_relative_to(workspace_root):
        raise RuntimeError("Matrix attachment path escapes the Workspace inbox")
    resolved.write_bytes(data)
    relative = resolved.relative_to(workspace_root).as_posix()
    mimetype = event.get("mimetype") or downloaded_type
    label = "图片" if event["kind"] == "image" else "文件"
    prompt = (
        f"Matrix 用户 {event['sender']} 发来一个{label}。"
        f"它已保存到 Workspace 相对路径 `{relative}`（类型 {mimetype}）。"
        "请读取这个文件并完成用户请求；需要回传的文件请写入 Workspace 的 `outbox/` 目录。"
    )
    if event.get("filename") and event["body"] != event["filename"]:
        prompt += "\nUser request: " + event["body"]
    return prompt, resolved


def snapshot_outbox(workspace: Path) -> dict[str, str]:
    outbox_path = workspace.resolve() / "outbox"
    if not outbox_path.exists():
        return {}
    _workspace_root, outbox = workspace_subdirectory(workspace, "outbox")
    snapshot: dict[str, str] = {}
    for path in sorted(outbox.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(outbox).as_posix()
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        snapshot[relative] = digest.hexdigest()
    return snapshot


def changed_outbox_files(workspace: Path, before: dict[str, str]) -> list[str]:
    after = snapshot_outbox(workspace)
    return sorted(relative for relative, digest in after.items() if before.get(relative) != digest)


def changed_outbox_transactions(workspace: Path, before: dict[str, str], room_id: str, event_id: str) -> dict[str, str]:
    return {
        relative: outbox_transaction_key(room_id, event_id, relative, digest)
        for relative, digest in snapshot_outbox(workspace).items()
        if before.get(relative) != digest
    }


def workspace_output_path(workspace: Path, relative: str) -> Path:
    workspace_root, outbox = workspace_subdirectory(workspace, "outbox")
    path = (outbox / Path(relative)).resolve()
    if not path.is_relative_to(outbox) or not path.is_relative_to(workspace_root):
        raise RuntimeError(f"Workspace output escapes outbox: {relative}")
    return path


def output_remote_path(worker_name: str, relative: str) -> str:
    prefix = required_env("AGENTTEAMS_STORAGE_PREFIX").rstrip("/")
    normalized = Path(relative).as_posix().lstrip("/")
    return f"{prefix}/agents/{worker_name}/workspace/outbox/{normalized}"


def sync_output_paths(worker_name: str, workspace: Path, relative_paths: list[str]) -> None:
    for relative in relative_paths:
        path = workspace_output_path(workspace, relative)
        if not path.is_file() or path.is_symlink():
            raise RuntimeError(f"Workspace output is unavailable: {relative}")
        mc("cp", str(path), output_remote_path(worker_name, relative))


def restore_output_paths(worker_name: str, workspace: Path, relative_paths: list[str]) -> None:
    for relative in relative_paths:
        path = workspace_output_path(workspace, relative)
        if path.is_file() and not path.is_symlink():
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        mc("cp", output_remote_path(worker_name, relative), str(path))
        if not path.is_file() or path.is_symlink():
            raise RuntimeError(f"Persisted Workspace output could not be restored: {relative}")


def send_output_paths(
    client: MatrixClient,
    room_id: str,
    event_id: str,
    workspace: Path,
    relative_paths: list[str],
    mentioned_user_ids: list[str] | None = None,
    auto_source_mention: bool = False,
    *,
    transaction_keys: dict[str, str] | None = None,
) -> list[Path]:
    sent: list[Path] = []
    for relative in sorted(relative_paths):
        path = workspace_output_path(workspace, relative)
        if not path.is_file() or path.is_symlink():
            raise RuntimeError(f"Workspace output is unavailable: {relative}")
        client.send_file(
            room_id,
            path,
            event_id,
            transaction_keys[relative] if transaction_keys is not None else f"{event_id}:file:{relative}",
            mentioned_user_ids,
            auto_source_mention,
        )
        sent.append(path)
    return sent


def send_workspace_outputs(
    client: MatrixClient,
    room_id: str,
    event_id: str,
    workspace: Path,
    before: dict[str, str],
    mentioned_user_ids: list[str] | None = None,
    auto_source_mention: bool = False,
) -> list[Path]:
    return send_output_paths(
        client,
        room_id,
        event_id,
        workspace,
        changed_outbox_files(workspace, before),
        mentioned_user_ids,
        auto_source_mention,
    )


def mc(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["mc", *args], check=check, text=True, capture_output=True)


def push_runtime_state(worker_name: str, state_path: Path) -> None:
    prefix = required_env("AGENTTEAMS_STORAGE_PREFIX").rstrip("/")
    mc("cp", str(state_path), f"{prefix}/agents/{worker_name}/runtime/{state_path.name}")


def refresh_runtime_config(worker_name: str, runtime_path: Path) -> bool:
    def validate(candidate):
        worker_environment(candidate, worker_name)
        _, rooms = runtime_matrix_context(candidate, worker_name, required_env("AGENTTEAMS_MATRIX_DOMAIN"))
        if not rooms:
            raise ValueError("updated runtime.yaml contains no personalRoomId or teamRoomId")
        return True

    try:
        return bool(refresh_worker_snapshot(runtime_path, required_env("AGENTTEAMS_STORAGE_PREFIX"), worker_name, validate))
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, yaml.YAMLError) as error:
        if not runtime_path.is_file():
            raise
        trace_event("runtime.config_refresh_failed", error_type=type(error).__name__)
        return False


SESSION_SYNC_LOCK = threading.Lock()
TOPICS = TopicLifecycle()


def sync_sessions(worker_name: str) -> None:
    with SESSION_SYNC_LOCK:
        dsh_home = Path(required_env("DSH_HOME"))
        sessions = dsh_home / "sessions"
        if not sessions.exists():
            return
        prefix = required_env("AGENTTEAMS_STORAGE_PREFIX").rstrip("/")
        mc("mirror", f"{sessions}/", f"{prefix}/agents/{worker_name}/.dsh/sessions/", "--overwrite")

def confirmed_task_handoffs(result, actor):
    common = Path(os.getenv("AGENTTEAMS_PLUGIN_DIR", "/opt/agentteams/plugins/teamharness")) / "mcp/common"
    if str(common) not in sys.path:
        sys.path.insert(0, str(common))
    import task_native
    return task_native.dispatched_receipts(result, actor, task_native.controller_json)


def flush_task_handoffs(worker, actor):
    home = os.getenv("DSH_HOME")
    if not home:
        return
    for path in (Path(home) / "sessions/.task-handoffs").glob("session-task-*.json"):
        try:
            pending = json.loads(path.read_text())
            session = pending["sessionId"]
            if not re.fullmatch(r"session-task-[0-9a-f]{32}", session) or session != path.stem:
                raise ValueError("Unexpected submitting session")
            result = pending["result"]
            confirmed = confirmed_task_handoffs(result, actor)
            if not confirmed:
                continue
            environment = {**os.environ, "TEAMHARNESS_DSH_SESSION_ID": session,
                           "TEAMHARNESS_DSH_CONFIRMED_HANDOFF": json.dumps({"pending": pending, "confirmed": confirmed})}
            subprocess.run(["agentteams-dsh", "记录已送达的任务交接"], env=environment, capture_output=True,
                           check=True, timeout=30)
            # Retain the pending facts until the updated native session has reached storage.
            sync_sessions(worker)
            sent = {json.loads(row["receiptId"])[1] for row in confirmed}
            result["assignments"] = [row for row in result.get("assignments", []) if row["eventId"] not in sent]
            if (result.get("notification") or {}).get("eventId") in sent:
                result.pop("notification")
            if result["assignments"] or result.get("notification"):
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(pending))
                temporary.replace(path)
            else:
                prefix = required_env("AGENTTEAMS_STORAGE_PREFIX").rstrip("/")
                mc("rm", f"{prefix}/agents/{worker}/.dsh/sessions/.task-handoffs/{path.name}")
                path.unlink()
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
            trace_event("task.handoff.deferred", session_id=path.stem, error=str(error)[:512])


def dsh_error_detail(stderr: str, returncode: int) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    for line in lines:
        if line.startswith("Error: dsh:") or line.startswith("dsh:"):
            return line
    for line in lines:
        if line.startswith(("Error:", "TypeError:", "SyntaxError:", "ReferenceError:")):
            return line
    useful = [line for line in lines if not line.startswith("Node.js v") and not line.startswith("command terminated")]
    return useful[-1] if useful else f"exit {returncode}"


@tracks_native_activity
def run_dsh(
    task: str,
    workspace: Path,
    timeout_seconds: int | None,
    *,
    session_id: str,
    resume: bool,
    event_id: str,
    attempt: int,
    poll_control=None,
    room_id: str = "",
    sender: str = "",
    source_event_ids: list[str] | None = None,
    identity: dict | None = None, source_key: str = "", attach_only: bool = False,
    protocol_meta: dict | None = None,
    prompt_origin: str = "",
    leader_intake: bool = False,
    compact: bool = False,
) -> str:
    environment = os.environ.copy()
    environment.pop("TEAMHARNESS_DSH_COMPACT", None)
    environment.pop("TEAMHARNESS_DSH_USAGE_PATH", None)
    if compact:
        environment["TEAMHARNESS_DSH_COMPACT"] = "true"
    if room_id and environment.get("DSH_HOME") and (compact or not (
            (protocol_meta or {}).get("teamharness_coordination") or (identity or {}).get("task_id"))):
        environment["TEAMHARNESS_DSH_USAGE_PATH"] = str(context_path(room_id))
    runtime_path = environment.get("TEAMHARNESS_RUNTIME_CONFIG")
    projection = worker_environment(Path(runtime_path), environment.get("AGENTTEAMS_WORKER_NAME", "")) if runtime_path else {}
    if projection:
        environment.update(projection)
    projected_gateway = "DEEPSEEK_BASE_URL" in projection
    if runtime_path and not projected_gateway:
        model, gateway = desired_model(Path(runtime_path))
        if model:
            environment["TEAMHARNESS_DSH_MODEL"] = model
        projected_gateway = not environment.get("DEEPSEEK_BASE_URL") and bool(
            gateway or environment.get("AGENTTEAMS_AI_GATEWAY_URL"))
        environment["DEEPSEEK_BASE_URL"] = deepseek_base_url(
            environment.get("DEEPSEEK_BASE_URL", ""),
            environment.get("AGENTTEAMS_AI_GATEWAY_URL", ""), gateway,
        )
    # The native DeepSeek adapter sends provider-specific thinking options that GPT rejects.
    if environment.get("TEAMHARNESS_DSH_MODEL", "").rsplit("/", 1)[-1].lower().startswith("gpt-"):
        environment.setdefault("DSH_MODEL_API", "openai-responses")
    elif projected_gateway:
        # Core projects OpenAI routes. Native DSH 0.3 uses /v1/messages.
        environment.setdefault("DSH_MODEL_API", "openai-completions")
    environment.pop("AGENTTEAMS_WORKER_GATEWAY_KEY", None)
    environment.update(
        {
            "TEAMHARNESS_DSH_SESSION_ID": session_id,
            "TEAMHARNESS_DSH_RESUME": "true" if resume else "false",
            "TEAMHARNESS_MATRIX_EVENT_ID": event_id,
            "AGENTTEAMS_RUN_ID": progress_run_id(identity, room_id, event_id),
            "TEAMHARNESS_DSH_ATTEMPT": str(attempt),
            "TEAMHARNESS_MATRIX_ROOM_ID": room_id,
            "TEAMHARNESS_MATRIX_SENDER": sender,
            "TEAMHARNESS_SESSION_SOURCE_EVENT_IDS": json.dumps(source_event_ids or [event_id]),
        }
    )
    if room_id and sender:
        native_event = event_id if event_id.startswith("$") else (source_event_ids or [event_id])[0]
        native_meta = {**(protocol_meta or {}), "room_id": room_id, "sender_id": sender, "event_id": native_event,
                       "agent_matrix_user_id": environment.get("AGENTTEAMS_MATRIX_USER_ID", "")}
        if len(source_event_ids or []) > 1 and not native_meta.get("teamharness_coordination"):
            native_meta["matrix_input_sources"] = [
                {"room_id": room_id, "sender_id": sender, "event_id": source} for source in source_event_ids]
        environment["TEAMHARNESS_NATIVE_TASK_CONTEXT"] = json.dumps({
            "role": environment.get("AGENTTEAMS_AGENT_ROLE", "worker"),
            "meta": native_meta,
        })
        if native_event.startswith("$") and not native_meta.get("teamharness_coordination"):
            environment["TEAMHARNESS_ARTIFACT_CONTEXT"] = json.dumps([room_id, native_event, str(workspace.resolve() / "outbox")])
    if identity:
        environment.update(TEAMHARNESS_EXECUTION_IDENTITY=json.dumps(identity), TEAMHARNESS_MATRIX_SOURCE_KEY=source_key,
            TEAMHARNESS_SOURCE_EVENT_ID=(source_event_ids or [""])[0], TEAMHARNESS_DSH_ATTACH_ONLY=str(attach_only).lower())
    if leader_intake:
        environment["TEAMHARNESS_LEADER_REPLY"] = json.dumps([room_id, native_event])
    trace_event("inference.begin", event_id=event_id, room_id=room_id, session_id=session_id, attempt=attempt, layer="agent_turn")
    try:
        if environment.get("AGENTTEAMS_DSH_PROMPT_ORIGIN_SIGNER"):
            from protected_dsh import protected_dsh
            revoked = threading.Event()
            with protected_dsh(environment, workspace, prompt_origin, revoked) as (command, uid):
                return _execute_dsh(task, workspace, timeout_seconds, environment, poll_control, event_id,
                                    session_id, command=command, uid=uid, revoke_prompt_origin=revoked.set)
        return _execute_dsh(task, workspace, timeout_seconds, environment, poll_control, event_id, session_id)
    except (OSError, subprocess.SubprocessError, RuntimeError, TimeoutError, InterruptedError) as error:
        # TimeoutExpired and CalledProcessError include the task in their command.
        detail = f"Agent turn timed out after {timeout_seconds}s" if isinstance(error, subprocess.TimeoutExpired) else str(error)
        if isinstance(error, subprocess.CalledProcessError):
            detail = f"Agent turn exited with code {error.returncode}"
        trace_event("inference.failed", event_id=event_id, room_id=room_id, session_id=session_id,
                    error_type=type(error).__name__, error=detail[:4096], layer="agent_turn")
        raise


class MissingNativeSession(RuntimeError):
    """The runner rejected a missing cache before admitting input or tools."""


class NativeOutputLimit(RuntimeError):
    """The native model stopped at its output limit, without a final answer."""


def _execute_dsh(task, workspace, timeout_seconds, environment, poll_control, event_id, session_id, *,
                 command=("agentteams-dsh",), uid=None, revoke_prompt_origin=None):
    from task_coordination import NotificationUnavailable
    from task_recovery import RecoveryUnavailable

    control_directory = tempfile.TemporaryDirectory(prefix="at-dsh-")
    if uid is not None:
        os.chown(control_directory.name, uid, 1000)
    else:
        environment["TEAMHARNESS_DSH_SKILL_ROOT"] = str(Path(control_directory.name) / "skills")
    control_path = str(Path(control_directory.name) / "control.sock")
    environment["TEAMHARNESS_DSH_CONTROL_SOCKET"] = control_path

    def steer(event):
        if revoke_prompt_origin:
            revoke_prompt_origin()
        try:
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(15)
                connection.connect(control_path)
                connection.sendall((json.dumps(event) + "\n").encode())
                response = b""
                while b"\n" not in response:
                    part = connection.recv(4096)
                    if not part:
                        raise RuntimeError("Native steering receipt was lost")
                    response += part
                receipt = json.loads(response)
                if receipt.get("retry"):
                    raise RecoveryUnavailable(receipt["error"])
                if receipt.get("error"):
                    raise RuntimeError(receipt["error"])
                return receipt["accepted"]
        except (FileNotFoundError, ConnectionRefusedError):
            return None  # Native startup/cleanup boundary; retain the input.

    process = subprocess.Popen(
        [*command, task],
        cwd=workspace,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout_seconds if timeout_seconds is not None else None
    try:
        while True:
            try:
                stdout, stderr = process.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                try:
                    if poll_control and poll_control(steer):
                        raise InterruptedError("Direct conversation stopped")
                except (NotificationUnavailable, RecoveryUnavailable):
                    # A pending receipt lookup is not a stop/reassignment signal.
                    # The durable cursor/input remains available on the next poll.
                    trace_event("control.poll.deferred", event_id=event_id, session_id=session_id)
                if STOP.is_set():
                    raise InterruptedError("Worker is shutting down")
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("DeepSeek Harness task timed out")
    finally:
        if process.poll() is None:
            # Native DSH disposes its profile and persists the room session on
            # SIGTERM. Reap the owned process group before acknowledging stop.
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.communicate(timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        control_directory.cleanup()
    for line in stderr.splitlines():
        if line.startswith('[agentteams-native-event] '):
            try:
                record = json.loads(line.partition('] ')[2])
                trace_event(record['event'], event_id=event_id, session_id=session_id, **record['fields'])
            except (ValueError, KeyError, TypeError):
                continue  # Diagnostic output must not invalidate the native result.
    trace_event("inference.end", event_id=event_id, session_id=session_id, exit_code=process.returncode,
                error=dsh_error_detail(stderr, process.returncode)[:4096] if process.returncode else None, layer="agent_turn")
    answer = stdout.strip()
    if process.returncode == 75:
        raise MissingNativeSession("DSH native session cache is missing")
    if process.returncode == 76:
        raise NativeOutputLimit("DeepSeek Harness model reached its output token limit")
    if process.returncode != 0:
        detail = dsh_error_detail(stderr, process.returncode)
        raise RuntimeError(f"DeepSeek Harness task failed: {detail}")
    if not answer:
        raise RuntimeError("DeepSeek Harness returned an empty answer")
    return answer


def native_session_digest(session_id):
    # DSH rc.2 uses one JSONL log beneath the session's encoded ID. Our
    # generated ASCII references use only literal, filename-safe characters.
    if not re.fullmatch(r"session-(?:task|message(?:-[0-9a-f]{32})?)-[0-9a-f]{32}", session_id):
        return None
    root = Path(required_env("DSH_HOME")) / "sessions"
    logs = [p for p in root.glob("*/" + session_id + "/session.jsonl*")
            if p.name in {"session.jsonl", "session.jsonl.zstd"} and p.is_file()]
    if len(logs) != 1:
        return None
    with logs[0].open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def progress_run_id(identity=None, room="", event_id=""):
    if identity and identity.get("task_id"):
        return f"deepseek:task:{identity['team_id']}:{identity['task_id']}:{identity['generation']}"
    if identity and identity.get("event_key"):
        return f"deepseek:message:{identity['event_key']}:{identity['generation']}"
    return f"deepseek:message:{room}:{event_id}"


def publish_task_reply(client, recovery, task, team, own_user_id, text):
    from worker_matrix_delivery import confirm_bound
    from worker_matrix_raw import publish_raw_saved

    identity = task["execution"]
    task_id = task["task_id"]
    def bind(checkpoint):
        saved = recovery.checkpoint(task_id, team, checkpoint)["execution"]
        confirm_bound(saved, identity, "deepseek-harness", checkpoint)
    run_id = progress_run_id({**identity, "task_id": task_id, "team_id": team})
    event_id = publish_raw_saved(client, task["room_id"], text, identity["checkpoint"], own_user_id, bind,
        content={"org.agentteams.progress_only": True, "org.agentteams.run_id": run_id,
                 "org.agentteams.run": {"version": "1", "run_id": run_id, "blocks": [{"type": "text", "text": text}]}},
        legacy_transaction_id=matrix_transaction_id)
    return recovery.delivered(task_id, team, event_id)


def task_stopped(recovery, task_id, team, source):
    from task_recovery import RecoveryUnavailable
    try:
        task = recovery.current(task_id, team)
    except RecoveryUnavailable:
        return False
    if not task:
        return True
    current = task.get("execution") or {}
    return current.get("state") in {"cancelled", "released"} or any(
        current.get(k) != source[k] for k in ("runtime", "instance_id", "process_id", "generation"))


def report_task_stop(identity):
    common = Path(os.getenv("AGENTTEAMS_PLUGIN_DIR", "/opt/agentteams/plugins/teamharness")) / "mcp/common"
    if str(common) not in sys.path:
        sys.path.insert(0, str(common))
    from task_cli import run
    from task_receipt import task_receipt

    result = run({"action": "submit", "taskId": identity["task_id"], "team": identity["team_id"],
                  "status": "BLOCKED", "summary": "An authorized operator stopped the current execution."})
    return (task_receipt(result, identity["task_id"], "submit") is not None
            and result["task"].get("resultStatus") == "BLOCKED")


def media_steer(native, client, room, workspace):
    """Use ordinary inbox file handling before the native input can be consumed."""
    def steer(event):
        if event.get("kind") in {"image", "file"}:
            try:
                prompt, _ = materialize_attachment({**event, "room_id": room}, client, workspace,
                    int(os.getenv("AGENTTEAMS_MATRIX_ATTACHMENT_MAX_BYTES", 25 * 1024 * 1024)))
            except (OSError, RuntimeError, ValueError):
                return False
            event = {**event, "body": prompt}
        return native(event)
    return steer


def poll_group_steers(group, pending, steer):
    while pending:
        control = pending[0]
        if control["action"] == "stop":
            return pending.pop(0)
        try:
            accepted = steer({**control, "source_key": control["key"]})
        except Exception:
            # The native turn may have received the input before its receipt failed.
            control["outcome_unknown"] = True
            raise
        if accepted is None:
            break
        pending.pop(0)
        if accepted:
            group.settle(control, "accepted", "")
        else:
            reject_group_steer(group, control)


def reject_group_steer(group, control):
    group.settle(control, "rejected", "run_ended" if control.get("outcome_unknown") else "run_ending")


class TaskRoomControls:
    def __init__(self, client, room, sender, identity):
        self.client, self.room, self.sender, self.identity = client, room, sender, identity
        self.group = self.stop = None
        self.pending = []
        self.next_start = 0

    def poll(self, steer):
        if not self.group and time.monotonic() >= self.next_start and find_spec("group_matrix"):
            from group_matrix import GroupRun
            self.next_start = time.monotonic() + 2
            self.group = GroupRun.start("deepseek-harness", self.room, self.sender, progress_run_id(self.identity),
                                        request=lambda *args: self.client.request(*args, timeout=5), task=self.identity, steer_media=True)
        if not self.group:
            return False
        self.pending.extend(self.group.poll())
        self.stop = poll_group_steers(self.group, self.pending, steer)
        return self.stop is not None

    def close(self, status):
        if self.group:
            for control in self.pending:
                reject_group_steer(self.group, control)
            self.group.close(status)


def task_needs_delivery(task, checkpoint):
    if checkpoint.get("delivery") == "pending":
        return True
    # An amended assignment can submit from a Matrix message turn. That turn
    # acknowledges the message, but only the Task claim can recover the saved
    # report and publish the device-bound reply that releases the handoff.
    handoff = task.get("task_handoff") or {}
    return bool(task["status"] == "completed" and task.get("result_path")
                and handoff.get("awaitingReply") is True
                and task.get("submission_id") and handoff.get("submissionId") == task["submission_id"]
                and not checkpoint.get("result") and not checkpoint.get("delivery")
                and (checkpoint.get("operation") or {}).get("state") != "started")


def recover_tasks(client, state, worker_name, workspace, timeout_seconds, own_user_id, admitted,
                  *, source_events=(), recovery=None, snapshot=None, on_scan=None, poll_supplements=None):
    from task_recovery import Recovery, RecoveryConflict, enabled
    from worker_matrix_state import WorkerMatrix
    from worker_sessions import WorkerSessions
    if not enabled():
        return
    if recovery is None:
        recovery = Recovery(device_delivery=True)
        WorkerMatrix("deepseek-harness", recovery=recovery).start()
    sessions = WorkerSessions("deepseek-harness", recovery=recovery)
    snapshot = snapshot or recovery.discover()
    claims = []
    for entry in snapshot["tasks"]:
        task_id, team = entry["task"]["task_id"], entry["team_id"]
        try:
            claimed = recovery.claim(snapshot, entry)
        except RecoveryConflict:
            continue
        from runtime_control import retired_task_runs, retired_run_delivered
        for ending in retired_task_runs(team, claimed['task'], recovery.process):
            ending_event = client.send_content(ending['room_id'], ending['content'], ending['transaction'])
            retired_run_delivered(recovery.process, ending['transaction'], ending_event)
        claims.append((task_id, team, claimed))
    if on_scan:
        on_scan()
    for task_id, team, claimed in claims:
        task = claimed["task"]
        if task["execution"]["state"] == "needs_verification":
            continue
        if (task["execution"]["state"] != "active" or task["execution"]["runtime"] != "deepseek-harness"
                or task["execution"]["instance_id"] != snapshot["instance_id"]
                or task["execution"]["process_id"] != recovery.process):
            continue
        cp = task["execution"].get("checkpoint") or {}
        if cp.get("delivery") == "pending":
            publish_task_reply(client, recovery, task, team, own_user_id, claimed["saved_result"])
            task = recovery.current(task_id, team)
            if task is None:
                continue
        admission = (team, task_id, task["execution"]["generation"])
        if task["status"] in {"submitted", "completed"}:
            continue
        key = team + "/" + task_id
        work = {"kind": "task", "team_id": team, "task_id": task_id}
        view = sessions.load(work)
        if view["generation"] != admission[2] or view["checkpoint_digest"] != recovery.digest(cp or None):
            continue
        cached = (view.get("cache") or {}).get("native_ref", "")
        resume = sessions.usable(view, cached, native_session_digest(cached)) if cached else False
        session_id = cached if resume else "session-task-" + uuid.uuid4().hex
        source = next((event for event in source_events
            if event.get("room_id") == task["room_id"]
            and event.get("coordination_session", "").startswith("coordination-task:" + task_id + ":")), None)
        attach_only = admission in admitted
        source_key = (source or {}).get("source_key", "")
        if attach_only and not (source_key and resume):
            continue
        event_id = "recovery:" + key + ":" + str(admission[2])
        kwargs = {"session_id": session_id, "resume": resume, "event_id": event_id, "attempt": 1,
            "room_id": task["room_id"], "sender": source["sender"] if source else own_user_id,
            "source_event_ids": [source["event_id"]] if source else [],
            "protocol_meta": (source or {}).get("_task_protocol_meta") or {"otel_carrier": (source or {}).get("otel_carrier", {})},
            "poll_control": lambda steer: (task_stopped(recovery, task_id, team, task["execution"])
                or bool(poll_supplements and poll_supplements(task, team, steer))),
            "source_key": source_key, "attach_only": attach_only, "identity": {"team_id": team, "task_id": task_id,
                **{field: task["execution"][field] for field in ("generation", "instance_id", "process_id")}}}
        # Keep native file permissions scoped to this assigned Task, matching
        # the taskDirectory returned by TeamHarness ACK.
        tasks_root = (Path(os.getenv("TEAMHARNESS_SHARED_DIR") or workspace.parent / "shared") / "tasks").resolve()
        task_workspace = (tasks_root / task_id).resolve()
        if not task_workspace.is_relative_to(tasks_root) or task_workspace == tasks_root:
            raise ValueError("Task directory escapes the assigned tasks root")
        task_workspace.mkdir(parents=True, exist_ok=True)
        if attach_only:
            run_dsh("", task_workspace, timeout_seconds, **kwargs)
            sync_sessions(worker_name)
            digest = native_session_digest(session_id)
            if digest:
                sessions.remember(work, view, task["execution"], session_id, digest, int(time.time()) + 86400)
            continue
        controls = TaskRoomControls(client, task["room_id"], kwargs["sender"], kwargs["identity"])
        kwargs["poll_control"] = lambda steer: (task_stopped(recovery, task_id, team, task["execution"])
            or controls.poll(media_steer(steer, client, task["room_id"], task_workspace))
            or bool(poll_supplements and poll_supplements(task, team, media_steer(steer, client, task["room_id"], task_workspace))))
        text = recovery.resume_text({**task, "team_id": team, "spec": claimed["spec"]})
        # Reserve before execution. An unknown tool failure must not enter the
        # ordinary Matrix event retry loop or start another turn in this boot.
        admitted.add(admission)
        control_status = "failed"
        try:
            try:
                answer = run_dsh(text, task_workspace, timeout_seconds, **kwargs)
            except MissingNativeSession:
                if not resume:
                    raise
                session_id = "session-task-" + uuid.uuid4().hex
                kwargs.update(session_id=session_id, resume=False)
                answer = run_dsh(text, task_workspace, timeout_seconds, **kwargs)
            sync_sessions(worker_name)
            saved, answer = recovery.prepare_reply(task_id, team, answer)
            control_status = "completed"
        except InterruptedError:
            if not controls.stop:
                recovery.interrupted(task_id, team)
                raise
            if not report_task_stop(kwargs["identity"]):
                controls.group.settle(controls.stop, "rejected", "task_report_unconfirmed")
                raise RecoveryConflict("Interrupted Task report could not be confirmed")
            controls.group.settle(controls.stop, "stopped")
            control_status = "stopped"
            continue
        except NativeOutputLimit:
            # The native runner already continued from the saved session once.
            # Leave the verified checkpoint for a later explicit continuation.
            raise
        except TimeoutError:
            # Re-reading the same inputs creates new tool receipt IDs; it is
            # not evidence of useful progress that can reset this retry budget.
            point = (team, task_id)
            retries = getattr(recovery, "_closed_turn_retries", None)
            if retries is None:
                retries = recovery._closed_turn_retries = set()
            if point not in retries and recovery.release_failed_turn({"task_id": task_id, "team_id": team,
                    **{field: task["execution"][field] for field in ("generation", "instance_id", "process_id")}}):
                retries.add(point)
            raise
        except Exception:
            recovery.interrupted(task_id, team)
            raise
        finally:
            controls.close(control_status)
        cp = saved["execution"]["checkpoint"]
        if cp.get("delivery") != "delivered":
            saved = publish_task_reply(client, recovery, {**task, "execution": saved["execution"]}, team, own_user_id, answer)
        digest = native_session_digest(session_id)
        current = saved.get("task") or recovery.current(task_id, team)
        if digest and current and current["status"] == "in_progress":
            view = sessions.load(work)
            if view["checkpoint_digest"] == recovery.digest(saved["execution"]["checkpoint"]):
                sessions.remember(work, view, task["execution"], session_id, digest, int(time.time()) + 86400)


def managed_matrix_event(source, room_types, own, agents, transport):
    """Apply the projected sender policy before persisting actionable inputs."""
    from task_coordination import IgnoredNotification, notification

    room, raw = source["room_id"], source["input"]
    content, sender = raw.get("content") or {}, raw.get("sender")
    if not sender or (raw.get("unsigned") or {}).get("redacted_because"):
        return None
    if raw.get("type") == "org.agentteams.coordination" and "org.agentteams.coordination" not in content:
        return None
    if "org.agentteams.coordination" in content:
        try:
            packet = notification(content, room, sender, own, event_id=source["event_id"])
        except IgnoredNotification:
            return None
        meta = packet["meta"]["teamharness_coordination"]
        packet["meta"] = {**packet["meta"], "otel_carrier": content.get("com.agentteams.trace", {})}
        if meta["kind"] == "task_assigned":
            return "task_notification", meta["task_id"], {"coordination_session": packet["session_id"], "body": packet["text"], "_task_protocol_meta": packet["meta"]}
        return "message", None, {"coordination_session": packet["session_id"], "body": packet["text"], "_task_protocol_meta": packet["meta"]}
    if room not in room_types:
        return None
    if content.get("org.agentteams.progress_only") or sender == own:
        return None
    personal = room_types[room] == "personal"
    policy = (transport.get("dm") or {}).get("policy") if personal else transport.get("groupPolicy")
    allow = (transport.get("dm") or {}).get("allowFrom", []) if personal else transport.get("groupAllowFrom", [])
    if policy == "disabled" or (policy and policy != "open" and sender not in allow and "*" not in allow):
        return None
    from leader_room_input import is_leader_intake
    if is_leader_intake(source):
        return "message", None, {"body": content["body"], "_leader_intake": True,
                                 "otel_carrier": content.get("com.agentteams.trace", {})}
    event = {**raw, "event_id": source["event_id"]}
    batch = {"rooms": {"join": {room: {"timeline": {"events": [event]}}}}}
    parsed = matrix_events(batch, room_types, own, agents)
    if not parsed:
        return None
    native = parsed[0]
    if "execution_control" in native or "answer" in native or re.sub(r"^(?:@\S+\s+)+", "", native["body"]).startswith("/agentteams-approval "):
        return "control", None, native
    return "message", None, native


def quiet_phase_receipt(source):
    meta = source.get("_task_protocol_meta")
    packet = meta.get("teamharness_coordination") if isinstance(meta, dict) else None
    if not isinstance(packet, dict) or packet.get("kind") not in ("handoff", "task_submitted"):
        return None
    event = packet.get("id")
    if not isinstance(event, str) or not re.fullmatch("[0-9a-f]{32}", event):
        return None
    return json.dumps({"phase": event, "matrixEventId": source["event_id"], "status": "settled"}, separators=(",", ":"))


def phase_settled(source, matrix, identity):
    event = source["_task_protocol_meta"]["teamharness_coordination"]["id"]
    status = matrix.recovery.request("POST", "coordination/events/" + event + "/phase",
        {"action": "begin", "native_event_id": source["event_id"], "process_id": identity["process_id"]})
    return status.get("settled") is True


def deliver_managed_message(client, matrix, claim, source, own, agents):
    from worker_matrix_delivery import confirm_bound
    from worker_matrix_raw import publish_raw_saved

    identity, text = claim["identity"], claim["saved_result"]
    packet = (source.get("_task_protocol_meta") or {}).get("teamharness_coordination") or {}
    if packet.get("kind") == "main_task_ready" and text.strip() == "NO_REPLY":
        # Retry the saved delivery, never replay inference after an uncertain RPC.
        from task_recovery import RecoveryUnavailable
        status = matrix.recovery.request("POST", "coordination/events/" + packet["id"] + "/phase",
            {"action": "retry", "native_event_id": source["event_id"], "process_id": identity["process_id"]})
        if not any(status.get(k) is True for k in ("settled", "retry_queued", "reused", "replaced", "failed")):
            raise RecoveryUnavailable("Task closure has no confirmed disposition")
        return matrix.message_complete(identity)
    if source.get("_leader_intake") or packet.get("kind") == "task_persist":
        from leader_room_input import quiet_leader_result
        if quiet_leader_result(text):
            return matrix.message_complete(identity)
    if text == quiet_phase_receipt(source):
        if not phase_settled(source, matrix, identity):
            from task_recovery import RecoveryConflict
            raise RecoveryConflict("Saved quiet phase no longer matches the controller state")
        return matrix.message_complete(identity)
    if source.get("coordination_session", "").startswith("coordination-assistant:"):
        return matrix.message_cancel(identity)
    content = {"m.relates_to": {"m.in_reply_to": {"event_id": source["event_id"]}}}
    relation = (claim["input"]["input"]["content"].get("m.relates_to") or {})
    if relation.get("rel_type") == "m.thread" and relation.get("event_id"):
        content["m.relates_to"].update(rel_type="m.thread", event_id=relation["event_id"])
    if packet.get("kind") == "task_persist":
        content.pop("m.relates_to", None)
    elif source.get("coordination_session"):
        content["org.agentteams.progress_only"] = True
    else:
        mentions = reply_mention_user_ids(source, text, agents, own)
        if mentions:
            content["m.mentions"] = {"user_ids": mentions}
        if source_agent_reply_user_id(source, agents, own):
            content["com.agentteams.auto_source_mention"] = True
    def bind(checkpoint):
        saved = matrix.message_checkpoint(identity, checkpoint)
        confirm_bound(saved["execution"], identity, "deepseek-harness", checkpoint)
    content["org.agentteams.run_id"] = progress_run_id(identity)
    event = publish_raw_saved(client, source["room_id"], text, claim["execution"]["checkpoint"],
                              own, bind, content=content, legacy_transaction_id=matrix_transaction_id)
    return matrix.message_delivered(identity, event)


def recover_message(client, matrix, sessions, source, own, agents, worker, workspace, timeout, *, admit,
                    poll_control=None, prompt_origin=""):
    from task_recovery import RecoveryConflict
    from worker_matrix_raw import raw_room_history, require_unencrypted_room, room_history_context

    key = source["source_key"]
    claim = matrix.message_claim(key)
    mode, identity = claim["recovery"], claim["identity"]
    if mode == "deliver":
        return deliver_managed_message(client, matrix, claim, source, own, agents)
    if mode != "resume":
        return
    work = {"kind": "message", "event_key": key}
    view = sessions.load(work)
    if view["generation"] != identity["generation"] or view["checkpoint_digest"] != claim["checkpoint_digest"]:
        raise RecoveryConflict("Message checkpoint changed before session admission")
    cached = (view.get("cache") or {}).get("native_ref", "")
    reuse = bool(cached and sessions.usable(view, cached, native_session_digest(cached)))
    ref = cached if reuse else "session-message-" + room_digest(source["room_id"])[:32] + "-" + uuid.uuid4().hex
    control = source.get("_task_protocol_meta", {}).get("teamharness_coordination", {})
    task_control = control.get("kind") in {"handoff", "task_submitted", "main_task_ready", "assistant_digest", "task_persist"}
    task = source["body"] if task_control else claim["resume_text"]
    leader_intake = source.get("_leader_intake", False)
    if leader_intake:
        from leader_room_input import triage_prompt
        task = triage_prompt(source["room_id"], source["event_id"], task)
    checkpoint = claim["execution"].get("checkpoint")
    if task_control and checkpoint:
        task += "\nResume from the saved execution checkpoint without repeating completed operations:\n" + json.dumps(checkpoint, ensure_ascii=False)
    if source["kind"] != "text":
        prompt, _ = materialize_attachment(source, client, workspace, int(os.getenv("AGENTTEAMS_MATRIX_ATTACHMENT_MAX_BYTES", 25 * 1024 * 1024)))
        task += "\n" + prompt
    group = None
    group_stop = None
    direct_stop = False
    direct = poll_control is not None
    direct_recovery = direct and matrix.load().get("group_control_recovery") is True
    if direct_recovery:
        matrix.group_run(source["event_id"], "start", room_id=source["room_id"], controllers=[source["sender"]])
    if direct:
        execution_status(client, source, "running")
    if not leader_intake and not source.get("coordination_session") and not poll_control and find_spec("group_matrix"):
        from group_matrix import GroupRun
        group = GroupRun.start("deepseek-harness", source["room_id"], source["sender"],
                               progress_run_id(identity), steer_media=True, request=lambda *args: client.request(*args, timeout=5))
    waiting = []
    def new_prompt():
        if task_control or source.get("_history_incomplete"):
            return task
        history = raw_room_history(client, matrix, own, source["room_id"], source["event_id"], admit)
        return room_history_context(history, own) + task if history else task
    def stopped(steer):
        nonlocal direct_stop, group_stop
        from task_recovery import RecoveryUnavailable
        try:
            current = matrix._message_owned(identity)
        except RecoveryUnavailable:
            return False
        except RecoveryConflict:
            return True
        if current["execution"]["state"] in {"cancelled", "released"}:
            return True
        if poll_control and poll_control(identity, steer):
            direct_stop = True
            return True
        if group:
            waiting.extend(group.poll())
            group_stop = poll_group_steers(group, waiting, media_steer(steer, client, source["room_id"], workspace))
            if group_stop is not None:
                return True
        return False
    before = snapshot_outbox(workspace)
    kwargs = dict(session_id=ref, resume=reuse, identity=identity, source_key=key,
        room_id=source["room_id"], sender=source["sender"], source_event_ids=[source["event_id"]],
        event_id=f"recovery:{key}:{identity['generation']}:{claim['checkpoint_digest']}", attempt=1, poll_control=stopped,
        protocol_meta=source.get("_task_protocol_meta") or {"otel_carrier": source.get("otel_carrier", {})})
    if leader_intake:
        kwargs["leader_intake"] = True
    if prompt_origin and not task_control:
        kwargs["prompt_origin"] = prompt_origin
    group_status = "failed"
    try:
        try:
            text = run_dsh(task if reuse else new_prompt(), workspace, timeout, **kwargs)
        except MissingNativeSession:
            if not reuse:
                raise
            ref = "session-message-" + room_digest(source["room_id"])[:32] + "-" + uuid.uuid4().hex
            text = run_dsh(new_prompt(), workspace, timeout, **{**kwargs, "session_id":ref, "resume":False})
        group_status = "completed"
    except InterruptedError:
        if not group_stop and not direct_stop:
            raise
        matrix.message_cancel(identity)
        sync_sessions(worker)
        group_status = "stopped"
        if group_stop:
            group.settle(group_stop, "stopped")
        return
    finally:
        if group:
            for control in waiting:
                reject_group_steer(group, control)
            group.close(group_status)
        if direct:
            if direct_recovery:
                try:
                    matrix.group_run(source["event_id"], "end")
                except (ValueError, OSError) as error:
                    trace_event("matrix.control.close_failed", room_id=source["room_id"], error=type(error).__name__)
            execution_status(client, source, group_status)
    matrix.message_current(identity)
    sync_sessions(worker)
    if leader_intake or control.get("kind") == "task_persist":
        from leader_room_input import leader_result
        text = leader_result(text)
        if text == "NO_REPLY":
            matrix.message_save_reply(identity, "NO_REPLY")
            matrix.message_complete(identity)
            return
    outputs = [] if control.get("kind") == "task_persist" else changed_outbox_files(workspace, before)
    if control.get("kind") == "main_task_ready" and control.get("id") and text.strip() == "NO_REPLY":
        saved = matrix.message_save_reply(identity, "NO_REPLY")
        return deliver_managed_message(client, matrix, saved, source, own, agents)
    if not outputs and text.strip() == "NO_REPLY":
        receipt = quiet_phase_receipt(source)
        if receipt and phase_settled(source, matrix, identity):
            matrix.message_save_reply(identity, receipt)
            matrix.message_complete(identity)
        else:
            matrix.message_cancel(identity)
        return
    if source.get("coordination_session", "").startswith("coordination-assistant:"):
        matrix.message_cancel(identity)
        return
    if outputs:
        account = client.request("GET", "/_matrix/client/v3/account/whoami")
        if account.get("user_id") != own or not account.get("device_id"):
            raise RecoveryConflict("Matrix attachment credential belongs to another Worker")
        room = source["room_id"]
        require_unencrypted_room(client, room)
        with tempfile.TemporaryDirectory() as directory:
            calls, files = [], []
            for relative in outputs:
                original = workspace_output_path(workspace, relative)
                copy = Path(directory) / str(len(files)) / original.name
                copy.parent.mkdir()
                shutil.copyfile(original, copy)
                with copy.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                calls.append({"id": relative, "name": "matrix.send_file", "arguments": {"room": room, "sha256": digest}})
                files.append(copy)
            operation = matrix.message_begin_tools(identity, calls, reply=text, output_bytes=(f.read_bytes() for f in files))
            def before_send():
                matrix.message_pending_tools(identity, operation)
                require_unencrypted_room(client, room)
            receipts = []
            for call, path in zip(calls, files):
                before_send()
                relative = (workspace / "outbox" / call["id"]).relative_to(Path(os.environ.get("TEAMHARNESS_WORKSPACE", workspace)))
                prefix = required_env("AGENTTEAMS_STORAGE_PREFIX").rstrip("/")
                mc("cp", str(path), f"{prefix}/agents/{worker}/workspace/{relative.as_posix()}")
                txn = outbox_transaction_key(room, source["event_id"], call["id"], call["arguments"]["sha256"])
                event = client.send_file(room, path, source["event_id"], txn, before_send=before_send)
                if not isinstance(event, str) or not event.startswith("$"):
                    raise RecoveryConflict("Matrix file delivery is unconfirmed")
                receipts.append({"id": call["id"], "content": {**call["arguments"], "event_id": event}})
            saved = matrix.message_finish_tools(identity, operation, receipts, deliver_result=True)
    else:
        saved = matrix.message_save_reply(identity, text)
    # Completed ordinary messages cannot own a recoverable Worker session.
    # The Controller rejects terminal session lookups; do not turn a
    # durably delivered reply into an apparent interruption.
    deliver_managed_message(client, matrix, saved, source, own, agents)


def direct_member(client, event, own_user_id, room_types, agent_user_ids):
    if room_types.get(event["room_id"]) != "personal" or event["sender"] in agent_user_ids:
        return False
    try:
        members = client.request("GET", "/_matrix/client/v3/rooms/" + urllib.parse.quote(event["room_id"], safe="") + "/joined_members")
        return set(members.get("joined", {})) == {own_user_id, event["sender"]}
    except Exception:
        return False


def execution_status(client, event, status, message_id=None):
    return client.send_content(event["room_id"], {
        "msgtype": "m.notice", "body": {
            "running": "正在执行", "stopping": "正在停止", "stopped": "已停止",
            "completed": "本轮已结束", "failed": "执行失败",
        }[status],
        "com.agentteams.execution": {"run_id": event["event_id"], "status": status,
            "capabilities": ["stop", "steer", "steer_media"], "steering_mode": "native",
            **({"message_id": message_id} if message_id else {})},
    }, f"{event['event_id']}:execution:{status}")


def poll_direct_control(client, since, active, state, own_user_id, room_types, agent_user_ids, allowed_senders, steer=None):
    # Do not advance the durable cursor here: ordinary messages must still be
    # ingested by the outer loop after this native process has exited.
    payload = client.sync(since, 0)
    client.fill_timeline_gaps(payload, since, room_types)
    controls = []
    for event in matrix_events(payload, room_types, own_user_id, agent_user_ids, allowed_senders):
        control = event.get("execution_control")
        if (isinstance(control, dict) and control.get("action") in {"stop", "steer"}
                and control.get("agent_id") == own_user_id and control.get("run_id") == active["event_id"]
                and event["room_id"] == active["room_id"] and event["sender"] == active["sender"]
                and not state.is_completed(event["event_id"])
                and direct_member(client, event, own_user_id, room_types, agent_user_ids)):
            controls.append(event)
    if not controls:
        return False
    if steer:
        for event in controls[:]:
            if event["execution_control"]["action"] != "steer":
                continue
            if not event["body"].strip():
                state.mark_completed(event["event_id"], "")
                controls.remove(event)
                continue
            accepted = steer(event)
            if accepted is None:
                controls.remove(event)  # Retry after native startup, without interrupting.
            elif accepted:
                state.mark_completed(event["event_id"], "")
                controls.remove(event)
        state.save()
        if not controls:
            return False
    inputs = state.data["events"][active["event_id"]].get("direct_inputs", [active["body"]])
    input_ids = state.data["events"][active["event_id"]].get("direct_input_ids", [active["event_id"]])
    supplements = []
    for event in controls:
        if event["execution_control"]["action"] == "steer":
            supplements.append(event)
            inputs = [*inputs, event["body"]]
            input_ids = [*input_ids, event["event_id"]]
        state.mark_completed(event["event_id"], "")
    if supplements:
        pending = state.data["events"][supplements[-1]["event_id"]]
        pending.update(status="queued", direct_inputs=inputs, direct_input_ids=input_ids)
    state.save()
    execution_status(client, active, "stopping")
    return True


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/healthz":
            self.send_response(404)
            self.end_headers()
            return
        body = b'{"ok":true,"runtime":"deepseek-harness"}\n'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        return


def context_path(room):
    digest = hashlib.sha256(room.encode()).hexdigest()
    return Path(required_env("DSH_HOME")) / ("agentteams-context-" + digest + ".json")


def context_control(state, workspace, worker_name):
    try:
        from chat_context_http import RoomContextControl
    except ImportError:
        print("[agentteams-dsh] Core context transport unavailable", flush=True)
        return None

    def read(room):
        try:
            snapshot = json.loads(context_path(room).read_text())
            session = snapshot["session"]
            used, window = snapshot["used_tokens"], snapshot["window_tokens"]
        except (OSError, ValueError, KeyError, TypeError):
            return None, {}
        if type(used) is not int or used < 0 or type(window) is not int or window <= 0:
            return None, {}
        if state is not None:
            binding = state.data["rooms"].get(room, {})
            if binding.get("session_id") != session or not binding.get("ready"):
                return None, {}
        # Managed execution caches belong to individual messages, not the room.
        return session, {"used_tokens": used, "window_tokens": window,
                         "read_only": state is None or snapshot.get("read_only") is not False}

    def compact(room, session):
        if state is None or state.data["rooms"][room]["session_id"] != session:
            raise RuntimeError("DSH room session changed")
        result = run_dsh("context-maintenance", workspace, 300, session_id=session,
                         resume=True, event_id="context", attempt=1, room_id=room, compact=True)
        if result != "COMPACTED":
            raise RuntimeError("DSH did not confirm compaction")
        sync_sessions(worker_name)

    class Control(RoomContextControl):
        def request(self, room, action):
            if action != "purge":
                return super().request(room, action)
            with self.condition:
                if room in self.busy or room in self.jobs or not TOPICS.retire(room, state is not None):
                    return {"purged": False}
                with SESSION_SYNC_LOCK:
                    remove_sessions(room, workspace, worker_name, mc)
                    context_path(room).unlink(missing_ok=True)
                    if state is not None:
                        state.data["rooms"].pop(room, None)
                        state.data["events"] = {k: v for k, v in state.data["events"].items()
                                                if v.get("room_id") != room}
                        state.save()
                        push_runtime_state(worker_name, state.path)
                self.finished.pop(room, None)
                return {"purged": True}

    return Control(read, compact)


def serve_health(client, control) -> None:
    port = int(os.getenv("AGENTTEAMS_CONSOLE_PORT", "8088"))
    handler = HealthHandler
    if control:
        from chat_context_http import context_handler
        handler = context_handler(HealthHandler, lambda: client.token, control.request, allow_topic_purge=True)
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    server.timeout = 1
    while not STOP.is_set():
        server.handle_request()
    server.server_close()


def admits_sender(transport, sender, personal):
    dm = transport.get("dm") or {}
    policy = dm.get("policy") if personal else transport.get("groupPolicy")
    allowed = set((dm.get("allowFrom") if personal else transport.get("groupAllowFrom")) or [])
    return policy != "disabled" and (policy == "open" or sender in allowed or "*" in allowed)


def joined_rooms(client, payload, rooms, own, transport):
    """Join eligible invitations and check current membership."""
    for room, invite in payload.get("rooms", {}).get("invite", {}).items():
        direct = any(event.get("type") == "m.room.member" and event.get("state_key") == own
            and event.get("content", {}).get("membership") == "invite"
            and admits_sender(transport, event.get("sender"), event.get("content", {}).get("is_direct") is True)
            for event in invite.get("invite_state", {}).get("events", []))
        if room in rooms or direct:
            client.request("POST", "/_matrix/client/v3/join/" + urllib.parse.quote(room, safe=""), {})
    return set(client.request("GET", "/_matrix/client/v3/joined_rooms")["joined_rooms"])


def discover_direct_room(client, room, rooms, own, transport):
    dm = transport.get("dm") or {}
    if room in rooms or dm.get("policy") == "disabled":
        return
    members = set(client.request("GET", "/_matrix/client/v3/rooms/"
        + urllib.parse.quote(room, safe="") + "/joined_members").get("joined", {}))
    if own in members and len(members) == 2 and admits_sender(transport, next(iter(members - {own})), True):
        rooms[room] = "personal"


def managed_rooms(client, payload, rooms, own, transport):
    actual = joined_rooms(client, payload, rooms, own, transport)
    for room in actual:
        discover_direct_room(client, room, rooms, own, transport)
    return actual


class DirectBatch:
    """Keep controls and discovered DM policy together across the next long poll."""

    def __init__(self, sources, rooms, agents):
        self.controls = tuple(e for e in sources if e["intent"] == "control")
        self.rooms = rooms.copy()
        self.agents = frozenset(agents)

    def poll(self, client, active, own, steer, accepted):
        for event in self.controls:
            control = event.get("execution_control") or {}
            if (control.get("agent_id") != own or control.get("run_id") != active["event_id"]
                    or event["room_id"] != active["room_id"] or event["sender"] != active["sender"]
                    or event["event_id"] in accepted or not direct_member(client, event, own, self.rooms, self.agents)):
                continue
            if control.get("action") == "stop":
                execution_status(client, active, "stopping")
                return True
            if control.get("action") == "steer" and not event["native_committed"] and steer(event):
                # The native adapter commits the source. Do not resend while
                # the next sync still contains the previous pending row.
                accepted.add(event["event_id"])
        return False


def run_managed_worker(client, worker, runtime_path, workspace, timeout, own, stop):
    import yaml
    from task_recovery import Recovery, RecoveryConflict
    from worker_handoff import recovery_scanned
    from worker_matrix_raw import RawWorkerSync
    from worker_matrix_state import WorkerMatrix, matrix_event_key
    from worker_sessions import WorkerSessions

    recovery = Recovery(device_delivery=True)
    matrix = WorkerMatrix("deepseek-harness", recovery=recovery)
    sessions = WorkerSessions("deepseek-harness", recovery=recovery)
    registered = False
    admitted = set()
    rooms, agents, transport = {}, set(), {}
    joined = set()
    reconciled_controls = set()
    prompt_room = ""
    prompt_inputs = None
    if os.getenv("AGENTTEAMS_DSH_PROMPT_ORIGIN_SIGNER"):
        from agentteams_prompt_origin import PromptInputs
        prompt_inputs = PromptInputs()

    def observe_live(since, payload):
        if prompt_room:
            prompt_inputs.observe(since, payload, prompt_room)

    checked = set()
    owners = {}

    def observe(payload):
        checked.clear()
        owners.clear()
        joined.clear()
        joined.update(joined_rooms(client, payload, rooms, own, transport))
        return joined

    def resolve_room(room):
        # Resolve unprojected rooms once per sync, only for live, backfill or pending work.
        if room in rooms or room in checked or room not in joined:
            return
        from task_coordination import include_task_rooms
        discover_direct_room(client, room, rooms, own, transport)
        if record["member"].get("role") == "team_leader":
            owner = topic_owner(client, room, own)
            if owner is not None:
                owners[room] = owner if rooms.get(room) == "personal" else False
        include_task_rooms(rooms, {room})
        checked.add(room)

    def classify(room, raw):
        resolve_room(room)
        if room in owners and owners[room] != raw.get("sender"):
            return None
        source = {"room_id": room, "event_id": raw["event_id"], "input": raw}
        native = managed_matrix_event(source, rooms, own, agents, transport)
        return native[:2] if native else None

    def leader_intake(room, raw):
        from leader_room_input import managed_leader_room_input
        allowed = transport.get("groupAllowFrom") or []
        policy = transport.get("groupPolicy")
        if rooms.get(room) == "team" and (policy == "open" or
                (policy == "allowlist" and (raw["sender"] in allowed or "*" in allowed))):
            return managed_leader_room_input(room, raw, own)

    receiver = RawWorkerSync(matrix, client, own, classify, observe, leader_intake=leader_intake,
        event_types=("m.room.message", "org.agentteams.coordination"),
        **({"observe_live": observe_live} if prompt_inputs else {}))
    def pending_sources(snapshot):
        sources = []
        from task_coordination import requires_room_history
        from worker_matrix_history import history_blocking, history_incomplete

        def pending_unavailable(source_key, _error):
            trace_event("matrix.pending_input_deferred", source_key=source_key, reason="retained_input_unavailable")

        for row in matrix.pending(snapshot, on_unavailable=pending_unavailable):
            room = row["room_id"]
            try:
                if (room not in joined or (history_blocking(snapshot, room, row)
                        and requires_room_history(row, own))):
                    continue
                if row["event_id"] in reconciled_controls:
                    continue
                resolve_room(room)
                if room in owners and owners[room] != row["input"].get("sender"):
                    continue
                receiver.require_room(room)
                parsed = managed_matrix_event(row, rooms, own, agents, transport)
                if parsed is None:
                    # A submission can already be accepted after its silent result was staged.
                    # Resume delivery only for the exact stored result and Matrix notification.
                    cp = (row.get("execution") or {}).get("checkpoint") or {}
                    wire = row["input"].get("content", {}).get("org.agentteams.coordination") or {}
                    if row["intent"] != "message" or cp.get("delivery") != "pending" or not isinstance(wire, dict):
                        continue
                    event = {"event_id": row["event_id"], "_task_protocol_meta": wire.get("channel_meta") or {}}
                    receipt = quiet_phase_receipt(event)
                    if not receipt or hashlib.sha256(receipt.encode()).hexdigest() != (cp.get("result") or {}).get("sha256"):
                        continue
                    parsed = ("message", None, event)
                intent, task_id, event = parsed
                retained_coordination = (row["intent"] == "control" and intent == "message"
                    and "org.agentteams.coordination" in row["input"].get("content", {}))
                if retained_coordination:
                    packet = event["_task_protocol_meta"]["teamharness_coordination"]
                    if packet["kind"] in {"handoff", "task_submitted", "main_task_ready"}:
                        # A retained control cannot acquire message execution. Let the controller
                        # retire a settled phase or redeliver active work with a new native ID.
                        result = recovery.request("POST", "coordination/events/" + packet["id"] + "/phase",
                            {"action": "retry", "native_event_id": row["event_id"], "process_id": recovery.process})
                        if result.get("settled") is True or result.get("retry_queued") is True:
                            reconciled_controls.add(row["event_id"])
                        continue
                if intent != row["intent"] and not retained_coordination:
                    continue
                if intent == "task_notification" and (not task_id or row.get("work", {}).get("task_id") != task_id):
                    continue
                receipt = row.get("native_commit") or {}
                start = receipt.get("start") or {}
                sources.append({**event, "room_id": room, "event_id": row["event_id"], "sender": row["input"]["sender"],
                    "source_key": matrix_event_key(room, row["event_id"]), "kind": event.get("kind", "text"), "intent": intent,
                    "_history_incomplete": history_incomplete(snapshot, room),
                    "native_committed": start.get("process_id") == recovery.process})
            except Exception as error:
                # Keep the durable row pending; an authorization or history failure
                # in one room must not suppress independent rooms.
                if row["intent"] == "message":
                    matrix.message_recovery_failed(matrix_event_key(room, row["event_id"]))
                trace_event("matrix.pending_input_deferred", room_id=room, error_type=type(error).__name__)
        return sources

    sources = ()

    direct_batch = DirectBatch((), {}, ())

    def task_inputs(task, team, steer):
        from runtime_control import task_supplement, admit_native_supplement, retire_native_supplement
        runtime = yaml.safe_load(runtime_path.read_text())
        for event in sources:
            if event['room_id'] != task['room_id'] or event['intent'] != 'message':
                continue
            row = matrix.input(event['source_key'])
            if row.get('promoted_for'):
                continue
            content = row['input']['content']
            source = {'room_id': row['room_id'], 'event_id': row['event_id'],
                'sender': row['input']['sender'], 'body': content.get('body'),
                'mentions': (content.get('m.mentions') or {}).get('user_ids', []),
                'answer': content.get('com.agentteams.answer'),
                'execution_control': content.get('com.agentteams.control')}
            if not task_supplement(runtime, {**task, 'team_id': team}, source):
                continue
            if not admit_native_supplement(matrix, event['source_key']):
                continue
            if steer(event) is True:
                retire_native_supplement(matrix, event['source_key'])
        return False

    reported_ready = False

    def ready_after_scan():
        nonlocal reported_ready
        if reported_ready:
            return
        subprocess.run(["agt", "worker", "report-ready", "--name",
                        os.getenv("AGENTTEAMS_WORKER_CR_NAME", worker)], check=True)
        recovery_scanned()
        trace_event("runtime.ready", evidence="matrix_sync_and_task_scan")
        reported_ready = True

    def run_message(source, batch):
        if not TOPICS.enter(source["room_id"]):
            return
        try:
            process_message(source, batch)
        finally:
            TOPICS.leave(source["room_id"])

    def process_message(source, batch):
        accepted = set()
        direct = direct_member(client, source, own, batch.rooms, batch.agents)
        directory = workspace / ".rooms" / hashlib.sha256(source["room_id"].encode()).hexdigest()
        directory.mkdir(parents=True, exist_ok=True)
        origin = prompt_inputs.take(source) if prompt_inputs and source["room_id"] == prompt_room else ""
        if prompt_room:
            trace_event("prompt.origin", event_id=source["event_id"], current_matrix_input=bool(origin))
        recover_message(client, matrix, sessions, source, own, agents, worker, directory, timeout,
            admit=lambda room, raw: classify(room, raw) == ("message", None) or leader_intake(room, raw),
            poll_control=(lambda _, steer: direct_batch.poll(client, source, own, media_steer(steer, client, source["room_id"], directory), accepted)) if direct else None,
            **({"prompt_origin": origin} if origin else {}))

    def run_task(tasks, entry, notifications):
        recover_tasks(client, None, worker, workspace, timeout, own, admitted, recovery=recovery,
                      snapshot={**tasks, "tasks": [entry]}, poll_supplements=task_inputs, source_events=notifications)

    running = {}

    def start_room(room, target, *args):
        def execute():
            try:
                target(*args)
            except Exception as error:
                if target is run_message:
                    matrix.message_recovery_failed(args[0]["source_key"])
                trace_event("inference.interrupted", room_id=room, error=str(error)[:1024])

        thread = threading.Thread(target=execute)
        thread.start()
        running[room] = thread

    next_config_refresh = 0.0
    try:
        while not stop.is_set():
            for room, thread in list(running.items()):
                if not thread.is_alive():
                    thread.join()
                    del running[room]
            try:
                if not registered:
                    matrix.start()
                    registered = True
                if not running:
                    flush_task_handoffs(worker, own)
                if time.monotonic() >= next_config_refresh:
                    refresh_runtime_config(worker, runtime_path)
                    next_config_refresh = time.monotonic() + WORKER_CONFIG_REFRESH_SECONDS
                record = yaml.safe_load(runtime_path.read_text())
                prompt_room = ((record.get("team") or {}).get("teamRoomId") or ""
                               if prompt_inputs and record["member"].get("role") == "team_leader" else "")
                configured_own, configured_rooms = runtime_matrix_context(runtime_path, worker, required_env("AGENTTEAMS_MATRIX_DOMAIN"))
                if configured_own != own:
                    raise RecoveryConflict("Matrix account changed during the current Worker start")
                tasks = recovery.discover()
                rooms = configured_rooms
                for entry in tasks["tasks"]:
                    room = entry["task"].get("room_id")
                    if room:
                        rooms.setdefault(room, "team")
                agents = runtime_agent_user_ids(runtime_path)
                transport = (record.get("matrix") or {}).get("transport") or {}
                try:
                    snapshot, failures = receiver.poll(1000)
                except (ValueError, OSError, RuntimeError) as error:
                    sources = ()
                    direct_batch = DirectBatch((), {}, ())
                    trace_event("matrix.failed", error=str(error)[:1024])
                else:
                    for room, error in failures.items():
                        trace_event("matrix.backfill.failed", room_id=room, error=str(error)[:1024])
                    sources = pending_sources(snapshot)
                    direct_batch = DirectBatch(sources, rooms, agents)
                    ready_after_scan()
                notifications = [source for source in sources if source["intent"] == "task_notification" and not source["native_committed"]]
                for entry in tasks["tasks"]:
                    if stop.is_set():
                        break
                    task = entry["task"]
                    room = task.get("room_id")
                    execution = task.get("execution") or {}
                    identity = (entry["team_id"], task["task_id"], execution.get("generation"))
                    checkpoint = execution.get("checkpoint") or {}
                    delivery = task_needs_delivery(task, checkpoint)
                    if (not room or room in running
                        or (task["status"] in {"submitted", "completed"} and not delivery)
                        or (identity in admitted and not delivery
                            and not any(source["room_id"] == room and source.get("coordination_session", "").startswith(
                                "coordination-task:" + task["task_id"] + ":") for source in notifications))):
                        continue
                    start_room(room, run_task, tasks, entry, notifications)
                start_managed_messages(sources, running, matrix,
                    lambda source: start_room(source["room_id"], run_message, source, direct_batch), stop)
                stop.wait(0.05)
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                trace_event("matrix.failed", error=str(error)[:1024])
                stop.wait(2)
    finally:
        stop.set()
        for thread in running.values():
            thread.join()
    return 0


def start_managed_messages(sources, running, matrix, start, stop):
    from task_recovery import RecoveryConflict, RecoveryUnavailable

    for source in sources:
        if stop.is_set():
            break
        room = source["room_id"]
        if source["intent"] != "message" or room in running:
            continue
        key = source["source_key"]
        try:
            recovery = matrix.message(key)["recovery"]
        except (RecoveryConflict, RecoveryUnavailable) as error:
            cause = error.__cause__
            if isinstance(cause, urllib.error.HTTPError):
                transient = cause.code in {404, 409, 412} or 500 <= cause.code < 600
            else:
                transient = isinstance(error, RecoveryUnavailable) and isinstance(
                    cause, (urllib.error.URLError, TimeoutError, ConnectionError, HTTPException))
            if not transient:
                raise
            # No state change or fallback. The unavailable execution remains
            # pending for another scan; healthy rooms may still prove eligibility.
            trace_event("matrix.pending_input_deferred", source_key=key, reason="retained_execution_unavailable")
            continue
        if recovery in ("resume", "deliver"):
            start(source)


def deliver_exhausted_event(client, state, event, own, agents, max_attempts):
    event_id = event["event_id"]
    if state.answer_for(event_id) is not None or state.should_retry(event_id, max_attempts):
        return False
    failure = "处理失败：多次尝试后仍未完成，已停止重试。"
    source_agent = source_agent_reply_user_id(event, agents, own)
    failure_event_id = client.send_text(
        event["room_id"], failure, event_id, f"{event_id}:failure",
        reply_mention_user_ids(event, failure, agents, own), bool(source_agent),
        run_id=progress_run_id(room=event["room_id"], event_id=event_id),
        **({"progress_only": True} if event.get("coordination_session") else {}),
    )
    state.mark_completed(event_id, failure_event_id)
    state.save()
    return True


def main() -> int:
    worker_name = required_env("AGENTTEAMS_WORKER_NAME")
    runtime_path = Path(required_env("TEAMHARNESS_RUNTIME_CONFIG"))
    os.environ.update(worker_environment(runtime_path, worker_name))
    homeserver = required_env("AGENTTEAMS_MATRIX_URL")
    token = required_env("AGENTTEAMS_WORKER_MATRIX_TOKEN")
    workspace = Path(required_env("TEAMHARNESS_WORKSPACE"))
    workspace.mkdir(parents=True, exist_ok=True)
    matrix_domain = required_env("AGENTTEAMS_MATRIX_DOMAIN")
    own_user_id, room_types = runtime_matrix_context(runtime_path, worker_name, matrix_domain)
    agent_user_ids = runtime_agent_user_ids(runtime_path)
    from task_recovery import enabled
    if not room_types and not enabled():
        raise RuntimeError("runtime.yaml contains no personalRoomId or teamRoomId")
    client = MatrixClient(homeserver, token)
    timeout_value = os.getenv("AGENTTEAMS_DSH_TASK_TIMEOUT_SECONDS")
    timeout_seconds = int(timeout_value) if timeout_value else None
    state_path = runtime_path.parent / "matrix-bridge-state.json"
    state = None if enabled() else BridgeState.load(state_path)
    context = context_control(state, workspace, worker_name)
    threading.Thread(target=serve_health, args=(client, context), name="health", daemon=True).start()
    if state is None:
        return run_managed_worker(client, worker_name, runtime_path, workspace,
            timeout_seconds, own_user_id, STOP)
    from agentteams_receipts import Receipts
    manager_receipts = (Receipts(workspace.parent)
                        if runtime_section(runtime_path, "member").get("role") == "manager" else None)
    legacy_cursor_path = runtime_path.parent / "matrix-next-batch"
    if state.next_batch is None and legacy_cursor_path.exists():
        state.next_batch = legacy_cursor_path.read_text(encoding="utf-8").strip()
    since = state.next_batch
    admitted_tasks = set()
    recover_tasks(client, state, worker_name, workspace,
        timeout_seconds, own_user_id, admitted_tasks)

    # Process this first batch through the normal loop. A missing local cursor
    # must not discard pending Matrix input when changing Harnesses.
    initial = client.sync(since, 0)

    attachment_max_bytes = int(os.getenv("AGENTTEAMS_MATRIX_ATTACHMENT_MAX_BYTES", str(25 * 1024 * 1024)))
    max_attempts = max(1, int(os.getenv("AGENTTEAMS_MATRIX_EVENT_MAX_ATTEMPTS", "3")))
    retry_base_seconds = max(1, int(os.getenv("AGENTTEAMS_MATRIX_RETRY_BASE_SECONDS", "2")))
    print(f"[agentteams-dsh-worker] ready worker={worker_name} rooms={len(room_types)}", flush=True)
    trace_event("runtime.ready", evidence="matrix_sync")
    if os.getenv("AGENTTEAMS_CONTROLLER_URL"):
        subprocess.run(["agt", "worker", "report-ready", "--name",
                        os.getenv("AGENTTEAMS_WORKER_CR_NAME", worker_name)], check=True)
    while not STOP.is_set():
        events = []
        try:
            if refresh_runtime_config(worker_name, runtime_path):
                own_user_id, room_types = runtime_matrix_context(runtime_path, worker_name, matrix_domain)
                agent_user_ids = runtime_agent_user_ids(runtime_path)
                if not room_types:
                    raise RuntimeError("updated runtime.yaml contains no personalRoomId or teamRoomId")
                print(
                    f"[agentteams-dsh-worker] runtime config refreshed rooms={len(room_types)}",
                    flush=True,
                )
            payload = initial if initial is not None else client.sync(since, WORKER_CONFIG_REFRESH_SECONDS * 1_000)
            initial = None
            allowed_senders = None
            if runtime_section(runtime_path, "member").get("role") == "manager":
                allowed_senders, agent_user_ids = discover_manager_rooms(
                    client, payload, room_types, own_user_id, runtime_path, matrix_domain)
            client.fill_timeline_gaps(payload, since, room_types)
            events = matrix_events(payload, room_types, own_user_id, agent_user_ids, allowed_senders)
            if allowed_senders is not None:
                primary = runtime_section(runtime_path, "member").get("personalRoomId")
                owners = {room: topic_owner(client, room, own_user_id) for room in
                          {event["room_id"] for event in events} if room != primary}
                events = [event for event in events if owners.get(event["room_id"]) is None or
                          (room_types.get(event["room_id"]) == "personal" and owners[event["room_id"]] == event["sender"])]
            recover_tasks(client, state, worker_name, workspace, timeout_seconds, own_user_id, admitted_tasks, source_events=events)
            batch_complete = True
            for event in events:
                if not TOPICS.enter(event["room_id"]):
                    continue
                if manager_receipts and manager_receipts.was_completed(event["room_id"], event["event_id"]):
                    continue
                if event.get("coordination_session", "").startswith("coordination-task:"):
                    from task_recovery import enabled
                    if enabled():
                        state.mark_completed(event["event_id"], "")
                        state.save()
                        continue
                # Consumed by the native interaction waiter while run_dsh was
                # blocked; stale controls must never start another model turn.
                if re.sub(r"^(?:@\S+\s+)+", "", str(event.get("body", "")).strip()).startswith("/agentteams-approval "):
                    continue
                if isinstance(event.get("answer"), dict) and event["answer"].get("confirmation_id"):
                    continue
                if state.is_completed(event["event_id"]):
                    continue
                control = event.get("execution_control")
                if control is not None and (not isinstance(control, dict) or control.get("action") != "steer" or control.get("agent_id") != own_user_id):
                    state.mark_completed(event["event_id"], "")
                    state.save()
                    continue
                if deliver_exhausted_event(client, state, event, own_user_id, agent_user_ids, max_attempts):
                    push_runtime_state(worker_name, state_path)
                    continue
                session_id, resume = state.session_for(event.get("coordination_session", event["room_id"]))
                trace_event("message.received", room_id=event["room_id"], event_id=event["event_id"], sender=event["sender"])
                attempts = state.begin_event(event["event_id"], event["room_id"])
                state.save()
                push_runtime_state(worker_name, state_path)
                direct = direct_member(client, event, own_user_id, room_types, agent_user_ids)
                try:
                    cached_answer = state.answer_for(event["event_id"])
                    if cached_answer is None:
                        task = event["body"]
                        inputs = state.data["events"][event["event_id"]].get("direct_inputs")
                        if inputs:
                            task = "Continue the original request using all supplementary information. Preserve conversation context and earlier results.\n\n" + "\n\n".join(inputs)
                        if allowed_senders is not None:
                            task = f"Current Matrix room: {event['room_id']}\nSender: {event['sender']}\n\n{task}"
                        if allowed_senders is not None and direct and (event["room_id"] == primary or owners.get(event["room_id"]) == event["sender"]):
                            task = ("Verified private Manager conversation. Use gateway-management here for secure input. "
                                    "Controller verifies admin/L1 authorization for the Matrix sender.\n") + task
                        if event["kind"] != "text":
                            task, _saved_path = materialize_attachment(event, client, workspace, attachment_max_bytes)
                        outbox_before = state.outbox_before_for(event["event_id"])
                        if outbox_before is None:
                            outbox_before = snapshot_outbox(workspace)
                            state.mark_outbox_before(event["event_id"], outbox_before)
                            state.save()
                            push_runtime_state(worker_name, state_path)
                        if direct:
                            execution_status(client, event, "running")
                        with context.turn(event["room_id"]) if context and not event.get("coordination_session") else nullcontext():
                            answer = run_dsh(
                                task,
                                workspace,
                                timeout_seconds,
                                session_id=session_id,
                                resume=resume,
                                event_id=event["event_id"],
                                attempt=attempts,
                                poll_control=(lambda steer: poll_direct_control(client, since, event, state, own_user_id, room_types, agent_user_ids, allowed_senders, media_steer(steer, client, event["room_id"], workspace))) if direct else None,
                                room_id=event["room_id"],
                                sender=event["sender"],
                                source_event_ids=state.data["events"][event["event_id"]].get("direct_input_ids", [event["event_id"]]),
                                protocol_meta=event.get("_task_protocol_meta") or {"otel_carrier": event.get("otel_carrier", {})},
                            )
                            sync_sessions(worker_name)
                            state.mark_session_ready(event.get("coordination_session", event["room_id"]))
                        transactions = changed_outbox_transactions(workspace, outbox_before, event["room_id"], event["event_id"])
                        output_paths = list(transactions)
                        sync_output_paths(worker_name, workspace, output_paths)
                        state.mark_answer(event["event_id"], answer, output_paths)
                        state.data["events"][event["event_id"]]["output_transactions"] = transactions
                        state.save()
                        push_runtime_state(worker_name, state_path)
                    else:
                        answer, output_paths = cached_answer

                    inspection = ((event.get("_task_protocol_meta") or {}).get("teamharness_coordination") or {}).get("kind") == "task_persist"
                    if inspection:
                        from leader_room_input import leader_result
                        answer, output_paths = leader_result(answer), []
                    if (inspection and answer == "NO_REPLY") or event.get("coordination_session", "").startswith("coordination-assistant:"):
                        state.mark_completed(event["event_id"], "")
                        state.save()
                        push_runtime_state(worker_name, state_path)
                        continue
                    restore_output_paths(worker_name, workspace, output_paths)
                    source_agent = source_agent_reply_user_id(event, agent_user_ids, own_user_id)
                    reply_mentions = reply_mention_user_ids(event, answer, agent_user_ids, own_user_id)
                    if event.get("coordination_session"):
                        reply_mentions, source_agent = [], ""
                    reply_event_id = client.send_text(
                        event["room_id"],
                        answer,
                        "" if inspection else event["event_id"],
                        f"{event['event_id']}:reply",
                        reply_mentions,
                        bool(source_agent),
                        run_id=progress_run_id(room=event["room_id"], event_id=event["event_id"]),
                        **({"progress_only": True} if event.get("coordination_session") and not inspection else {}),
                    )
                    trace_event("message.sent", room_id=event["room_id"], event_id=event["event_id"], reply_event_id=reply_event_id)
                    send_output_paths(
                        client,
                        event["room_id"],
                        event["event_id"],
                        workspace,
                        output_paths,
                        [source_agent] if source_agent else [],
                        bool(source_agent),
                        transaction_keys=state.data["events"][event["event_id"]].get("output_transactions"),
                        **({"progress_only": True} if event.get("coordination_session") else {}),
                    )
                    state.mark_completed(event["event_id"], reply_event_id)
                    if manager_receipts:
                        manager_receipts.enqueue(event["room_id"], event["event_id"], "completed")
                        manager_receipts.flush(client.request)
                    if direct:
                        execution_status(client, event, "completed", reply_event_id)
                    state.save()
                    push_runtime_state(worker_name, state_path)
                except InterruptedError:
                    sync_sessions(worker_name)
                    state.mark_session_ready(event.get("coordination_session", event["room_id"]))
                    state.mark_completed(event["event_id"], "")
                    state.save()
                    push_runtime_state(worker_name, state_path)
                    if direct and not STOP.is_set():
                        execution_status(client, event, "stopped")
                except Exception as error:
                    trace_event("turn.failed", room_id=event["room_id"], event_id=event["event_id"], error_type=type(error).__name__, error=str(error)[:4096])
                    if direct:
                        execution_status(client, event, "failed")
                    state.mark_failure(event["event_id"], str(error))
                    state.save()
                    push_runtime_state(worker_name, state_path)
                    if state.should_retry(event["event_id"], max_attempts):
                        delay = min(30, retry_base_seconds * (2 ** (attempts - 1)))
                        print(
                            f"[agentteams-dsh-worker] event retry event={event['event_id']} "
                            f"attempt={attempts}/{max_attempts} delay={delay}s error={error}",
                            flush=True,
                        )
                        batch_complete = False
                        STOP.wait(delay)
                        break
                    if deliver_exhausted_event(client, state, event, own_user_id, agent_user_ids, max_attempts):
                        push_runtime_state(worker_name, state_path)
                    else:
                        batch_complete = False
                        break
            if not batch_complete:
                continue
            next_batch = str(payload.get("next_batch") or "")
            if next_batch and next_batch != since:
                since = next_batch
                state.next_batch = since
                state.save()
                push_runtime_state(worker_name, state_path)
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            RuntimeError,
            ValueError,
            json.JSONDecodeError,
            subprocess.SubprocessError,
        ) as error:
            trace_event("matrix.failed", error_type=type(error).__name__, error=str(error)[:4096])
            print(f"[agentteams-dsh-worker] channel error: {error}", flush=True)
            STOP.wait(2)
        finally:
            for processed in events:
                TOPICS.leave(processed["room_id"])
    return 0


def stop(_signum: int, _frame: object) -> None:
    STOP.set()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    raise SystemExit(main())
