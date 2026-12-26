import assert from 'node:assert/strict'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { apply, reportingTime } from '../plugins/teamharness/adapters/deepseek-harness/context.js'

test('refresh the Matrix sender zone on resume and never carry forward stale or malformed output', () => {
  const env = { TEAMHARNESS_MATRIX_EVENT_ID: '$event', TEAMHARNESS_MATRIX_ROOM_ID: '!dm:test',
    TEAMHARNESS_MATRIX_SENDER: '@human:test', AGENTTEAMS_MATRIX_USER_ID: '@worker:test' }
  for (const zone of ['Asia/Tokyo', 'America/New_York']) {
    let args
    const hint = reportingTime(env, (_file, argv) => { args = argv; return `12:00 (${zone})\n` })
    assert.deepEqual(args, ['time', '--room', '!dm:test', '--sender', '@human:test'])
    assert.ok(hint.includes(zone))
  }
  for (const run of [() => { throw Error('timeout') }, () => 'bad\nanswer (Injected)']) {
    assert.match(reportingTime(env, run), /UTC/)
  }
  for (const change of [{ TEAMHARNESS_MATRIX_SENDER: '@worker:test' }, { TEAMHARNESS_MATRIX_EVENT_ID: 'internal' },
    { TEAMHARNESS_NATIVE_TASK_CONTEXT: '{"meta":{"teamharness_coordination":true}}' },
    { TEAMHARNESS_DSH_COMPACT: 'true' }]) {
    assert.equal(reportingTime({ ...env, ...change }, () => assert.fail()), '')
  }
})

test('standalone reports use trusted Matrix timezone context without a team', t => {
  const pluginDir = mkdtempSync(join(tmpdir(), 'standalone-time-'))
  t.after(() => rmSync(pluginDir, { recursive: true, force: true }))
  const runtimeConfigPath = join(pluginDir, 'runtime.yaml')
  writeFileSync(runtimeConfigPath, JSON.stringify({
    member: { name: 'a', runtimeName: 'a', role: 'standalone',
      matrixUserId: '@a:test', personalRoomId: '!dm:test' },
  }))
  let prompt
  apply({ effect: fn => fn(), systemPrompt: { section: ({ text }) => { prompt = text } } },
    { pluginDir, runtimeConfigPath })
  assert.match(prompt, /agt time --room .* --sender /)
  assert.match(prompt, /TEAMHARNESS_MATRIX_ROOM_ID/)
  assert.match(prompt, /TEAMHARNESS_MATRIX_SENDER/)
  assert.match(prompt, /Do not invent a Team/)
})
