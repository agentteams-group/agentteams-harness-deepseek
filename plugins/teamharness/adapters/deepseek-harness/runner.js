import { isManagedMcpTool } from './mcp-policy.js'
import { installConfiguredMcp } from './configured-mcp.js'
import { randomUUID } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { isDeepStrictEqual } from 'node:util'
import { parse } from 'yaml'
import z from '@deepseek-ai/schemastery'
import { installModelSelection } from '@deepseek-ai/dsh-agent'
import { freezeMessage, MessageId } from '@deepseek-ai/dsh-llm'
import { SessionId } from '@deepseek-ai/dsh-session'
import { setApprovalPolicy } from '@deepseek-ai/dsh-user-approval'
import { validateJsonSchemaValue } from '@deepseek-ai/dsh-tools'
import { creationHint, matrixEventMessageId } from './message-id.js'
import { executeTaskAttempt } from './turn.js'
import { openSteering } from './steering.js'
import { checkpointInput } from './session-receipt.js'
import { installMatrixInteractions } from './matrix-interactions.js'
import { runtimeRecord } from './runtime-logging.js'
import { checkExecution, commitMatrixSource, installExecutionGuard, recoveryCall } from './managed-native.js'
import { appendConfirmedHandoffs, bindNativeTaskHistory, installPublicTask, nativeCall, preparePublicTask } from './public-task.js'
import { TurnBridge } from './turn-bridge.js'
import { NativeTrace, traceCarrier } from './native-trace.js'
import { captureContext, compactContext } from './context-usage.js'
import { progressRunId } from './matrix-progress.js'


export const name = 'agentteams-headless-runner'
export const inject = ['agentDefaultModel', 'agents', 'sessions', 'sessionPersistence']

export const Config = z.object({
  task: z.string().required(),
  sessionId: z.string().default(''),
  resume: z.boolean().default(false),
  eventId: z.string().default(''),
  attempt: z.number().step(1).min(1).default(1),
})

function messageId(eventId, attempt) {
  if (!eventId) return MessageId(randomUUID())
  return MessageId(matrixEventMessageId(eventId, attempt))
}
function userMessage(task, id, source = { kind: 'user' }) {
  return freezeMessage({
    id,
    role: 'user',
    content: [{ type: 'text', text: task }],
    source,
  })
}

async function openAgent(ctx, sessionId, resume, selection, publicTask) {
  const options = {
    agentOptions: { provider: selection.provider, model: selection.model },
    setup: async (agentCtx) => {
      installModelSelection(agentCtx, { current: selection, assembled: undefined })
      await installPublicTask(agentCtx, publicTask)
    },
  }
  const agents = ctx.get('agents')
  const persistence = ctx.get('sessionPersistence')
  if (persistence === undefined) {
    throw new Error('agentteams-headless-runner: sessionPersistence is required')
  }
  // DSH 0.3.0 lists SessionPersistenceSnapshot values; older releases listed
  // the bare headers. Accept both so an existing session is actually resumed.
  const listed = (await persistence.list()).find(snapshot => (snapshot.header ?? snapshot).id === sessionId)
  const header = listed?.header ?? listed
  const cwd = publicTask?.context.execution ? publicTask.context.context.outputDirectory : process.cwd()
  const persisted = Boolean(header)
  if (persisted && header.cwd !== cwd) {
    const error = new Error('Native Task session has a different authoritative output directory')
    error.code = 'AGENTTEAMS_SESSION_MISSING'
    throw error
  }
  if (persisted) {
    return agents.resume({ ...options, resumeSessionId: sessionId })
  }
  if (resume) {
    const error = new Error(`requested resume for missing DSH session ${sessionId}`)
    error.code = 'AGENTTEAMS_SESSION_MISSING'
    throw error
  }
  return agents.create({ ...options, sessionId, meta: { cwd } })
}

async function run(ctx, config, io, bridge) {
  await ctx.get('loader')?.await()
  const runtimePath = process.env.TEAMHARNESS_RUNTIME_CONFIG
  const rpc = bridge ? bridge.rpc.bind(bridge) : recoveryCall
  const approvalMode = await rpc('approval_mode', {})
  if (runtimePath) await installConfiguredMcp(ctx, parse(readFileSync(runtimePath, 'utf8')))
  const defaultModel = ctx.get('agentDefaultModel')
  const sessions = ctx.get('sessions')
  const agents = ctx.get('agents')
  if (defaultModel === undefined || sessions === undefined || agents === undefined) return

  const lateHandoff = process.env.TEAMHARNESS_DSH_CONFIRMED_HANDOFF
  if (lateHandoff) {
    const { pending, confirmed } = JSON.parse(lateHandoff)
    await appendConfirmedHandoffs(sessions, ctx.get('sessionData'), ctx.get('sessionPersistence'), config.sessionId, pending, confirmed)
    io.exit(0)
    return
  }

  let interactions
  if (process.env.TEAMHARNESS_MATRIX_ROOM_ID && process.env.TEAMHARNESS_MATRIX_SENDER) {
    interactions = installMatrixInteractions(ctx, {
      approvalMode,
      url: process.env.AGENTTEAMS_MATRIX_URL,
      token: process.env.AGENTTEAMS_WORKER_MATRIX_TOKEN,
      room: process.env.TEAMHARNESS_MATRIX_ROOM_ID,
      sender: process.env.TEAMHARNESS_MATRIX_SENDER,
      admin: process.env.AGENTTEAMS_ADMIN_USER?.startsWith('@')
        ? process.env.AGENTTEAMS_ADMIN_USER
        : process.env.AGENTTEAMS_ADMIN_USER && process.env.AGENTTEAMS_MATRIX_DOMAIN
          ? `@${process.env.AGENTTEAMS_ADMIN_USER}:${process.env.AGENTTEAMS_MATRIX_DOMAIN}` : undefined,
    })
  }

  const selection = defaultModel.currentSelection()
  const sessionId = SessionId(config.sessionId || `session-${randomUUID()}`)
  if (process.env.TEAMHARNESS_DSH_COMPACT === 'true') {
    if (!config.resume || !config.sessionId) throw new Error('DSH requires a bound session')
    const { agent } = await openAgent(ctx, sessionId, true, selection)
    await compactContext(ctx, agent)
    await captureContext(ctx, agent, selection)
    io.stdout.write('COMPACTED\n')
    io.exit(0)
    return
  }
  const identity = JSON.parse(process.env.TEAMHARNESS_EXECUTION_IDENTITY || 'null')
  const frame = JSON.parse(process.env.TEAMHARNESS_NATIVE_TASK_CONTEXT || 'null')
  if (frame) {
    frame.sessionId = sessionId
    frame.team = parse(readFileSync(process.env.TEAMHARNESS_RUNTIME_CONFIG, 'utf8')).team?.name
  }
  if (frame && !frame.meta.teamharness_coordination && identity?.task_id && process.env.TEAMHARNESS_DSH_ATTACH_ONLY !== 'true') {
    // The assignment may be visible to recovery before its Matrix notification.
    // The canonical begin below must precede admission to inference or tools.
    const current = recoveryCall('current', { identity }).task
    if (!['assigned', 'in_progress'].includes(current.status) || current.execution.state !== 'active' ||
        current.execution.runtime !== 'deepseek-harness') throw new Error('Task assignment is no longer active')
    if (current.task_plan_id) frame.meta.teamharness_coordination = { kind: 'task_assigned', task_id: current.task_id,
      main_task_id: current.main_task_id, project_id: current.project_id || '', delivery_id: current.notifyTxn }
  }
  const trace = new NativeTrace({ sessionId, metadata: { room_id: frame?.meta.room_id || process.env.TEAMHARNESS_MATRIX_ROOM_ID,
    event_id: frame?.meta.event_id || config.eventId, task_id: identity?.task_id || frame?.meta.teamharness_coordination?.task_id,
    main_task_id: frame?.meta.teamharness_coordination?.main_task_id, team_id: identity?.team_id || process.env.AGENTTEAMS_TEAM_NAME,
    execution_generation: identity?.generation }, carrier: frame?.meta.otel_carrier || {},
    fields: { ...(frame?.meta.teamharness_coordination ? {
      'agentteams.coordination.id': frame.meta.teamharness_coordination.id,
      'agentteams.coordination.kind': frame.meta.teamharness_coordination.kind,
    } : {}) } })
  await trace.start()
  try {
    const contextCall = (payload, signal) =>
      bridge && !signal && ['sources', 'room_context', 'schema'].includes(payload.operation)
        ? bridge.context(payload, traceCarrier()) : nativeCall(payload, signal)
    const publicTask = process.env.TEAMHARNESS_DSH_ATTACH_ONLY === 'true' ? undefined : await trace.run(() => preparePublicTask(frame, contextCall))
    if (publicTask?.context.execution) {
      process.env.AGENTTEAMS_MCP_SCRATCH_DIRECTORY = publicTask.context.context.scratchDirectory
    } else {
      delete process.env.AGENTTEAMS_MCP_SCRATCH_DIRECTORY
    }
    const prepared = publicTask?.context || {}
    const snapshot = prepared.context?.task || {}
    const planning = prepared.planning || []
    const main = prepared.completion || (planning.length === 1 ? planning[0] : undefined)
    const taskId = prepared.execution || prepared.review?.[0] || main || snapshot.id
    const mainId = snapshot.mainTaskId || (snapshot.kind === 'main' ? snapshot.id : main)
    const fields = {}
    if (taskId) fields['agentteams.task.id'] = taskId
    if (mainId) fields['agentteams.main_task.id'] = mainId
    if (Object.keys(fields).length) await trace.request({ operation: 'enrich', id: trace.root, fields })
    const generation = prepared.context?.generation
    if (Number.isInteger(generation) && generation > 0 && !identity) {
      await trace.request({ operation: 'enrich', id: trace.root, fields: { 'agentteams.execution.generation': generation } })
    }
    trace.install(ctx, publicTask)
    if (publicTask?.inactive) {
      await trace.close()
      io.stdout.write('NO_REPLY\n')
      io.exit(0)
      return
    }
    const { agent } = await trace.run(() => openAgent(ctx, sessionId, config.resume, selection, publicTask))
    bindNativeTaskHistory(publicTask, agent.session)
    if (!process.env.TEAMHARNESS_LEADER_REPLY && !['assistant_digest', 'task_persist'].includes(frame?.meta.teamharness_coordination?.kind)) {
      interactions?.bindProgress(agent.session, progressRunId(identity, process.env.TEAMHARNESS_MATRIX_ROOM_ID, config.eventId),
        Boolean(identity?.task_id || frame?.meta.teamharness_coordination),
        publicTask?.context.execution ? publicTask.context.context.outputDirectory : undefined)
    }
    await agent.whenIdle()
    // Reconcile explicitly selected platform permissions on resumed sessions too.
    if (process.env.DSH_PERMISSION_MODE) {
      ctx.get('permissionPresets').set(agent.session, process.env.DSH_PERMISSION_MODE)
    }
    // Native "never" rejects requests; automatic mode grants through the
    // native answerer while retaining the existing sandbox configuration.
    if (approvalMode) setApprovalPolicy(agent.session, 'ask')

    let sourceCommit = Promise.resolve()
    const sourceKey = process.env.TEAMHARNESS_MATRIX_SOURCE_KEY
    if (identity && sourceKey) {
      const source = (await rpc('matrix.native.get', { event_key: sourceKey })).input
      const current = await checkExecution(identity, rpc)
      if (identity.event_key ? identity.event_key !== sourceKey :
          source.work?.task_id !== identity.task_id || source.work?.team_id !== identity.team_id ||
          source.room_id !== current.task.room_id) throw new Error('Matrix source belongs to a different execution')
      const body = source.input
      if (source.room_id !== process.env.TEAMHARNESS_MATRIX_ROOM_ID || source.event_id !== process.env.TEAMHARNESS_SOURCE_EVENT_ID ||
          body.sender !== process.env.TEAMHARNESS_MATRIX_SENDER) throw new Error('Unmatched Matrix source')
      const native = userMessage(JSON.stringify({ room_id: source.room_id, event_id: source.event_id, ...body }), messageId('agentteams-source-v1:' + source.event_id, 1),
        { kind: 'plugin:agentteams.matrix-source' })
      const events = agent.session.snapshotEvents()
      const existing = events.find(event => event.type === 'user/message' && event.data.id === native.id)
      if (existing && JSON.stringify(existing.data.content) !== JSON.stringify(native.content)) throw new Error('Different native Matrix source')
      const pending = [...agent.inbox.nextStep, ...agent.inbox.nextTurn]
        .find(message => message.id === native.id)
      if (pending && !isDeepStrictEqual(pending, native)) throw new Error('Different native Matrix source')
      const head = events.find(event => event.surfaceOp !== undefined)
      const deferred = !existing && (pending !== undefined || head?.type !== 'system/message')
      let row
      if (existing) row = existing
      else if (pending) {
        row = events.findLast(event => event.type === 'agent/inbox/spliced' &&
          event.data.inserted.some(message => message.id === native.id))
        if (!row) throw new Error('Native Matrix source is not durably queued')
      } else if (head?.type === 'system/message') {
        row = agent.session.append('user/message', native, { surfaceOp: 'append' })
      } else {
        // DSH writes the protected system head at the first step. A surface
        // node appended before it makes the stored v4 log unreadable on the
        // next message, so keep the source in the inbox until that head exists.
        agent.inject(native)
        row = agent.session.snapshotEvents().at(-1)
        if (row?.type !== 'agent/inbox/spliced' || row.data.target !== 'next-step' ||
            !row.data.inserted.some(message => message.id === native.id)) {
          throw new Error('Native Matrix source was not queued after the protected head')
        }
      }
      if (deferred) {
        await checkpointInput(agent.session, row, {
          id: native.id, eventId: source.event_id, roomId: source.room_id, workspace: process.env.HOME,
          flush: async session => { await sessions.flush(session) },
        })
        ctx.on('session/event', (session, event) => {
          if (session !== agent.session || event.type !== 'user/message' || event.data.id !== native.id) return
          sourceCommit = isDeepStrictEqual(event.data, native)
            ? Promise.resolve().then(async () => {
              await sessions.flush(agent.session)
              await commitMatrixSource(agent.session, event, ctx.get('sessionPersistence'), sourceKey, source, rpc)
            })
            : Promise.reject(new Error('Different native Matrix source'))
          sourceCommit.catch(() => {})
          return sourceCommit
        })
      } else {
        await checkpointInput(agent.session, row, {
          id: native.id, eventId: source.event_id, roomId: source.room_id, workspace: process.env.HOME,
          flush: async session => {
            await sessions.flush(session)
            await commitMatrixSource(session, row, ctx.get('sessionPersistence'), sourceKey, source, rpc)
          },
        })
      }
      if (process.env.TEAMHARNESS_DSH_ATTACH_ONLY === 'true') {
        await trace.close()
        io.stdout.write('attached\n')
        io.exit(0)
        return
      }
    }
    const id = messageId(config.eventId, config.attempt)
    const flushInput = async (session, inputId, steering = false) => {
      await sessions.flush(session)
      const saved = await readStoredEvents(ctx.get('sessionPersistence'), session.id)
      const hasInput = event => (event.type === 'user/message' && event.data.id === inputId) ||
        (steering && event.type === 'agent/inbox/spliced' && event.data.target === 'next-step' &&
          event.data.inserted.some(message => message.id === inputId))
      const expected = session.snapshotEvents().find(hasInput)
      const physical = saved?.events.find(hasInput)
      if (!physical || !isDeepStrictEqual(physical.data, expected?.data)) throw new Error('Native Matrix input is not durable')
      return physical
    }
    const receipt = {
      id, eventId: config.eventId, roomId: process.env.TEAMHARNESS_MATRIX_ROOM_ID,
      workspace: process.env.HOME, flush: session => flushInput(session, id),
      sourceEventIds: JSON.parse(process.env.TEAMHARNESS_SESSION_SOURCE_EVENT_IDS || '[]'),
    }
    let receiptCheckpoint = Promise.resolve()
    if (identity) installExecutionGuard(ctx, agent, identity, () => Promise.all([receiptCheckpoint, sourceCommit]), rpc,
      execution => Boolean(publicTask?.nativeExecute) && ctx.get('tools').get(execution.name, agent)?.execute === publicTask.nativeExecute,
      execution => isManagedMcpTool(ctx.get('tools').get(execution.name, agent)),
      validateJsonSchemaValue)
    else ctx.on('agent/request', async (_request, next) => { await Promise.all([receiptCheckpoint, sourceCommit]); return next() })
    ctx.on('session/event', (session, event) => {
      if (session === agent.session && process.env.AGENTTEAMS_LOG_CAPTURED === '1') {
        const record = runtimeRecord(event)
        if (record) io.stderr.write('[agentteams-native-event] ' + JSON.stringify(record) + '\n')
      }
      if (identity || session !== agent.session || event.type !== 'user/message' || event.data.id !== id) return
      receiptCheckpoint = Promise.resolve().then(() => checkpointInput(session, event, receipt))
      return receiptCheckpoint
    })
    const existingInput = agent.session.snapshotEvents().find(event => event.type === 'user/message' && event.data.id === id)
    if (existingInput && !identity) await checkpointInput(agent.session, existingInput, receipt)
    const steering = await openSteering(process.env.TEAMHARNESS_DSH_CONTROL_SOCKET, agent, {
      message: request => userMessage(
        `[Matrix ${request.event_id}]\nThis is a supplement to the current request. ` +
        'Keep earlier requirements unless the user explicitly changes them and preserve completed work. ' +
        `Address the original request and all applicable supplements in one final response.\n\n${request.body}`,
        messageId(request.event_id, 1)),
      flush: async (request, prepared) => {
        const inputId = messageId(request.event_id, 1)
        const physical = await flushInput(agent.session, inputId, true)
        if (prepared) {
          await commitMatrixSource(agent.session, prepared.row, ctx.get('sessionPersistence'), request.source_key, prepared.source, rpc)
        }
        if (request.execution_control?.action === 'steer') {
          await checkpointInput(agent.session, physical, {
            ...receipt, id: inputId, eventId: request.event_id, sourceEventIds: [request.event_id], flush: async () => {},
          })
        }
        interactions?.progress?.continueAfter(request.event_id, config.task, request.body)
      },
      beforeSteer: async request => {
        if (!request.source_key) return
        const source = (await rpc('matrix.native.get', { event_key: request.source_key })).input
        const groupControl = source.intent === 'control' && source.input.type === 'com.agentteams.group_control'
        if (source.room_id !== process.env.TEAMHARNESS_MATRIX_ROOM_ID ||
            // Task supplements arrive through the private bridge socket after
            // Core authorizes their sender; direct controls retain the DM owner.
            (!groupControl && (!identity || identity.event_key) && source.input.sender !== process.env.TEAMHARNESS_MATRIX_SENDER) ||
            source.event_id !== request.event_id) throw new Error('Steering source changed')
        const native = userMessage(JSON.stringify(source), messageId('agentteams-source-v1:' + request.event_id, 1),
          { kind: 'plugin:agentteams.matrix-source' })
        if (!agent.session.snapshotEvents().some(event => event.type === 'user/message' && event.data.id === native.id)) {
          agent.session.append([['user/message', native, { surfaceOp: 'append' }]])
        }
        const row = agent.session.snapshotEvents().find(event => event.type === 'user/message' && event.data.id === native.id)
        await sessions.flush(agent.session)
        if (groupControl) return { row, source }
        await commitMatrixSource(agent.session, row, ctx.get('sessionPersistence'), request.source_key, source, rpc)
      },
    })
    let outcome
    try {
      const segment = (input, inputId, source) => ({
        getEvents: () => agent.session.snapshotEvents(),
        id: inputId,
        firstSeq: agent.session.seq,
        eventId: config.eventId,
        followup: () => agent.followup(userMessage(input, inputId, source)),
        whenIdle: () => agent.whenIdle(),
        flush: () => sessions.flush(agent.session),
      })
      const input = creationHint(publicTask?.context) + (frame?.meta.event_id?.startsWith('$') ? `[Message ${frame.meta.event_id}]\n` : '') + config.task
      const resumeOutputLimit = identity?.task_id && publicTask?.context.execution ? async () => {
        // Checks the same task/owner and rejects any unverified tool effect.
        await checkExecution(identity, rpc)
        return segment(
          'The preceding segment reached the model output limit. Continue from the verified tool results and files you already saved. Do only the next unfinished step, using short tool calls. Write the remaining work into task files and submit a concise handoff through the Task tool when complete.',
          messageId('task-output-continuation:' + id, 1),
          { kind: 'plugin:agentteams.task-output-continuation' },
        )
      } : undefined
      outcome = await trace.run(() => executeTaskAttempt(segment(input, id), resumeOutputLimit))
    } finally {
      await steering.close()
    }

    await receiptCheckpoint.catch(() => {})
    await interactions?.flush()
    // Metering is local and must never make a completed operation retry.
    await captureContext(ctx, agent, selection).catch(() => io.stderr.write('DSH context measurement unavailable\n'))
    io.stdout.write((publicTask?.displayText ?? outcome?.text ?? '') + '\n')
    if (outcome?.reason?.kind === 'error') {
      io.stderr.write(`dsh: ${outcome.reason.error.code}: ${outcome.reason.error.message}\n`)
    } else if (outcome?.reason?.kind !== 'completed') {
      io.stderr.write(`dsh: native turn ended: ${outcome?.reason?.kind ?? 'missing completion'}\n`)
    }
    await trace.close(outcome?.reason?.kind === 'completed' ? undefined : {
      code: outcome?.reason?.error?.code ?? outcome?.reason?.kind ?? 'missing_completion',
    })
    io.exit(outcome?.reason?.kind === 'completed' ? 0 : outcome?.reason?.kind === 'max-tokens' ? 76 : 1)
  } catch (error) {
    await interactions?.flush()
    await interactions?.progress?.finish('failed')
    await trace.close(error)
    throw error
  }
}

export function apply(ctx, config) {
  const exit = ctx.get('appExit')
  if (exit === undefined) {
    throw new Error('agentteams-headless-runner: ctx.appExit is required')
  }
  const io = { stdout: process.stdout, stderr: process.stderr, exit }
  const bridge = JSON.parse(process.env.TEAMHARNESS_EXECUTION_IDENTITY || 'null')?.event_key
    ? new TurnBridge() : undefined
  void run(ctx, config, io, bridge).finally(() => bridge?.close()).catch((error) => {
    io.stderr.write(`dsh: ${error instanceof Error ? error.message : String(error)}\n`)
    io.exit(error?.code === 'AGENTTEAMS_SESSION_MISSING' ? 75 : 1)
  })
}

/** Read a stored session's events through the DSH 0.3.0 persistence handles. */
async function readStoredEvents(persistence, id) {
  let handle
  try {
    handle = await persistence.open(id, 'read')
    return { events: (await handle.read()).events }
  } catch (error) {
    if (error && (error.name === 'SessionPersistenceNotFoundError' || error.code === 'SESSION_PERSISTENCE_NOT_FOUND')) return undefined
    throw error
  } finally {
    if (handle) await handle.close()
  }
}
