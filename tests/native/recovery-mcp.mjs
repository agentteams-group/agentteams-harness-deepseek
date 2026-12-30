// Actual DSH subprocess scrubber and MCP transport; Task HTTP server is a fixture.
import assert from 'node:assert/strict'
import test from 'node:test'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { createServer } from 'node:http'
import { mkdtemp, readFile, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { parse } from 'yaml'
import { scrubbedParentEnv } from '@deepseek-ai/dsh-subprocess'
import { assertSupportedJsonSchema } from '@deepseek-ai/dsh-tools'
import { Client } from '@modelcontextprotocol/client'
import { StdioClientTransport } from '@modelcontextprotocol/client/stdio'

test('native Task MCP retains supervisor ownership and credential-file scope after env scrubbing', { timeout: 20000 }, async () => {
  const root = await mkdtemp(join(tmpdir(), 'dsh-recovery-mcp-'))
  const core = process.env.AGENTTEAMS_CORE_SOURCE
  const plugin = core ? join(core, 'plugins/teamharness') : '/opt/agentteams/plugins/teamharness'
  const adapter = core ? new URL('../../plugins/teamharness/adapters/deepseek-harness/', import.meta.url).pathname
    : join(plugin, 'adapters/deepseek-harness')
  const runtime = join(root, 'runtime.yaml')
  const token = join(root, 'token')
  await writeFile(token, 'native-fixture-token', { mode: 0o600 })
  await writeFile(runtime, await readFile(join(adapter, 'fixtures/runtime.yaml')))
  const execution = { instance_id: 'actual-native-start', process_id: 'supervisor-start', generation: 2,
    checkpoint: { version: 3, completed_steps: ['one'] } }
  const calls = []
  const server = createServer(async (request, response) => {
    try {
      assert.equal(request.headers.authorization, 'Bearer native-fixture-token')
      assert.equal(request.headers['x-agentteams-process-id'], 'supervisor-start')
      calls.push(request.method)
      let result
      if (request.method === 'GET') {
        // The standalone image pins Core before scoped checkpoint reads.
        // Core builds use the same fixture with a task and team filter.
        const url = new URL(request.url, 'http://localhost')
        assert.equal(url.pathname, '/api/v1/tasks/recoverable')
        if (url.search) {
          assert.deepEqual([...url.searchParams].sort(), [['task_id', 'stable'], ['team', 'dsh-smoke-team']])
        }
        result = { instance_id: execution.instance_id, tasks: [{ team_id: 'dsh-smoke-team', etag: '"fixture-v1"',
          task: { task_id: 'stable', status: 'in_progress', execution } }] }
      } else {
        assert.equal(request.url, '/api/v1/tasks/stable/execution?team=dsh-smoke-team')
        assert.equal(request.headers['if-match'], '"fixture-v1"')
        const chunks = []
        for await (const chunk of request) chunks.push(chunk)
        const body = JSON.parse(Buffer.concat(chunks))
        assert.equal(body.action, 'checkpoint')
        assert.equal(body.process_id, execution.process_id)
        assert.equal(body.instance_id, execution.instance_id)
        assert.equal(body.checkpoint.version, 4)
        result = { execution: { ...execution, checkpoint: body.checkpoint } }
      }
      response.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(result))
    } catch (error) {
      response.writeHead(500).end(String(error))
    }
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  const python = process.env.TEAMHARNESS_PYTHON
  assert.ok(python, 'The image must provide the same Python executable as the production adapter')
  Object.assign(process.env, { AGENTTEAMS_PROCESS_ID: execution.process_id, AGENTTEAMS_AUTH_TOKEN_FILE: token,
    AGENTTEAMS_CONTROLLER_URL: `http://127.0.0.1:${server.address().port}`, AGENTTEAMS_AGENT_ROLE: 'worker',
    AGENTTEAMS_PLUGIN_DIR: plugin, TEAMHARNESS_WORKSPACE: root, TEAMHARNESS_RUNTIME_CONFIG: runtime,
    PYTHONPATH: core ? join(core, 'shared/lib') : '/opt/agentteams/scripts/lib' })
  // Use the real adapter's explicit env and the SDK's real scrubber, exactly
  // as its stdio factory does. Credential-shaped file paths are scrubbed too.
  assert.equal(scrubbedParentEnv().AGENTTEAMS_AUTH_TOKEN_FILE, undefined)
  const config = await readFile(join(adapter, 'cordis.patch.yml'), 'utf8')
  const envYaml = config.split('        env:\n')[1].split('        failOnStartupError:')[0]
  const env = parse(envYaml, { customTags: [{ tag: 'tag:yaml.org,2002:js',
    resolve: expression => Function('process', `return (${expression})`)(process) }] })
  const transport = new StdioClientTransport({ command: python, args: ['mcp/server.py'],
    cwd: plugin, env: { ...scrubbedParentEnv(), ...env } })
  const client = new Client({ name: 'recovery-native-scope-test', version: '1' })
  try {
    await client.connect(transport)
    const { tools } = await client.listTools()
    const task = tools.find(tool => tool.name === 'task')
    assert.ok(task, 'The SDK must discover the Task tool')
    assert.ok(!tools.some(tool => ['taskflow', 'projectflow'].includes(tool.name)))
    for (const tool of tools) assertSupportedJsonSchema(tool.inputSchema)
    const actions = task.inputSchema.properties.action.enum
    for (const action of ['begin', 'submit']) assert.ok(actions.includes(action))
    assert.ok(!actions.includes('checkpoint_task'))
    // The supervisor persists checkpoints outside the model's tool list.
    const { stdout } = await promisify(execFile)(python, ['-c', [
      'import json',
      'from task_recovery import Recovery',
      'print(json.dumps(Recovery().checkpoint("stable", "dsh-smoke-team", {"version":4,"completed_steps":["one"],"remaining_steps":["two"]})))',
    ].join('\n')], { cwd: plugin, env: { ...scrubbedParentEnv(), ...env }, timeout: 10000 })
    assert.equal(JSON.parse(stdout).execution.checkpoint.version, 4)
    assert.deepEqual(calls, ['GET', 'POST'])
  } finally {
    await client.close()
    await new Promise(resolve => server.close(resolve))
    await rm(root, { recursive: true, force: true })
  }
})
