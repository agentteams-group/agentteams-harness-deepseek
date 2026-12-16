import assert from 'node:assert/strict'
import test from 'node:test'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { captureContext, compactContext } from '../plugins/teamharness/adapters/deepseek-harness/context-usage.js'
import { MatrixProgress } from '../plugins/teamharness/adapters/deepseek-harness/matrix-progress.js'

test('native maintenance uses the existing idle session and saves only native counts', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-context-'))
  const path = join(dir, 'usage')
  const agent = {session: {id: 'session-test'}, whenIdle: async () => {}}
  const services = {
    tokenMeter: {measure: session => ({totalTokens: 81, private: 'sensitive'})},
    llm: {resolveModelInfo: async () => ({context: {contextWindow: 1024}})},
    compaction: {compactNow: async current => {assert.equal(current, agent); return {summarySeq: 14}}},
  }
  const ctx = {get: name => services[name]}
  try {
    await compactContext(ctx, agent)
    await captureContext(ctx, agent, {}, path)
    assert.deepEqual(JSON.parse(readFileSync(path)), {session: 'session-test', used_tokens: 81, window_tokens: 1024, read_only: false})
    services.compaction.compactNow = async () => null
    await assert.rejects(compactContext(ctx, agent))
  } finally {rmSync(dir, {recursive:true, force:true})}
})

test('compaction events edit the same process card without source context', async () => {
  const progress = new MatrixProgress({token:'test'}, {}, 'run', false)
  const observed = []
  progress.send = async (block, previous) => {observed.push({block:{...block},previous}); return {event_id:'$first'}}
  await progress.publish({type:'compaction/start', data:{compactionId:'id'}})
  await progress.publish({type:'compaction/end', data:{compactionId:'id',error:'secret'}})
  assert.equal(observed[0].block.tool_name,'context_compaction')
  assert.equal(observed[0].block.status,'running')
  assert.equal(observed[1].block.status,'failed')
  assert.equal(observed[1].previous,'$first')
  assert(!JSON.stringify(observed).includes('secret'))
})

test('a pending thinking edit does not delay the tool card, results still edit it before closure', async () => {
  const session = {}, progress = new MatrixProgress({token:'test'}, session, 'run', false)
  const sent = []
  const slow = Promise.withResolvers()
  progress.send = async (block, previous) => {
    if (block.type === 'thinking') await slow.promise
    sent.push([block.status || block.type, previous])
    return {event_id:'$card'}
  }
  progress.observe(session,{type:'assistant/message',data:{message:{content:[{type:'reasoning',text:'summary'}]}}})
  progress.observe(session,{type:'tool/call',data:{callId:'1',name:'bash',arguments:'{}'}})
  progress.observe(session,{type:'tool/result',data:{message:{content:[{toolCallId:'1',type:'tool-result',content:[]}]}}})
  progress.observe(session,{type:'turn/end',data:{reason:{kind:'completed'}}})
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(sent,[['running',undefined],['succeeded','$card']])
  slow.resolve()
  await progress.queue
  assert.deepEqual(sent.slice(2).map(row => row[0]), ['thinking','error'])
})
