"""Compare packaged AgentTeams runtimes with identical deterministic tool calls.

Mount tests/ at /tests and run python3 /tests/harness_upgrade_smoke.py in
each image with --network none. Set EXPECT_DSH_UPGRADE=1 on the target image.
"""
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from messages_fixture import stream_turn


class Model(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/api/v1/workers/dsh-worker-a/prompt':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'content': self.server.prompt, 'etag': 'fixture'}).encode())
            return
        if self.path.startswith('/api/v1/tasks/room-context?'):
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{}')
            return
        self.send_error(405)

    def mcp(self, body):
        if 'id' not in body:
            self.send_response(202)
            self.end_headers()
            return
        method = body['method']
        self.server.methods.append(method)
        uri = 'fixture://project/brief'
        if method == 'initialize':
            result = {'protocolVersion': body['params']['protocolVersion'],
                      'capabilities': {'tools': {}, 'resources': {}},
                      'serverInfo': {'name': 'fixture', 'version': '1.0'}}
        elif method == 'tools/list':
            result = {'tools': []}
        elif method == 'resources/list':
            result = {'resources': [{'name': 'brief', 'uri': uri}]}
        elif method == 'resources/read':
            assert body['params']['uri'] == uri
            result = {'contents': [{'uri': uri, 'text': self.server.secret}]}
        else:
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'result': result}).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path == '/mcp':
            return self.mcp(body)
        messages_api = self.path == '/v1/messages'
        assert messages_api or self.path == '/v1/chat/completions', self.path
        if os.getenv('DSH_MODEL_API') == 'openai-completions':
            assert self.path == '/v1/chat/completions', self.path
            assert self.headers.get('Authorization') == 'Bearer fixture'
        self.server.route = self.path
        tools = {row.get('function', row)['name']: row.get('function', row)
                 for row in body.get('tools', [])}
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        call = None
        if 'bash' in tools:
            self.server.prompt_ok = self.server.prompt_ok and (self.server.prompt in json.dumps(body)
                                     and '[AgentTeams workspace prompt slot]' not in json.dumps(body))
            self.server.turns += 1
            self.server.tools = tools
            if self.server.turns == 1 and self.server.tool:
                call = ('upgrade-call', *self.server.tool)
            else:
                self.server.history = body['messages']
        if messages_api:
            stream_turn(self, body['model'], tool=call, text=None if call else 'DONE')
            return
        if call:
            call_id, name, args = call
            delta = {'tool_calls': [{'index': 0, 'id': call_id, 'type': 'function',
                     'function': {'name': name, 'arguments': json.dumps(args)}}]}
        else:
            delta = {'content': 'DONE'}
        chunk = {'id': 'upgrade', 'object': 'chat.completion.chunk', 'model': body['model'],
                 'created': 1, 'choices': [{'index': 0, 'delta': {'role': 'assistant', **delta},
                                            'finish_reason': 'tool_calls' if call else 'stop'}]}
        self.wfile.write(('data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n').encode())

    def log_message(self, *_args):
        pass


def compare():
    with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(('127.0.0.1', 0), Model) as server:
        root = Path(temp)
        workspace, home = root / 'workspace', root / 'dsh'
        workspace.mkdir()
        server.secret = secrets.token_hex(12)
        server.methods = []
        server.prompt = 'workspace-' + secrets.token_hex(12)
        (workspace / 'input.txt').write_text(server.secret)
        shutil.copytree('/opt/agentteams/dsh-template', home, symlinks=True)
        plugin = Path('/opt/agentteams/plugins/teamharness')
        config = root / 'runtime.yaml'
        config.write_text((plugin / 'adapters/deepseek-harness/fixtures/runtime.yaml').read_text()
                          .replace('desired:', f'desired:\n  promptSource: workspace-v1\n  mcpServers:\n    - name: fixture\n      url: http://127.0.0.1:{server.server_port}/mcp'))
        env = dict(os.environ, HOME=temp, DSH_HOME=str(home), AGENTTEAMS_PLUGIN_DIR=str(plugin),
                   TEAMHARNESS_RUNTIME_CONFIG=str(config), TEAMHARNESS_WORKSPACE=str(workspace),
                   TEAMHARNESS_DSH_SKILL_ROOT=str(root / 'skills'), TEAMHARNESS_DSH_MODEL='deepseek-v4-flash',
                   TEAMHARNESS_MATRIX_ROOM_ID='!upgrade:local', AGENTTEAMS_LOG_CAPTURED='1',
                   AGENTTEAMS_CONTROLLER_URL=f'http://127.0.0.1:{server.server_port}',
                   AGENTTEAMS_AUTH_TOKEN='fixture',
                   DEEPSEEK_BASE_URL=f'http://127.0.0.1:{server.server_port}/v1', DEEPSEEK_API_KEY='fixture')
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def turn(name, tool, resume=False):
            server.turns, server.history, server.tool, server.tools = 0, [], tool, {}
            server.prompt_ok = True
            current = dict(env, TEAMHARNESS_DSH_SESSION_ID='upgrade-' + name,
                           TEAMHARNESS_MATRIX_EVENT_ID='$' + name + ('-again' if resume else ''),
                           TEAMHARNESS_DSH_RESUME=str(resume).lower())
            current['TEAMHARNESS_NATIVE_TASK_CONTEXT'] = json.dumps({
                'role': 'worker', 'meta': {'room_id': current['TEAMHARNESS_MATRIX_ROOM_ID'],
                'sender_id': '@human:test', 'event_id': current['TEAMHARNESS_MATRIX_EVENT_ID']}})
            result = subprocess.run(['agentteams-dsh', 'Run the local fixture and reply DONE.'],
                                    cwd=workspace, env=current, capture_output=True, text=True, timeout=60)
            assert result.returncode == 0, result.stderr[-1500:]
            assert server.turns == (2 if tool else 1), (server.turns, result.stderr[-800:])
            assert server.prompt_ok, 'workspace prompt missing from model request'
            return json.dumps(server.history, ensure_ascii=False)

        report = {'version': subprocess.check_output(['dsh', '--version'], text=True).strip()}
        try:
            for case in ['control', 'omitted']:
                marker = workspace / case
                args = {'command': f'cat input.txt >> {case} && cat {case}'}
                if case == 'control':
                    args['description'] = 'Write and read the local marker'
                history = turn(case, ('bash', args))
                report[case] = marker.exists() and marker.read_text() == server.secret
                if not report[case]:
                    report[case + '_error'] = history[-350:]
                else:
                    assert server.secret in history
            schema = server.tools['bash']
            report['endpoint'] = server.route
            # rc.4 deliberately advertises description while relaxing execution.
            report['bash_required'] = schema.get('input_schema', schema.get('parameters', {})).get('required', [])
            report['tools'] = sorted(server.tools)
            server.prompt = 'updated-' + secrets.token_hex(12)
            report['resume'] = server.secret in turn('control', None, resume=True)
            if 'apply_patch' in report['tools']:
                patch = '*** Begin Patch\n*** Add File: a.txt\n+alpha\n*** Add File: b.txt\n+beta\n*** End Patch'
                turn('patch', ('apply_patch', {'input': patch}))
                report['two_files'] = all((workspace / path).read_text().strip() == value
                                          for path, value in [('a.txt', 'alpha'), ('b.txt', 'beta')])
            if 'list_mcp_resources' in report['tools']:
                history = turn('list', ('list_mcp_resources', {'server': 'fixture'}))
                report['listed'] = 'resources/list' in server.methods and 'fixture://project/brief' in history
                if not report['listed']:
                    print(history[-350:])
                server.secret = secrets.token_hex(12)
                history = turn('read', ('read_mcp_resource', {'server': 'fixture', 'uri': 'fixture://project/brief'}))
                report['read'] = 'resources/read' in server.methods and server.secret in history
                if not report['read']:
                    print(history[-350:])
            print(json.dumps(report, ensure_ascii=False))
            assert report['control'] and report['resume']
            if os.getenv('EXPECT_DSH_UPGRADE') == '1':
                assert all(report[key] for key in ('omitted', 'two_files', 'listed', 'read'))
        finally:
            server.shutdown()


if __name__ == '__main__':
    compare()
