import { spawn } from 'node:child_process'
import { readFileSync, existsSync } from 'node:fs'
import { mkdir, writeFile, rename } from 'node:fs/promises'
import { createHash } from 'node:crypto'
import { join } from 'node:path'
import { isDeepStrictEqual } from 'node:util'
import { freezeMessage, MessageId, HarnessError } from '@deepseek-ai/dsh-llm'
import { matrixEventMessageId } from './message-id.js'
import { checkpointInput } from './session-receipt.js'
import { traceCarrier } from './native-trace.js'

const TASK = 'mcp__teamharness__task'
const FILESYNC = 'mcp__teamharness__filesync'
const NON_CANONICAL = new Set(['task', 'mcp__teamharness__taskflow', 'mcp__teamharness__projectflow'])

export function nativeCall(payload, signal) {
  return new Promise((resolve, reject) => {
    const env = { ...process.env }
    for (const name of ['traceparent', 'tracestate', 'baggage']) {
      const value = traceCarrier()[name]
      if (value) env['AT_OTEL_' + name.toUpperCase()] = value
    }
    const child = spawn(process.env.TEAMHARNESS_PYTHON || 'python3', [join(process.env.AGENTTEAMS_PLUGIN_DIR, 'mcp/common/task_native.py')],
      { signal, env, stdio: ['pipe', 'pipe', 'pipe'] })
    let output = '', error = ''
    child.stdout.on('data', chunk => { output += chunk })
    child.stderr.on('data', chunk => { error += chunk })
    child.on('error', reject)
    child.on('close', code => {
      try {
        const result = JSON.parse(output)
        if (code !== 0) {
          const failure = new Error(result.message || error || 'Native Task bridge failed')
          failure.effect = result.effect
          throw failure
        }
        resolve(result)
      } catch (failure) { reject(failure) }
    })
    child.stdin.on('error', reject)
    child.stdin.end(JSON.stringify(payload))
  })
}

export async function preparePublicTask(frame, call = nativeCall) {
  if (!frame) return undefined
  const event = frame.meta.teamharness_coordination
  const context = { role: frame.role, sourceEvent: frame.meta.event_id, sourceRoom: frame.meta.room_id,
    actor: frame.meta.agent_matrix_user_id || '',
    sources: !event && frame.meta.event_id?.startsWith('$')
      ? await call({ operation: 'sources', meta: frame.meta }) : [] }
  let phase
  if (event) {
    const current = { ...event }
    if (['handoff', 'task_submitted', 'main_task_ready'].includes(event.kind)) {
      phase = { eventId: event.id, nativeEventId: frame.meta.event_id }
      const admission = await call({ operation: 'admit_event', ...phase })
      if (admission.active !== true) return { context, phase, inactive: true }
      if (event.kind === 'handoff') current.pending_task_ids = admission.pending_task_ids
    }
    const prepared = await call({ operation: 'prepare_event', event: current })
    if (prepared.ok === false) {
      if (phase && prepared.retryable) await call({ operation: 'admit_event', ...phase, action: 'retry' })
      throw new Error('Public Task context is unavailable; no model turn was started')
    }
    Object.assign(context, prepared)
    if (event.kind === 'assistant_digest') return undefined
  }
  if (!event && process.env.AGENTTEAMS_CONTROLLER_URL) {
    Object.assign(context, await call({ operation: 'room_context', room: frame.meta.room_id }))
  }
  // Standalone Matrix requests publish shared files directly. Assigned
  // work must continue to publish through its validated Task receipt.
  const standaloneWorker = !event && ['worker', 'standalone'].includes(frame.role) && frame.meta.event_id?.startsWith('$')
  const state = { context, phase, pending: [], call, standaloneWorker }
  if (['manager', 'leader', 'team_leader'].includes(frame.role)) {
    context.roster = await call({ operation: 'roster', role: frame.role, ...(frame.role !== 'manager' ? { team: frame.team } : {}) })
  }
  if (frame.role === 'manager') {
    const key = createHash('sha256').update(frame.sessionId).digest('hex')
    state.deliveryPath = join(process.env.DSH_HOME || process.env.HOME, 'agentteams-context', key + '.json')
    state.middle = existsSync(state.deliveryPath) ? JSON.parse(readFileSync(state.deliveryPath, 'utf8')) : {}
    state.delivery = await call({ operation: 'delivery_context', room: frame.meta.room_id, middle: state.middle })
  }
  return state
}

export async function persistDeliveryContext(state, agent, sessions, persistence) {
  if (!state.delivery?.facts.length) return
  const id = MessageId(matrixEventMessageId('task-delivery:' + JSON.stringify(state.delivery.acknowledgements), 1))
  const message = freezeMessage({ id, role: 'user', source: { kind: 'plugin:agentteams.task-delivery' },
    content: [{ type: 'text', text: state.delivery.facts.join('\n\n') }] })
  const existing = agent.session.snapshotEvents().find(event => event.type === 'user/message' && event.data.id === id)
  if (existing && !isDeepStrictEqual(existing.data, message)) throw new Error('Native delivery context identity changed')
  if (!existing) agent.session.append([['user/message', message, { surfaceOp: 'append' }]])
  await sessions.flush(agent.session)
  const saved = await readStoredEvents(persistence, agent.session.id)
  if (!saved?.events.some(event => event.type === 'user/message' && isDeepStrictEqual(event.data, message))) {
    throw new Error('Native sent-delivery context is not durable')
  }
  const middle = await state.call({ operation: 'ack_delivery_context', middle: state.middle,
    acknowledgements: state.delivery.acknowledgements })
  await mkdir(join(state.deliveryPath, '..'), { recursive: true })
  await writeFile(state.deliveryPath + '.tmp', JSON.stringify(middle))
  await rename(state.deliveryPath + '.tmp', state.deliveryPath)
  state.delivery = undefined
}

export async function persistPhaseReceipt(state, agent, sessions, persistence) {
  if (!state.finalReceipt) return
  const id = MessageId(matrixEventMessageId('task-phase:' + state.phaseReceiptId, 1))
  const message = freezeMessage({ id, role: 'user', source: { kind: 'plugin:agentteams.task-phase' },
    content: [{ type: 'text', text: state.finalReceipt }] })
  const existing = agent.session.snapshotEvents().find(event => event.type === 'user/message' && event.data.id === id)
  if (existing && !isDeepStrictEqual(existing.data, message)) throw new Error('Native phase receipt changed')
  if (!existing) agent.session.append([['user/message', message, { surfaceOp: 'append' }]])
  await sessions.flush(agent.session)
  const stored = await readStoredEvents(persistence, agent.session.id)
  if (!stored?.events.some(event => event.type === 'user/message' && isDeepStrictEqual(event.data, message))) {
    throw new Error('Native completed Task receipt is not durable')
  }
}

export async function savePendingHandoffs(home, sessionId, cwd, phaseReceiptId, result, confirmed) {
  if (!result.assignments?.length && !result.notification?.eventId) return
  const sent = new Set(confirmed.map(({ receiptId }) => JSON.parse(receiptId))
    .filter(([type]) => type === 'dispatch').map(([, eventId]) => eventId))
  const outstanding = row => row?.status === 'queued' && /^[0-9a-f]{32}$/.test(row.eventId) && !sent.has(row.eventId)
  const assignments = (result.assignments || []).filter(outstanding)
    .map(({ eventId, taskId }) => ({ eventId, taskId, status: 'queued' }))
  const notice = outstanding(result.notification) ? { eventId: result.notification.eventId, status: 'queued' } : undefined
  if (!assignments.length && !notice) return
  if (!/^session-task-[0-9a-f]{32}$/.test(sessionId)) throw new Error('Unexpected submitting session')
  const { id, mainTaskId, submissionId } = result.task
  const record = { sessionId, cwd, phaseReceiptId,
    result: { task: { id, mainTaskId, submissionId }, assignments, notification: notice } }
  const directory = join(home, 'sessions', '.task-handoffs')
  const path = join(directory, sessionId + '.json')
  await mkdir(directory, { recursive: true })
  await writeFile(path + '.tmp', JSON.stringify(record))
  await rename(path + '.tmp', path)
}

export async function appendConfirmedHandoffs(sessions, sessionData, persistence, id, pending, confirmed) {
  const stored = await readStoredEvents(persistence, id)
  const phase = MessageId(matrixEventMessageId('task-phase:' + pending.phaseReceiptId, 1))
  if (pending.sessionId !== id || stored?.header.cwd !== pending.cwd ||
      !stored.events.some(row => row.type === 'user/message' && row.data.id === phase &&
        row.data.source?.kind === 'plugin:agentteams.task-phase')) throw new Error('Native submission does not match the queued handoff')
  const messages = confirmed.map(({ receiptId, fact }) => freezeMessage({
    id: MessageId(matrixEventMessageId('task-handoff:' + receiptId, 1)), role: 'user',
    source: { kind: 'plugin:agentteams.task-handoff' }, content: [{ type: 'text', text: fact }] }))
  if (messages.every(message => stored.events.some(row => row.type === 'user/message' &&
    isDeepStrictEqual(row.data, message)))) return
  const data = await sessionData.open(id, { mode: 'write' })
  let leave
  try {
    const session = sessions.prepare(data, { mode: 'restore' })
    await data.flush()
    leave = sessions.enter(session)
    sessions.announce(session)
    for (const message of messages) {
      const existing = session.snapshotEvents().find(row => row.type === 'user/message' && row.data.id === message.id)
      if (existing && !isDeepStrictEqual(existing.data, message)) throw new Error('Confirmed handoff changed')
      if (!existing) session.append([['user/message', message, { surfaceOp: 'append' }]])
    }
    await sessions.flush(session)
    const saved = await readStoredEvents(persistence, id)
    if (!messages.every(message => saved.events.some(row => row.type === 'user/message' &&
        isDeepStrictEqual(row.data, message)))) throw new Error('Confirmed handoff is not durable')
  } finally {
    try { leave?.() } finally { await data.close() }
  }
}

export async function persistRefreshedInputs(state, agent, sessions, persistence) {
  if (!state.pending.length) return
  for (const source of state.pending) {
    const id = MessageId(matrixEventMessageId('task-refreshed-input:' + source.eventId, 1))
    const message = freezeMessage({ id, role: 'user', source: { kind: 'user' },
      content: [{ type: 'text', text: `[Message ${source.eventId}]\n${source.body}` }] })
    let row = agent.session.snapshotEvents().find(event => event.type === 'user/message' && event.data.id === id)
    if (row && !isDeepStrictEqual(row.data, message)) throw new Error('Native refreshed input identity changed')
    if (!row) row = agent.session.append('user/message', message, { surfaceOp: 'append' })
    await checkpointInput(agent.session, row, { id, eventId: source.eventId, roomId: source.roomId,
      workspace: process.env.HOME, flush: async session => {
        await sessions.flush(session)
        const stored = await readStoredEvents(persistence, session.id)
        const saved = stored?.events.find(event => event.type === 'user/message' && event.data.id === id)
        if (!saved || !isDeepStrictEqual(saved.data, message)) throw new Error('Native refreshed Human input is not durable')
      } })
  }
  state.pending = []
  delete state.context.inputRefreshPending
}

export function bindNativeTaskHistory(state, session) {
  if (!state) return
  const derive = session.deriveMessages.bind(session)
  session.deriveMessages = () => {
    const evidence = new Set([state.context.sourceEvent, ...(state.context.sources || []).map(source => source.eventId)]
      .filter(Boolean).map(event => matrixEventMessageId('agentteams-source-v1:' + event, 1)))
    return derive().filter(message => message.source?.kind !== 'plugin:agentteams.matrix-source' && message.source?.plugin !== 'agentteams.matrix-source' && !evidence.has(message.id))
  }
}

export async function installPublicTask(agentCtx, state) {
  if (!state || state.inactive) return
  const tools = agentCtx.get('tools')
  const schema = await state.call({ operation: 'schema', role: state.context.role, includeInstructions: true })
  const restrict = Boolean(state.context.planning || state.context.review || state.context.completion)
  const denied = tools.getAll().map(tool => tool.name).filter(name =>
    name !== TASK && (restrict || NON_CANONICAL.has(name) || (name === FILESYNC && !state.standaloneWorker)))
  if (denied.length) tools.restrict({ deny: denied })
  const skill = schema.roleInstructions || schema.workerInstructions || readFileSync(join(process.env.AGENTTEAMS_PLUGIN_DIR, 'skills/team/task-management/SKILL.md'), 'utf8')
  const receipts = new Map()
  const modelContext = state.context.context
    ? await state.call({ operation: 'model_context', context: state.context.context }) : undefined
  agentCtx.get('systemPrompt').section({ name: 'teamharness:public-task', order: 21,
    text: () => [`Use ${TASK} for the common Task operations described below.`, skill, state.context.fact,
      state.context.planning ? '先规划节点。调用 plan 时用中文填写 overview，向任务房间说明任务目标、验收标准、节点分工及交付物。' : '',
      modelContext ? JSON.stringify(modelContext) : '',
      state.context.roster ? '[Registered public team identities]\n' + JSON.stringify(state.context.roster) : '',
      ...receipts.values()].filter(Boolean).join('\n\n') })
  const definition = { name: TASK, description: schema.description, parameters: schema.inputSchema,
    output: { schema: { type: 'object' }, render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }] },
    async execute(arguments_, execution) {
      if (arguments_.action === 'plan' && state.context.planning &&
          !(typeof arguments_.overview === 'string' && arguments_.overview.trim())) {
        throw new HarnessError('请填写规划 overview，说明目标、验收标准、分工及交付物。', 'TASK_NO_EFFECT')
      }
      let response
      try {
        response = await state.call({ operation: 'task', arguments: arguments_, context: state.context }, execution.signal)
      } catch (error) {
        if (error.effect === 'none') throw new HarnessError(error.message, 'TASK_NO_EFFECT')
        throw error
      }
      Object.assign(state.context, response.contextUpdate || {})
      state.pending.push(...(response.refreshedInputs || []))
      if (response.result.ok === false) throw new HarnessError(JSON.stringify(response.result),
        response.result.effect === 'none' ? 'TASK_NO_EFFECT' : 'TASK_UNKNOWN_EFFECT')
      if (response.fact) {
        receipts.set(response.receiptId || JSON.stringify(response.refreshedInputs.map(input => input.eventId)), response.fact)
      }
      for (const receipt of response.extraReceipts || []) receipts.set(receipt.receiptId, receipt.fact)
      if (response.phaseComplete === true) {
        state.finalReceipt = [...receipts.values()].join('\n\n')
        state.phaseReceiptId = response.receiptId
        if (arguments_.action === 'submit' && state.context.execution) {
          state.outgoing = { result: response.result, sent: response.extraReceipts || [] }
        }
        state.displayText = response.displayText ?? 'NO_REPLY'
        execution.concludeTurn()
      }
      if (response.refreshedInputs?.length) return { ok: true, outcome: 'input_changed', noTaskRegistered: true, taskSystemContext: response.fact }
      return state.call({ operation: 'model_result', outcome: response }, execution.signal)
    },
  }
  state.nativeExecute = definition.execute
  tools.register(definition)
  agentCtx.on('agent/turn-stopping', async ({ agent }) => {
    await persistPhaseReceipt(state, agent, agentCtx.get('sessions'), agentCtx.get('sessionPersistence'))
    if (state.outgoing) await savePendingHandoffs(process.env.DSH_HOME, agent.session.id, state.context.context.outputDirectory,
      state.phaseReceiptId, state.outgoing.result, state.outgoing.sent)
  })
  agentCtx.on('agent/pre-step', async (request, next) => {
    const agent = request.agent || agentCtx.agent
    await persistRefreshedInputs(state, agent, agentCtx.get('sessions'), agentCtx.get('sessionPersistence'))
    await persistDeliveryContext(state, agent, agentCtx.get('sessions'), agentCtx.get('sessionPersistence'))
    return next()
  })
}

/** Read a stored session's events through the DSH 0.3.0 persistence handles. */
async function readStoredEvents(persistence, id) {
  let handle
  try {
    handle = await persistence.open(id, 'read')
    return { header: handle.header, events: (await handle.read()).events }
  } catch (error) {
    if (error && (error.name === 'SessionPersistenceNotFoundError' || error.code === 'SESSION_PERSISTENCE_NOT_FOUND')) return undefined
    throw error
  } finally {
    if (handle) await handle.close()
  }
}
