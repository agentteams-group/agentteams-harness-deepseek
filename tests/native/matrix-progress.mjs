import assert from 'node:assert/strict'
import test from 'node:test'
import { SessionStore } from '@deepseek-ai/dsh-session-store'
import { sessionContext, openSession } from './session-fixture.mjs'
const { installMatrixInteractions } = await import(process.env.AGENTTEAMS_INTERACTIONS_MODULE
  ?? new URL('../../plugins/teamharness/adapters/deepseek-harness/matrix-interactions.js', import.meta.url).href)

test('native delegation exposes the display label on its progress row', async () => {
  const ctx = await sessionContext()
  await ctx.plugin(SessionStore).await()
  const sent = []
  const transport = installMatrixInteractions(ctx, {url:'http://matrix.test', token:'test', room:'!task', sender:'@owner',
    request: async (_url, options) => {
      if (options.method === 'GET') return Response.json({errcode:'M_NOT_FOUND'}, {status:404})
      sent.push(JSON.parse(options.body))
      return Response.json({event_id:'$child'})
    }})
  const { session } = await openSession(ctx, 'child-progress', '/tmp')
  transport.bindProgress(session, 'child-run')
  session.append('tool/call', {turn:1,step:1,callId:'child',name:'subagent',
    arguments:JSON.stringify({description:'扫描目录',prompt:'较长任务说明'})})
  await transport.flush()
  const block = sent[0]['org.agentteams.run'].blocks[0]
  assert.equal(block.subagents[0].task, '扫描目录')
  assert.equal(block.subagents[0].name, 'DeepSeek-1')
  assert.equal(block.subagents[0].status, 'running')
  assert.equal(block.subagent_action, 'spawn_agent')
  assert.equal(block.subagent_target, '扫描目录')
  await ctx.registry.delete(SessionStore)
})

test('activation receipts do not finish children and only the matching run can settle a row', async t => {
  const ctx = await sessionContext()
  await ctx.plugin(SessionStore).await()
  t.after(() => ctx.registry.delete(SessionStore))
  const sent = []
  const transport = installMatrixInteractions(ctx, {url:'http://matrix.test', token:'test', room:'!task', sender:'@owner',
    request: async (_url, options) => {
      if (options.method === 'GET') return Response.json({errcode:'M_NOT_FOUND'}, {status:404})
      sent.push(JSON.parse(options.body))
      return Response.json({event_id:'$' + sent.length})
    }})
  const { session } = await openSession(ctx, 'parent', '/tmp')
  transport.bindProgress(session, 'parent-run')
  const delegate = (name, tool, number) => {
    session.append('tool/call', {turn:1, step:1, callId:name, name:tool,
      arguments:JSON.stringify({description:'扫描目录', prompt:'检查文件'})})
    const info = {parentSessionId:session.id, id:'child-session-' + number, runId:'run-' + number, local:true, provider:'spawn'}
    if (tool === 'fork') ctx.emit('subagent/start', info)
    session.append('subagent/catalog', {version:3, childId:info.id, childCreatedAt:Date.now(), mode:'spawn', label:'扫描目录', name})
    if (tool === 'subagent') ctx.emit('subagent/start', info)
    return info
  }
  const result = name => session.append('tool/result', {turn:1, step:1, meta:{kind:'activation', name},
    message:{role:'user', source:{kind:'tool', callId:name}, content:[{type:'tool-result', toolCallId:name,
      isError:false, content:[{type:'text', text:'started subagent ' + name}]}]}}, {surfaceOp:'append'})
  const end = (info, stopReason) => ctx.emit('subagent/end', {...info, stopReason, lastAssistantMessage:['private output']})
  const child = row => row['m.new_content']['org.agentteams.run'].blocks[0].subagents[0]
  const first = delegate('scout', 'subagent', 1)
  const second = delegate('reader', 'fork', 2)
  result('reader')
  result('scout')
  await transport.flush()
  assert.deepEqual(sent.slice(2).map(row => child(row).status), ['running','running'])
  end({...first, parentSessionId:'other'}, 'completed')
  end({...first, runId:'old'}, 'completed')
  end({...first, id:'unrelated'}, 'completed')
  end(second, 'error')
  end(first, 'completed')
  end(first, 'error')
  await transport.flush()
  assert.deepEqual(sent.slice(4).map(row => [row['m.relates_to'].event_id, child(row).name, child(row).status]),
    [['$2','reader','failed'], ['$1','scout','completed']])
  const fast = delegate('fast', 'subagent', 3)
  end(fast, 'aborted')
  result('fast')
  await transport.flush()
  assert.equal(child(sent.at(-1)).status, 'stopped')
  // No catalog mapping means only activation is known. Never guess by task text.
  session.append('tool/call', {turn:1, step:1, callId:'unknown', name:'subagent',
    arguments:JSON.stringify({description:'扫描目录', prompt:'检查文件'})})
  result('unknown')
  await transport.flush()
  assert.equal(child(sent.at(-1)).status, 'created')
  // The parent can yield while the child is still running. Edit the existing row only.
  const late = delegate('late', 'fork', 4)
  result('late')
  session.append('turn/end', {turn:1, reason:{kind:'completed'}})
  await transport.flush()
  const before = sent.length
  end(late, 'completed')
  await transport.flush()
  assert.equal(sent.length, before + 1)
  assert.equal(sent.at(-1)['m.relates_to'].event_id, '$' + (before - 2))
  assert.equal(child(sent.at(-1)).status, 'completed')
  assert.ok(!JSON.stringify(sent).includes('private output'))
})

test('native session tool events publish exact IDs, arguments, results and edits without entering model input', async () => {
  const ctx = await sessionContext()
  await ctx.plugin(SessionStore).await()
  const sent = []
  const transport = installMatrixInteractions(ctx, {
    url: 'http://matrix.test', token: 'private-matrix-token', room: '!task', sender: '@owner',
    request: async (_url, options) => {
      if (options.method === 'GET') return Response.json({errcode: 'M_NOT_FOUND'}, {status: 404})
      sent.push(JSON.parse(options.body)); return Response.json({event_id: '$' + sent.length})
    },
  })
  const { session } = await openSession(ctx, 'progress-test', '/tmp')
  transport.bindProgress(session, 'deepseek:task:one:1')
  session.append('turn/start', {turn: 1})
  session.append('assistant/message', {turn: 1, step: 1, message: {role: 'assistant', content: [
    {type: 'reasoning', text: '检查页面交互。'}, {type: 'tool-call', id: 'read-1', name: 'read', arguments: '{}'},
  ]}}, {surfaceOp: 'append'})
  session.append('tool/call', {turn: 1, step: 1, callId: 'read-1', name: 'read', arguments: '{"path":"index.html","token":"private-matrix-token"}'})
  session.append('tool/call', {turn: 1, step: 1, callId: 'read-2', name: 'read', arguments: '{"path":"missing.html"}'})
  const result = (id, text, isError) => ({turn: 1, step: 1, message: {role: 'user', source: {kind: 'tool', callId: id},
    content: [{type: 'tool-result', toolCallId: id, isError, content: [{type: 'text', text}]}]}})
  session.append('tool/result', result('read-2', 'not found; Authorization: Bearer unknown-private-token', true), {surfaceOp: 'append'})
  session.append('tool/result', result('read-1', '<html>ok</html>', false), {surfaceOp: 'append'})
  session.append('turn/end', {turn: 1, reason: {kind: 'completed'}})
  await transport.flush()
  assert.equal(sent.length, 6)
  const blocks = sent.map(content => (content['m.new_content'] ?? content)['org.agentteams.run'].blocks[0])
  assert.equal(blocks[0].type, 'thinking')
  assert.equal(blocks[0].content, '检查页面交互。')
  assert.deepEqual(blocks.slice(1,5).map(block => [block.tool_call_id, block.status]), [
    ['read-1','running'], ['read-2','running'], ['read-2','failed'], ['read-1','succeeded'],
  ])
  assert.deepEqual(blocks[4].arguments, {path: 'index.html', token: '[REDACTED]'})
  assert.equal(blocks[4].result[0].text, '<html>ok</html>')
  assert.equal(sent[3]['m.relates_to'].event_id, '$3')
  assert.equal(sent[4]['m.relates_to'].event_id, '$2')
  assert.ok(!JSON.stringify(sent).includes('unknown-private-token'))
  for (const outer of sent) {
    const content = outer['m.new_content'] ?? outer
    assert.equal(content['org.agentteams.progress_only'], true)
    assert.equal(content['org.agentteams.run'].run_id, 'deepseek:task:one:1')
    assert.deepEqual(content['m.mentions'], {user_ids: []})
    assert.ok(!JSON.stringify(outer).includes('private-matrix-token'))
  }
  assert.deepEqual(blocks[5], {type: 'end', kind: 'quiet', title: '已处理'})
  transport.bindProgress(session, 'deepseek:task:two:1', true)
  session.append('turn/end', {turn: 2, reason: {kind: 'completed'}})
  await transport.flush()
  assert.equal(sent.length, 7, 'Task result also closes its progress without an extra business answer')
  transport.bindProgress(session, 'deepseek:task:three:1', true)
  session.append('turn/end', {turn: 3, reason: {kind: 'error'}})
  await transport.flush()
  assert.equal(sent.at(-1)['org.agentteams.run'].blocks[0].kind, 'failed')
  transport.bindProgress(session, 'deepseek:message:four')
  session.append('assistant/message', {turn: 4, step: 1, message: {role: 'assistant', content: [
    {type: 'text', text: '已回复'},
  ]}}, {surfaceOp: 'append'})
  session.append('turn/end', {turn: 4, reason: {kind: 'completed'}})
  await transport.flush()
  assert.deepEqual(sent.at(-1)['org.agentteams.run'].blocks[0], {type: 'end', kind: 'completed', title: '已完成'})
  assert.ok(!session.snapshotEvents().some(event => event.data?.['org.agentteams.run']))
  await ctx.registry.delete(SessionStore)
})

test('progress refuses encrypted rooms and does not reinterpret display failure as a native result', async () => {
  const ctx = await sessionContext()
  await ctx.plugin(SessionStore).await()
  let sent = 0
  const transport = installMatrixInteractions(ctx, {url:'http://matrix.test', token:'test', room:'!private', sender:'@owner',
    request: async (_url, options) => {
      if (options.method === 'GET') return Response.json({algorithm:'m.megolm.v1.aes-sha2'})
      sent++; return Response.json({event_id:'$leak'})
    }})
  const { session } = await openSession(ctx, 'encrypted-progress', '/tmp')
  transport.bindProgress(session, 'own-run')
  session.append('tool/call', {turn:1,step:1,callId:'private',name:'read',arguments:'{"path":"private.txt"}'})
  await transport.flush()
  assert.equal(sent, 0)
  assert.equal(session.snapshotEvents().at(-1).type, 'tool/call')
  await ctx.registry.delete(SessionStore)
})

test('reasoning chunks publish before the message and close on the original event', async () => {
  const ctx = await sessionContext()
  await ctx.plugin(SessionStore).await()
  const sent = []
  const transport = installMatrixInteractions(ctx, {
    url: 'http://matrix.test', token: 'private-matrix-token', room: '!task', sender: '@owner',
    request: async (_url, options) => {
      if (options.method === 'GET') return Response.json({errcode: 'M_NOT_FOUND'}, {status: 404})
      sent.push(JSON.parse(options.body)); return Response.json({event_id: '$' + sent.length})
    },
  })
  const { session } = await openSession(ctx, 'stream-test', '/tmp')
  transport.bindProgress(session, 'deepseek:task:one:1')
  session.append('turn/start', {turn: 1})
  for (const text of ['first', ' second']) {
    session.append('assistant/chunk', {turn: 1, step: 1, chunk: {type: 'reasoning-delta', index: 0, text}})
  }
  await transport.flush()
  assert.equal(sent.length, 1)
  assert.equal(sent[0]['org.agentteams.run'].blocks[0].isStreaming, true)
  session.append('assistant/message', {turn: 1, step: 1, message: {role: 'assistant', content: [
    {type: 'reasoning', text: 'first second final'},
  ]}}, {surfaceOp: 'append'})
  await transport.flush()
  assert.deepEqual(sent[1]['m.relates_to'], {rel_type: 'm.replace', event_id: '$1'})
  assert.equal(sent[1]['m.new_content']['org.agentteams.run'].blocks[0].content, 'first second final')
})
