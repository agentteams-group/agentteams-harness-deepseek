import assert from 'node:assert/strict'
import test from 'node:test'

import { creationHint, matrixEventMessageId } from '../plugins/teamharness/adapters/deepseek-harness/message-id.js'
import { executeAttempt, executeTaskAttempt } from '../plugins/teamharness/adapters/deepseek-harness/turn.js'


test('a retry gets a new stable DSH message id', () => {
  const firstAttempt = matrixEventMessageId('$matrix-event', 1)
  const secondAttempt = matrixEventMessageId('$matrix-event', 2)

  assert.equal(matrixEventMessageId('$matrix-event', 1), firstAttempt)
  assert.equal(matrixEventMessageId('$matrix-event', 2), secondAttempt)
  assert.notEqual(secondAttempt, firstAttempt)
})
test('a failed turn is followed by a real retry and the completed retry is reusable', async () => {
  const firstId = matrixEventMessageId('$matrix-event', 1)
  const retryId = matrixEventMessageId('$matrix-event', 2)
  let events = [
    { seq: 0, type: 'user/message', data: { id: firstId } },
    { seq: 1, type: 'turn/start', data: {} },
    { seq: 2, type: 'turn/end', data: { reason: { kind: 'error', error: { code: 'HTTP_503' } } } },
  ]
  let followups = 0
  let flushes = 0
  const options = {
    getEvents: () => events,
    id: retryId,
    firstSeq: 3,
    eventId: '$matrix-event',
    followup: () => {
      followups += 1
      events.push({ seq: 3, type: 'user/message', data: { id: retryId } })
    },
    whenIdle: async () => {
      // DSH exposes session events as a fresh snapshot after the turn.
      events = events.concat(
        { seq: 4, type: 'turn/start', data: {} },
        { seq: 5, type: 'assistant/message', data: { message: { content: [{ type: 'text', text: 'recovered' }] } } },
        { seq: 6, type: 'turn/end', data: { reason: { kind: 'completed' } } },
      )
    },
    flush: async () => { flushes += 1 },
  }

  const recovered = await executeAttempt(options)
  assert.equal(recovered.text, 'recovered')
  assert.equal(recovered.reason.kind, 'completed')
  assert.equal(followups, 1)
  assert.equal(flushes, 1)

  await executeAttempt({
    ...options,
    followup: () => { throw new Error('completed retry must not run twice') },
    whenIdle: async () => { throw new Error('completed retry must not wait again') },
    flush: async () => { throw new Error('completed retry must not flush again') },
  })
})

test('a capped Task turn continues once from its flushed native session', async () => {
  const ids = ['first', 'continuation']
  const events = []
  const followed = []
  let flushed = 0
  function options(id) {
    return { getEvents: () => events, firstSeq: events.length, id, eventId: id,
      followup: () => { followed.push(id); events.push({ seq: events.length, type: 'user/message', data: { id } }) },
      whenIdle: async () => {
        events.push({ seq: events.length, type: 'turn/start', data: {} },
          { seq: events.length + 1, type: 'turn/end', data: { reason: { kind: 'max-tokens' } } })
      },
      flush: async () => { flushed += 1 } }
  }
  const resume = () => { assert.equal(flushed, 1); return options(ids[1]) }
  const capped = await executeTaskAttempt(options(ids[0]), resume)
  assert.equal(capped.reason.kind, 'max-tokens')
  assert.deepEqual(followed, ids)
  assert.equal(flushed, 2)
  await executeTaskAttempt(options(ids[0]), () => options(ids[1]))
  assert.deepEqual(followed, ids)
})

test('ordinary turns and an unverified execution never get an output-limit continuation', async () => {
  const events = [
    { seq: 0, type: 'user/message', data: { id: 'original' } },
    { seq: 1, type: 'turn/start', data: {} },
    { seq: 2, type: 'turn/end', data: { reason: { kind: 'max-tokens' } } },
  ]
  const options = { getEvents: () => events, id: 'original' }
  assert.equal((await executeTaskAttempt(options)).reason.kind, 'max-tokens')
  await assert.rejects(executeTaskAttempt(options, () => { throw new Error('unverified effect') }), /unverified effect/)
})


test('creation metadata is confined to the current turn and single inputs are auto-bound', () => {
  const first = { inputId: 'first-ref', eventId: '$one', userId: '@me' }
  const second = { inputId: 'second-ref', eventId: '$two', userId: '@me' }
  const single = creationHint({ role: 'leader', sources: [first] })
  assert.match(single, /Omit inputId/)
  assert.doesNotMatch(single, /first-ref/)
  const multiple = creationHint({ role: 'manager', sources: [first, second] })
  assert.match(multiple, /first-ref.*second-ref/)
  assert.doesNotMatch(multiple, /@me/)
  assert.equal(creationHint({ role: 'worker', sources: [first] }), '')
})
