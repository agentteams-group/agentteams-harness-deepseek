#!/usr/bin/env python3
"""Exercise the packaged DSH CLI and adapter with a local model endpoint.

Run inside the Worker image with its entrypoint overridden to python3.
No Matrix, object storage, or real model credentials are required.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Model(BaseHTTPRequestHandler):
    calls = 0
    saw_tool_result = False
    tool_messages = []
    sent_tool = False
    fail_model = False
    prompt_content = 'first-workspace-revision'
    agent_requests = []

    def do_GET(self):
        assert self.path == '/api/v1/workers/dsh-worker-a/prompt', self.path
        assert self.headers['Authorization'] == 'Bearer fixture-token'
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps({'content': type(self).prompt_content, 'etag': type(self).prompt_content or 'empty'}).encode())

    def do_POST(self):
        assert self.path == '/chat/completions', self.path
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if type(self).fail_model:
            self.send_response(401)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"native model Unauthorized HTTP 401","type":"invalid_api_key"}}')
            return
        if request.get('tools'):
            type(self).agent_requests.append(request['messages'])
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if any(type(self).expected_event in path.read_text() for path in type(self).checkpoints.glob('*.json')):
                    break
                time.sleep(0.01)
            else:
                raise AssertionError('Native input must be checkpointed before the model answers')
        assert request['model'] == 'deepseek-v4-flash', request['model']
        type(self).calls += 1
        type(self).tool_messages.extend(m for m in request['messages'] if m.get('role') == 'tool')
        if any(m.get('role') == 'tool' and 'tool replay smoke' in json.dumps(m) for m in request['messages']):
            type(self).saw_tool_result = True
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        # Auxiliary model calls (for example session titles) have no tools and
        # may race the agent request. Send the fixture only to the agent.
        if not type(self).sent_tool and any(t.get('function', {}).get('name') == 'read' for t in request.get('tools', [])):
            type(self).sent_tool = True
            arguments = json.dumps({'file_path': str(type(self).output_file)})
            for delta, finish in [
                ({'role': 'assistant', 'tool_calls': [{'index': 0, 'id': 'call-smoke-1', 'type': 'function', 'function': {'name': 'read', 'arguments': arguments}}]}, None),
                ({'tool_calls': [{'index': 0, 'id': '', 'function': {'arguments': ''}}]}, 'tool_calls'),
            ]:
                self.wfile.write(('data: ' + json.dumps({'id': 'smoke-tool', 'object': 'chat.completion.chunk', 'model': request['model'], 'created': 1, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}) + '\n\n').encode())
            self.wfile.write(b'data: [DONE]\n\n')
            return
        self.wfile.write(('data: ' + json.dumps({
            'id': 'smoke-completion', 'object': 'chat.completion.chunk',
            'model': request['model'], 'created': 1,
            'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': 'HEADLESS_SMOKE_OK'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2},
        }) + '\n\ndata: [DONE]\n\n').encode())

    def log_message(self, *_args):
        pass


for helper in ('install-worker-skill.sh', 'safe-extract-worker-skill.py', 'push-worker-skills.sh'):
    assert Path('/opt/agentteams/agent/skills/worker-management/scripts', helper).is_file(), helper

bootstrap = subprocess.run(['python3', '-c', 'from at_telemetry import configure; configure(local_only=True)'],
    env={**os.environ, 'PYTHONPATH': '/opt/agentteams/scripts/lib/telemetry',
        'AGENTTEAMS_OTEL_ENABLED': 'false', 'AGENTTEAMS_LOG_NATIVE_EVENTS': '0'},
    capture_output=True, text=True, timeout=15)
assert bootstrap.returncode == 0, bootstrap.stderr

with tempfile.TemporaryDirectory() as temp:
    root = Path(temp)
    home = root / 'dsh'
    shutil.copytree('/opt/agentteams/dsh-template', home)
    if override := os.getenv('AGENTTEAMS_TEST_ADAPTER_SOURCE'):
        adapter = home / 'profiles/headless/node_modules/agentteams-teamharness-dsh'
        for source in Path(override).glob('*.js'):
            shutil.copyfile(source, adapter / source.name)
    plugin = Path('/opt/agentteams/plugins/teamharness')
    runtime = root / 'runtime.yaml'
    fixture = (plugin / 'adapters/deepseek-harness/fixtures/runtime.yaml').read_text()
    legacy = fixture.replace('role: worker', 'role: standalone').replace(
        '  state: Running', '  state: Running\n  inlineConfig:\n    agents: stale-inline-revision')
    runtime.write_text(legacy)
    workspace = root / 'workspace'
    workspace.mkdir()
    Model.output_file = workspace / 'smoke.txt'
    Model.output_file.write_text('tool replay smoke\n')
    Model.checkpoints = root / '.agentteams/dsh-checkpoints'
    Model.expected_event = '$headless-smoke-first'
    server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        env = {**os.environ,
            'HOME': str(root),
            'DSH_HOME': str(home),
            'DEEPSEEK_API_KEY': 'smoke-not-a-real-key',
            'DEEPSEEK_BASE_URL': f'http://127.0.0.1:{server.server_port}',
            'AGENTTEAMS_CONTROLLER_URL': f'http://127.0.0.1:{server.server_port}',
            'AGENTTEAMS_AUTH_TOKEN': 'fixture-token',
            'AGENTTEAMS_PLUGIN_DIR': str(plugin),
            'TEAMHARNESS_RUNTIME_CONFIG': str(runtime),
            'TEAMHARNESS_WORKSPACE': str(workspace),
            'TEAMHARNESS_DSH_SKILL_ROOT': str(root / 'skills'),
            'TEAMHARNESS_DSH_MODEL': 'deepseek-v4-flash',
            'TEAMHARNESS_PYTHON': os.environ['TEAMHARNESS_PYTHON'],
            'TEAMHARNESS_DSH_SESSION_ID': 'session-headless-smoke',
            'TEAMHARNESS_MATRIX_EVENT_ID': '$headless-smoke-first',
            'TEAMHARNESS_MATRIX_ROOM_ID': '!smoke:matrix',
            'AGENTTEAMS_LOG_CAPTURED': '1',
        }
        missing = subprocess.run(['agentteams-dsh', 'Never run this task against a missing session.'], cwd=workspace,
            env={**env, 'TEAMHARNESS_DSH_SESSION_ID': 'session-missing-cache', 'TEAMHARNESS_DSH_RESUME': 'true'},
            capture_output=True, text=True, timeout=45)
        assert missing.returncode == 75, missing.stderr
        assert Model.calls == 0
        assert not list(Model.checkpoints.glob('*.json'))
        Model.sent_tool = True
        Model.expected_event = '$headless-smoke-legacy'
        old = subprocess.run(['agentteams-dsh', 'Reply HEADLESS_SMOKE_OK.'], cwd=workspace,
            env={**env, 'TEAMHARNESS_MATRIX_EVENT_ID': Model.expected_event}, capture_output=True, text=True, timeout=45)
        assert old.returncode == 0, old.stderr
        assert any('stale-inline-revision' in json.dumps(messages) for messages in Model.agent_requests)
        Model.sent_tool = False
        Model.agent_requests.clear()
        Model.expected_event = '$headless-smoke-first'
        runtime.write_text(legacy.replace('  state: Running', '  state: Running\n  promptSource: workspace-v1'))
        env['TEAMHARNESS_DSH_RESUME'] = 'true'
        result = subprocess.run(['agentteams-dsh', 'Read smoke.txt, then reply HEADLESS_SMOKE_OK.'], cwd=workspace, env=env, capture_output=True, text=True, timeout=45)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == 'HEADLESS_SMOKE_OK', result.stdout
        assert Model.saw_tool_result, Model.tool_messages
        assert Model.calls >= 1, Model.calls

        def check_workspace_prompt(expected):
            assert Model.agent_requests
            for messages in Model.agent_requests:
                system = '\n'.join(m['content'] for m in messages if m['role'] == 'system')
                if expected:
                    assert system.count(expected) == 1, 'Expected exactly one current workspace prompt'
                assert '[AgentTeams workspace prompt slot]' not in system
                assert system.count('Worker Role — Standalone') == 1
                assert 'stale-inline-revision' not in system
                assert system.count('-workspace-revision') == int(bool(expected))
            Model.agent_requests.clear()

        check_workspace_prompt('first-workspace-revision')
        def records(result):
            return [json.loads(line.partition('] ')[2]) for line in result.stderr.splitlines()
                    if line.startswith('[agentteams-native-event] ')]
        native = records(result)
        assert any(record['event'] == 'model.begin' for record in native), native
        assert any(record['event'] == 'model.end' for record in native), native
        tool = next(record for record in native if record['event'] == 'tool.end')
        assert tool['fields']['item_id'] == 'call-smoke-1', tool
        assert tool['fields']['status'] == 'completed', tool
        env.update({'TEAMHARNESS_DSH_RESUME': 'true', 'TEAMHARNESS_MATRIX_EVENT_ID': '$headless-smoke-second'})
        Model.expected_event = '$headless-smoke-second'
        Model.prompt_content = 'second-workspace-revision'
        resumed = subprocess.run(['agentteams-dsh', 'Reply HEADLESS_SMOKE_OK again without tools.'], cwd=workspace, env=env, capture_output=True, text=True, timeout=45)
        assert resumed.returncode == 0, resumed.stderr
        assert resumed.stdout.strip() == 'HEADLESS_SMOKE_OK', resumed.stdout
        check_workspace_prompt('second-workspace-revision')
        sessions = list(root.rglob('session.jsonl*'))
        assert sessions, 'Native DSH session was not written'
        for path in sessions:
            if path.name.endswith('.zstd'):
                journal = subprocess.check_output(['node', '-e',
                    'process.stdout.write(require("node:zlib").zstdDecompressSync(require("node:fs").readFileSync(process.argv[1])))',
                    str(path)])
            else:
                journal = path.read_bytes()
            assert b'-workspace-revision' not in journal, 'Native session persisted the workspace prompt'
        assert '-workspace-revision' not in result.stderr + resumed.stderr
        Model.sent_tool = False
        Model.output_file = workspace / 'missing-file.txt'
        Model.expected_event = '$headless-smoke-tool-failure'
        Model.prompt_content = ''
        env['TEAMHARNESS_MATRIX_EVENT_ID'] = Model.expected_event
        failed_tool = subprocess.run(['agentteams-dsh', 'Read missing-file.txt.'], cwd=workspace, env=env, capture_output=True, text=True, timeout=45)
        assert failed_tool.returncode == 0, failed_tool.stderr
        failure = next(record for record in records(failed_tool) if record['event'] == 'tool.end')
        assert failure['fields']['status'] == 'failed', failure
        assert failure['fields']['error'], failure
        check_workspace_prompt('')
        Model.fail_model = True
        Model.expected_event = '$headless-smoke-model-failure'
        env['TEAMHARNESS_MATRIX_EVENT_ID'] = Model.expected_event
        failed_model = subprocess.run(['agentteams-dsh', 'Reply OK.'], cwd=workspace, env=env, capture_output=True, text=True, timeout=45)
        assert failed_model.returncode != 0, failed_model.stdout
        failure = next(record for record in records(failed_model) if record['event'] == 'turn.failed')
        assert '401' in failure['fields']['error'] or 'Unauthorized' in failure['fields']['error'], failure
        print('Native model HTTP 401 and failed tool retain concrete errors: PASS')
        print('Packaged DSH boot, tool execution, streamed tool ID, and session resume: PASS')
    finally:
        server.shutdown()
