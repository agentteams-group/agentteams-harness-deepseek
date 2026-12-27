import assert from 'node:assert/strict'
import test from 'node:test'
import { MatrixInteractions } from '../plugins/teamharness/adapters/deepseek-harness/matrix-interactions.js'

const approval = 'org.agentteams.approval'

function fixture(failure) {
  const sent = []
  const transport = new MatrixInteractions({
    url: 'http://matrix.test', room: '!room', token: 'fixture',
    request: async (url, { body }) => {
      sent.push({ url, content: JSON.parse(body) })
      if (sent.length === 1) return failure()
      return Response.json({ event_id: '$ok' })
    },
  })
  transport.approvals.set('request', { request_id: 'request', status: 'pending' })
  return { transport, sent }
}

test('a transient failure retries only the approval receipt with its original Matrix transaction', async () => {
  const { transport, sent } = fixture(() => Response.json({}, { status: 503 }))
  await transport.decided('request', 'allowed-once')
  await transport.decided('request', 'allowed-once')
  assert.equal(sent.length, 2)
  assert.deepEqual(sent[0], sent[1])
  assert.equal(sent[0].content[approval].status, 'approved')
})

test('lost question receipt acknowledgement does not repeat the question', async () => {
  const { transport, sent } = fixture(() => { throw new TypeError('fetch failed') })
  let calls = 0
  transport.wait = async () => { calls++; return { answers: ['done'] } }
  assert.deepEqual(await transport.ask({ questions: [{ id: 'q', question: 'Choose' }] }), { answers: ['done'] })
  assert.equal(calls, 1)
  assert.equal(sent.length, 2)
  assert.deepEqual(sent[0], sent[1])
  assert.equal(sent[0].content['org.agentteams.run'].blocks[0].status, 'answered')
})

test('a forbidden receipt fails without retrying', async () => {
  const { transport, sent } = fixture(() => Response.json({}, { status: 403 }))
  await assert.rejects(transport.decided('request', 'rejected'), { status: 403 })
  assert.equal(sent.length, 1)
})

test('persistent transport errors surface after three attempts', async () => {
  const paths = []
  const transport = new MatrixInteractions({
    url: 'http://matrix.test', room: '!room', token: 'fixture',
    request: async url => { paths.push(url); return Response.json({}, { status: 502 }) },
  })
  transport.approvals.set('request', { request_id: 'request', status: 'pending' })
  await assert.rejects(transport.decided('request', 'rejected'), { status: 502 })
  assert.equal(paths.length, 3)
  assert.equal(new Set(paths).size, 1)
})
