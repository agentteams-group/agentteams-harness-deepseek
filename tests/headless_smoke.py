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
        assert self.path == '/v1/messages', self.path
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if type(self).fail_model:
            self.send_response(401)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"native model Unauthorized HTTP 401","type":"invalid_api_key"}}')
            return
        if request.get('tools'):
            type(self).agent_requests.append(request)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if any(type(self).expected_event in path.read_text() for path in type(self).checkpoints.glob('*.json')):
                    break
                time.sleep(0.01)
            else:
                raise AssertionError('Native input must be checkpointed before the model answers')
        assert request['model'] == 'deepseek-v4-flash', request['model']
        type(self).calls += 1
        tool_results = [
            block
            for message in request['messages']
            for block in message.get('content', [])
            if isinstance(block, dict) and block.get('type') == 'tool_result'
        ]
        type(self).tool_messages.extend(tool_results)
        if any('tool replay smoke' in json.dumps(block) for block in tool_results):
            type(self).saw_tool_result = True
        # Auxiliary model calls (for example session titles) have no tools and
        # may race the agent request. Send the fixture only to the agent.
        if not type(self).sent_tool and any(t.get('name') == 'read' for t in request.get('tools', [])):
            type(self).sent_tool = True
            arguments = json.dumps({'file_path': str(type(self).output_file)})
            self._stream(request['model'], [
                ('message_start', {'type': 'message_start', 'message': {
                    'id': 'msg-smoke-tool', 'type': 'message', 'role': 'assistant',
                    'model': request['model'], 'content': [], 'stop_reason': None, 'stop_sequence': None,
                    'usage': {'input_tokens': 1, 'output_tokens': 0}}}),
                ('content_block_start', {'type': 'content_block_start', 'index': 0, 'content_block': {
                    'type': 'tool_use', 'id': 'call-smoke-1', 'name': 'read', 'input': {}}}),
                ('content_block_delta', {'type': 'content_block_delta', 'index': 0, 'delta': {
                    'type': 'input_json_delta', 'partial_json': arguments}}),
                ('content_block_stop', {'type': 'content_block_stop', 'index': 0}),
                ('message_delta', {'type': 'message_delta', 'delta': {
                    'stop_reason': 'tool_use', 'stop_sequence': None}, 'usage': {'output_tokens': 1}}),
                ('message_stop', {'type': 'message_stop'}),
            ])
            return
        self._stream(request['model'], [
            ('message_start', {'type': 'message_start', 'message': {
                'id': 'msg-smoke-text', 'type': 'message', 'role': 'assistant',
                'model': request['model'], 'content': [], 'stop_reason': None, 'stop_sequence': None,
                'usage': {'input_tokens': 1, 'output_tokens': 0}}}),
            ('content_block_start', {'type': 'content_block_start', 'index': 0, 'content_block': {
                'type': 'text', 'text': ''}}),
            ('content_block_delta', {'type': 'content_block_delta', 'index': 0, 'delta': {
                'type': 'text_delta', 'text': 'HEADLESS_SMOKE_OK'}}),
            ('content_block_stop', {'type': 'content_block_stop', 'index': 0}),
            ('message_delta', {'type': 'message_delta', 'delta': {
                'stop_reason': 'end_turn', 'stop_sequence': None}, 'usage': {'output_tokens': 1}}),
            ('message_stop', {'type': 'message_stop'}),
        ])

    def _stream(self, model, events):
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        for event_type, event in events:
            self.wfile.write(('event: %s\ndata: %s\n\n' % (event_type, json.dumps(event))).encode())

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
        assert any('stale-inline-revision' in json.dumps(request) for request in Model.agent_requests)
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
            for request in Model.agent_requests:
                parts = [request.get('system') or '']
                for message in request.get('messages', []):
                    if message.get('role') != 'system':
                        continue
                    content = message.get('content')
                    if isinstance(content, str):
                        parts.append(content)
                    elif isinstance(content, list):
                        parts.extend(block.get('text', '') for block in content
                                     if isinstance(block, dict))
                system = '\n'.join(parts)
                # DSH 0.3.0 keeps the earlier system prompt and appends a
                # replacement block when a section changes on resume. The
                # latest teamharness:collaboration block is the effective one.
                marker = 'The following replaces the earlier instructions from teamharness:collaboration.'
                effective = system.rsplit(marker, 1)[1] if marker in system else system
                if expected:
                    assert effective.count(expected) == 1, 'Expected exactly one current workspace prompt'
                assert '[AgentTeams workspace prompt slot]' not in system
                assert effective.count('Worker Role — Standalone') == 1
                assert 'stale-inline-revision' not in effective
                assert effective.count('-workspace-revision') == int(bool(expected))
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
        sessions = list(root.rglob('session*.jsonl*'))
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
