import assert from 'node:assert/strict'
import test from 'node:test'
import { MatrixInteractions } from '../plugins/teamharness/adapters/deepseek-harness/matrix-interactions.js'

test('malformed replies do not cancel a live question or consume a later valid answer', async () => {
  const sender = '@owner:example.com'
  const room = '!dm:example.com'
  const client = new MatrixInteractions({ url: 'https://matrix.example.com', room, sender })
  const cards = []
  const choices = { id: 'formats', selected: ['CSV', 'JSON'] }
  const text = { id: 'extra', selected: [], custom: '补充说明' }
  let polls = 0
  client.api = async (path, body) => {
    if (body) {
      cards.push(body['org.agentteams.run'].blocks[0])
      return { event_id: '$' + cards.length }
    }
    if (!polls++) return { next_batch: 'first' }
    assert.equal(polls, 2)
    const replies = [[null, text], [choices, null], [choices, choices],
      [{ ...choices, selected: ['CSV', 'CSV'] }, text], [text, choices]]
    const events = replies.map((responses, i) => ({
      type: 'm.room.message', sender, event_id: '$reply' + i,
      content: { 'com.agentteams.answer': {
        kind: 'ask_user', confirmation_id: cards[0].confirmation_id, responses,
      } },
    }))
    return { next_batch: 'second', rooms: { join: { [room]: { timeline: { events } } } } }
  }
  const result = await client.ask({ questions: [
    { id: choices.id, question: '输出格式？', multiSelect: true, options: [{ label: 'CSV' }, { label: 'JSON' }] },
    { id: text.id, question: '其他要求？' },
  ] })
  assert.deepEqual(result.answers, [{ ...choices, custom: undefined }, text])
  assert.deepEqual(cards.map(c => c.status), ['pending', 'answered'])
  assert.equal(cards[0].confirmation_id, cards[1].confirmation_id)
})
