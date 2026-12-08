"""Give each native DeepSeek process its own prompt relay principal."""

from contextlib import contextmanager, nullcontext
from itertools import count
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from threading import Lock

from agentteams_prompt_origin import prompt_origin_relay

SIGNER_ENV = "AGENTTEAMS_DSH_PROMPT_ORIGIN_SIGNER"
_lock = Lock()
_principals = count(20000)


def own_tree(path, uid):
    for _, dirs, files, fd in os.fwalk(path, follow_symlinks=False):
        os.fchown(fd, uid, 1000)
        for name in (*dirs, *files):
            os.chown(name, uid, 1000, dir_fd=fd, follow_symlinks=False)


@contextmanager
def protected_dsh(environment, workspace, source, revoked):
    signer = environment.pop(SIGNER_ENV, "")
    if not signer:
        yield ["agentteams-dsh"], None
        return
    runtime = Path(environment["TEAMHARNESS_RUNTIME_CONFIG"])
    home = runtime.parent.parent
    info = Path(signer).stat()
    if (os.geteuid() != 0 or not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o077 or home.resolve().is_relative_to("/root")):
        raise RuntimeError("Protected DeepSeek requires a dedicated home and a root-only signer")
    environment.pop("AGENTTEAMS_PROMPT_ORIGIN_SOCKET", None)
    with _lock, TemporaryDirectory(prefix="at-dsh-native-") as directory:
        uid = next(_principals)
        if uid >= 60000:
            raise RuntimeError("Protected DeepSeek exhausted its per-launch principals")
        home.chmod(0o755)
        workspace_root = Path(environment["TEAMHARNESS_WORKSPACE"])
        checkpoints = home / ".agentteams" / "dsh-checkpoints"
        checkpoints.mkdir(parents=True, exist_ok=True)
        checkpoints.parent.chmod(0o755)
        for path in (Path(environment["DSH_HOME"]), workspace_root, checkpoints):
            own_tree(path, uid)
        if not workspace.is_relative_to(workspace_root):
            own_tree(workspace, uid)
        directory = Path(directory)
        directory.chmod(0o711)
        turn = directory / "turn"
        turn.mkdir(mode=0o700)
        os.chown(turn, uid, 1000)
        returns = directory / "native-tool-returns"
        returns.mkdir(mode=0o700)
        os.chown(returns, uid, 1000)
        config = directory / "runtime.yaml"
        config.write_bytes(runtime.read_bytes())
        os.chown(config, 0, 1000)
        config.chmod(0o640)
        environment.update(TEAMHARNESS_RUNTIME_CONFIG=str(config), TEAMHARNESS_DSH_SKILL_ROOT=str(turn / "skills"))
        token = Path(environment.get("AGENTTEAMS_AUTH_TOKEN_FILE") or "/var/run/secrets/agentteams/token")
        if token.is_file() and not token.stat().st_mode & 0o040:
            os.chown(token, 0, 1000)
            token.chmod(0o440)
        if (mc := Path(environment.get("MC_CONFIG_DIR") or home / ".mc")).is_dir():
            own_tree(mc, uid)
        agent = environment.get("AGENTTEAMS_WORKER_CR_NAME") or environment["AGENTTEAMS_WORKER_NAME"]
        relay = prompt_origin_relay(signer, agent, source, uid, active=lambda: not revoked.is_set()) if source else nullcontext()
        with relay as path:
            if path:
                environment["AGENTTEAMS_PROMPT_ORIGIN_SOCKET"] = path
            yield ["setpriv", "--reuid", str(uid), "--regid", "1000", "--clear-groups",
                   "--no-new-privs", "agentteams-dsh"], uid
