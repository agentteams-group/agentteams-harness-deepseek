"""Exercise the native DeepSeek bash tool with an isolated prompt relay."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from messages_fixture import stream_turn


class Model(BaseHTTPRequestHandler):
    command = ""
    sent_tool = False
    tool_results = []

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).tool_results.extend(block for msg in request["messages"]
                                       for block in msg.get("content", [])
                                       if isinstance(block, dict) and block.get("type") == "tool_result")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if not type(self).sent_tool and any(tool.get("name") == "bash" for tool in request.get("tools", [])):
            type(self).sent_tool = True
            stream_turn(self, request["model"], tool=("prompt-relay-call", "bash", {
                "command": type(self).command, "description": "Save the workspace prompt through AGT",
            }))
        else:
            stream_turn(self, request["model"], text="PROMPT_SMOKE_DONE")

    def log_message(self, *_):
        pass


def run(cli, target, source_file, etag):
    # DSH strips bearer-token variables before invoking bash. Match the
    # mounted Worker token path used by agt in a managed container.
    token = Path("/var/run/secrets/agentteams/token")
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(os.environ["AGENTTEAMS_AUTH_TOKEN"])
    os.chown(token, 0, 1000)
    token.chmod(0o440)
    with TemporaryDirectory(prefix="dsh-prompt-origin-") as directory, ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
        root = Path(directory)
        workspace, home = root / "workspace", root / "dsh"
        workspace.mkdir()
        shutil.copytree("/opt/agentteams/dsh-template", home, symlinks=True)
        prompt = workspace / "AGENTS.md"
        shutil.copyfile(source_file, prompt)
        plugin = Path("/opt/agentteams/plugins/teamharness")
        runtime = root / "runtime.yaml"
        runtime.write_text((plugin / "adapters/deepseek-harness/fixtures/runtime.yaml").read_text()
                           .replace("role: worker", "role: standalone"))
        for path in (root, *root.rglob("*")):
            os.chown(path, 1000, 1000, follow_symlinks=False)
        Model.command = shlex.join([cli, "prompt", "set", "--worker", target, "--file", str(prompt), "--etag", etag])
        Model.command += " && printf PROMPT_RELAY_OK"
        Thread(target=model.serve_forever, daemon=True).start()
        env = {name: os.environ[name] for name in ("PATH", "PYTHONPATH", "TEAMHARNESS_PYTHON",
               "AGENTTEAMS_CONTROLLER_URL", "AGENTTEAMS_PROMPT_ORIGIN_SOCKET")}
        env.update(HOME=directory, DSH_HOME=str(home), AGENTTEAMS_PLUGIN_DIR=str(plugin),
                   TEAMHARNESS_RUNTIME_CONFIG=str(runtime), TEAMHARNESS_WORKSPACE=str(workspace),
                   TEAMHARNESS_DSH_SKILL_ROOT=str(root / "skills"), TEAMHARNESS_DSH_MODEL="deepseek-v4-flash",
                   TEAMHARNESS_DSH_SESSION_ID="prompt-origin-smoke", TEAMHARNESS_MATRIX_EVENT_ID="$prompt-relay-fixture",
                   TEAMHARNESS_MATRIX_ROOM_ID="!prompt-relay-fixture:local", AGENTTEAMS_LOG_CAPTURED="1",
                   DEEPSEEK_BASE_URL=f"http://127.0.0.1:{model.server_port}", DEEPSEEK_API_KEY="fixture")
        try:
            result = subprocess.run(
                ["setpriv", "--reuid", "1000", "--regid", "1000", "--clear-groups", "--no-new-privs",
                 "agentteams-dsh", "Run the fixture command."], cwd=workspace, env=env,
                capture_output=True, text=True, timeout=35,
            )
            assert result.returncode == 0, result.stderr
            assert any("PROMPT_RELAY_OK" in json.dumps(msg) for msg in Model.tool_results), Model.tool_results
        finally:
            model.shutdown()
    print("PASS: DeepSeek native bash used the protected prompt relay")


if __name__ == "__main__":
    run(*sys.argv[1:])
