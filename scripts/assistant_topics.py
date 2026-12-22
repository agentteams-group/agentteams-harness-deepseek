"""Controller-created Matrix topics. Never infer an owner from the room name."""
import hashlib
import os
from pathlib import Path
import re
import shutil
import threading
from urllib.parse import quote


def topic_owner(client, room, own):
    events = client.request("GET", "/_matrix/client/v3/rooms/" + quote(room, safe="") + "/state")
    if not isinstance(events, list):
        raise ValueError("invalid Matrix state")
    state = {e["type"]: e for e in events if e.get("state_key") == ""}
    meta = state.get("room.meta", {})
    content = meta.get("content") or {}
    if content.get("roomKind") != "assistant_topic":
        return None
    owner = content.get("ownerId")
    if (meta.get("sender") != own or state.get("m.room.create", {}).get("sender") != own
            or content.get("assistantId") != own or not content.get("conversationId")
            or not isinstance(owner, str) or not owner.startswith("@") or owner == own):
        return False
    return owner


def room_digest(room):
    return hashlib.sha256(room.encode()).hexdigest()


def remove_sessions(room, workspace, worker, mc):
    digest = room_digest(room)
    root = Path(os.environ["DSH_HOME"]) / "sessions"
    remote = os.environ["AGENTTEAMS_STORAGE_PREFIX"].rstrip("/") + "/agents/" + worker + "/.dsh/sessions/"
    # Only remove the exact room's manager log or its managed execution caches.
    ids = re.compile(r"session-(agentteams-" + digest[:32] + "|message-" + digest[:32] + r"-[a-f0-9]{32})")
    for directory in root.glob("*/session-*"):
        if not ids.fullmatch(directory.name):
            continue
        if directory.is_symlink() or directory.parent.is_symlink() or root.is_symlink():
            raise ValueError("unsafe session path")
        mc("rm", "--recursive", "--force", remote + directory.relative_to(root).as_posix() + "/")
        shutil.rmtree(directory)
    work = workspace / ".rooms" / digest
    if work.parent.is_symlink():
        raise ValueError("unsafe room path")
    if work.exists():
        shutil.rmtree(work)


class TopicLifecycle:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = set()
        self.retired = set()

    def enter(self, room):
        with self.lock:
            if room in self.retired:
                return False
            self.active.add(room)
            return True

    def leave(self, room):
        with self.lock:
            self.active.discard(room)

    def retire(self, room, manager):
        with self.lock:
            # The manager's BridgeState file is shared across all its rooms.
            if room in self.active or (manager and self.active):
                return False
            self.retired.add(room)
            return True
