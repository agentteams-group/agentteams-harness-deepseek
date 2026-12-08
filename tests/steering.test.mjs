import { test } from 'node:test'
import assert from 'node:assert/strict'
import { connect } from 'node:net'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { openSteering } from '../plugins/teamharness/adapters/deepseek-harness/steering.js'

test('native steering is ordered, persisted and deduplicated without cancellation', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'at-steer-'))
  const path = join(directory, 'control.sock')
  const received = []
  let flushed = 0
  let failFlush = false
  const persistedSources = []
  const committedSources = []
  const agent = { status: 'running', steer: message => received.push(message) }
  const server = await openSteering(path, agent, {
    message: request => ({ id: request.event_id, text: request.body }),
    flush: async (request, source) => {
      if (failFlush) throw new Error('session flush failed')
      assert.equal(source, request.event_id)
      committedSources.push(source)
      flushed++
    },
    beforeSteer: async request => {
      persistedSources.push(request.event_id)
      if (request.event_id === '$race') agent.status = 'idle'
      return request.event_id
    },
  })
  const send = request => new Promise((resolve, reject) => {
    const socket = connect(path)
    let response = ''
    socket.setEncoding('utf8')
    socket.on('error', reject)
    socket.on('connect', () => socket.write(JSON.stringify(request) + '\n'))
    socket.on('data', part => { response += part })
    socket.on('end', () => resolve(JSON.parse(response)))
  })
  try {
    for (const event_id of ['$one', '$two', '$one']) {
      assert.deepEqual(await send({ event_id, body: 'same text' }), { accepted: true })
    }
    assert.deepEqual(received, [{ id: '$one', text: 'same text' }, { id: '$two', text: 'same text' }])
    assert.equal(flushed, 2)
    assert.deepEqual(persistedSources, ['$one', '$two'])
    assert.deepEqual(await send({ event_id: '$race', body: 'persisted before native completion' }), { accepted: false })
    assert.equal(flushed, 2)
    assert.deepEqual(persistedSources, ['$one', '$two', '$race'])
    assert.deepEqual(committedSources, ['$one', '$two'])
    agent.status = 'idle'
    assert.deepEqual(await send({ event_id: '$late', body: 'late' }), { accepted: false })
    assert.equal(received.length, 2)

    agent.status = 'running'
    failFlush = true
    assert.match((await send({ event_id: '$retry', body: 'same text' })).error, /session flush failed/)
    failFlush = false
    assert.deepEqual(await send({ event_id: '$retry', body: 'same text' }), { accepted: true })
    assert.equal(received.filter(input => input.id === '$retry').length, 1)
    assert.deepEqual(committedSources, ['$one', '$two', '$retry'])
  } finally {
    await server.close()
    await rm(directory, { recursive: true })
  }
})
