import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { TurnBridge } from '../plugins/teamharness/adapters/deepseek-harness/turn-bridge.js'

test('one interpreter per turn, fresh calls, no replay on loss', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-bridge-'))
  t.after(() => rmSync(dir, {recursive:true, force:true}))
  writeFileSync(join(dir, 'task_recovery_rpc.py'), `
import os
def execute(request):
    if request["action"] == "die": os._exit(1)
    if request["action"] == "fail": raise ValueError("conflict")
    return [os.getpid(), request["event_key"], request["runtime"], request["device_delivery"]]
`)
  writeFileSync(join(dir, 'task_native.py'), `
import os
def invoke(request):
    return [os.getpid(), os.environ.get("AT_OTEL_TRACEPARENT")]
`)
  const bridge = new TurnBridge({...process.env, PYTHONPATH:dir, AGENTTEAMS_PLUGIN_DIR:dir})
  t.after(() => bridge.close())
  const [a,b] = await Promise.all(['a','b'].map(event_key => bridge.rpc('matrix.native.get', {event_key})))
  assert.deepEqual(a,[b[0],'a','deepseek-harness',true])
  assert.equal(b[1],'b')
  await assert.rejects(bridge.rpc('fail',{}), /conflict/)
  assert.deepEqual(await bridge.context({operation:'sources'}, {traceparent:'first'}),[a[0],'first'])
  assert.deepEqual(await bridge.context({operation:'schema'}, {}),[a[0],null])
  await assert.rejects(bridge.context({operation:'task'}, {}))
  await Promise.all([assert.rejects(bridge.rpc('die',{})), assert.rejects(bridge.rpc('matrix.native.get',{event_key:'c'}))])
})
