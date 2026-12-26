import assert from 'node:assert/strict'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { apply } from '../plugins/teamharness/adapters/deepseek-harness/context.js'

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
