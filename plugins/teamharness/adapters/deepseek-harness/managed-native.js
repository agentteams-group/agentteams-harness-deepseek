import { createHash } from 'node:crypto'
import { spawnSync } from 'node:child_process'
import { isDeepStrictEqual } from 'node:util'

export function recoveryCall(action, fields) {
  const child = spawnSync('python3', ['-m', 'task_recovery_rpc'], {
    input: JSON.stringify({ ...fields, action, runtime: 'deepseek-harness', device_delivery: true }),
    encoding: 'utf8', maxBuffer: 16 * 1024 * 1024,
  })
  if (child.error) throw child.error
  const response = JSON.parse(child.stdout)
  if (child.status !== 0) throw new Error(response.message || response.error || 'Worker recovery call failed')
  return response.value
}

export async function commitMatrixSource(session, event, persistence, eventKey, expected, rpc = recoveryCall) {
  // readStoredEvents() opens the stored session read-only and returns its events;
  // the handle is closed again before the comparison below.
  const physical = await readStoredEvents(persistence, session.id)
  const row = physical?.events.find(record => record.seq === event.seq)
  if (!physical || row?.type !== 'user/message' || !isDeepStrictEqual(row.data, event.data)) {
    throw new Error('Missing matching physical DSH user message')
  }
  await rpc('matrix.native.ensure', {
    event_key: eventKey, expected: {room_id: expected.room_id, event_id: expected.event_id, input: expected.input},
    native_ref: session.id + '/' + row.data.id,
    native_digest: createHash('sha256').update(JSON.stringify(row.data)).digest('hex'),
  })
}

export async function checkExecution(identity, rpc = recoveryCall) {
  const message = Boolean(identity.event_key)
  const result = await rpc(message ? 'matrix.message.current' : 'admit_tools', { identity })
  if (!message && (result.task.execution.state !== 'active' || result.task.execution.runtime !== 'deepseek-harness')) {
    throw new Error('Task execution lost ownership')
  }
  return result
}

export function installExecutionGuard(ctx, agent, identity, beforeRequest, rpc = recoveryCall, isCanonicalTask = () => false, isManagedMcp = () => false, validateArguments) {
  const message = Boolean(identity.event_key)
  const tools = ctx.get?.('tools')
  const fileWrite = tools?.get('write', agent)
  const nativeReadTools = new Map(['read', 'read_image'].map(name => [name, tools?.get(name, agent)]))
  const nativeSandboxTools = new Map(['bash', 'write', 'edit'].map(name => [name, tools?.get(name, agent)]))
  const nativeSubagentTools = new Map(['send_message'].map(name => [name, tools?.get(name, agent)]))
  const sandboxPolicy = ctx.get?.('sandboxPolicy')
  const terminalMcpFailure = (execution, result) => result?.isError === true
    && ['MCP_TOOL_ERROR', 'MCP_TOOL_RESULT_ERROR', 'MCP_SESSION_EXPIRED', 'MCP_HTTP_ERROR'].includes(result.error?.info?.code) && isManagedMcp(execution)
  // A completed local reader can report validation/capability failures as a
  // plain Error. Bind to its native definition rather than parsing the text.
  const terminalReadFailure = (execution, result) => result?.isError === true
    && nativeReadTools.get(execution.name)
    && tools.get(execution.name, agent) === nativeReadTools.get(execution.name)
  // The native filesystem provider's typed failure is a completed local
  // operation. It may have partial effects; do not infer effect=none from it.
  const terminalFileFailure = (execution, result) => result?.isError === true
    && ['write', 'edit'].includes(execution.name) && nativeSandboxTools.get(execution.name)
    && tools.get(execution.name, agent) === nativeSandboxTools.get(execution.name)
    && result.error?.info?.name === 'FsError'
  // DSH's native subagent-tree messenger reports an unusable target as a typed
  // SubagentError. That call is a completed local operation: settle it so the
  // turn can continue instead of fencing every later inference. Other subagent
  // failures (for example a draining tree) still fence.
  const terminalSubagentFailure = (execution, result) => result?.isError === true
    && nativeSubagentTools.get(execution.name)
    && tools.get(execution.name, agent) === nativeSubagentTools.get(execution.name)
    && result.error?.info?.name === 'SubagentError'
    && result.error?.info?.code === 'NOT_RESUMABLE'
  // The SDK schema is part of the installed tool definition. A rejected
  // argument never reaches the tool body or opens an operation to reconcile.
  const rejectedArguments = execution => {
    // Resolve in the caller's scope before reserving a durable operation.
    // Never dispatch a guessed alias or infer non-execution from error text.
    if (tools?.getAll && !execution.signal?.aborted && !execution.parent &&
        !tools.get(execution.name, agent)) {
      const matches = tools.getAll(agent).map(tool => tool.name)
        .filter(name => name.endsWith('__' + execution.name))
      const hint = matches.length === 1 ? ' Check the registered name ' + matches[0] + '.' : ' Check the available tool names.'
      const message = 'Unknown tool ' + execution.name + '. Nothing executed.' + hint
      return { isError: true, error: { message }, content: [{ type: 'text', text: message }] }
    }
    const definition = tools?.get(execution.name, agent)
    let schema = definition?.parameters
    if (!validateArguments || !schema || execution.signal?.aborted) return
    // rc.4 advertises description to the model but permits its omission at
    // execution and replay. Keep command and every other constraint intact.
    if (execution.name === 'bash' && definition === nativeSandboxTools.get('bash') &&
        Array.isArray(schema.required) && execution.arguments?.description === undefined) {
      schema = { ...schema, required: schema.required.filter(key => key !== 'description') }
    }
    let violations
    try {
      violations = validateArguments(schema, execution.arguments, '')
    } catch {
      // Leave validation of SDK-unsupported schemas to the registered tool.
      return
    }
    if (!violations.length) return
    const message = 'invalid arguments: ' + violations.join('; ')
    return { isError: true, error: { message }, content: [{ type: 'text', text: 'Error: ' + message }] }
  }
  let receiptFailure
  let delegation
  ctx.on('agent/request', async (request, next) => {
    if (receiptFailure) throw receiptFailure
    await beforeRequest()
    const header = request.agent?.session?.header
    // A synchronous child infers inside the parent's still-open tool call.
    // Revalidate the same operation on each request. Nested tools stay fenced.
    if (delegation && header?.origin === 'subagent' && header.parentSession &&
        header.parentSession === agent.session.header.id && request.agent !== agent) {
      const id = delegation
      const current = await rpc(message ? 'matrix.message.owned' : 'current', { identity })
      const execution = (message ? current : current.task)?.execution
      const operation = execution?.checkpoint?.operation
      if (delegation !== id || operation?.id !== id || operation.state !== 'started' ||
          (message ? current.recovery !== 'verify' : execution.runtime !== 'deepseek-harness' || execution.state !== 'active')) {
        throw new Error('Child inference lost its parent delegation')
      }
      return next()
    }
    await checkExecution(identity, rpc)
    return next()
  })
  // DSH can schedule independent tools concurrently. The shared execution has
  // a single in-flight operation, so reserve one before each top-level body.
  let queue = Promise.resolve()
  let active
  let uncertain
  ctx.on('tools/execute', (execution, next) => {
    if (execution.agent !== agent) throw new Error('Untracked nested Agent tool execution')
    if (execution.parent) {
      if (!active || execution.rootCallId !== active) throw new Error('Native tool parent lost ownership')
      const rejection = rejectedArguments(execution)
      if (rejection) return rejection
      return Promise.resolve().then(next).then(result => {
        if (!result || (result.isError && !terminalMcpFailure(execution, result) && !terminalFileFailure(execution, result) && !terminalReadFailure(execution, result) && !terminalSubagentFailure(execution, result)) || execution.signal?.aborted) uncertain = true
        return result
      }, error => { uncertain = true; throw error })
    }
    const run = queue.then(async () => {
      if (receiptFailure) throw receiptFailure
      await beforeRequest()
      if (!message) await checkExecution(identity, rpc)
      if (isCanonicalTask(execution)) return next()
      const rejection = rejectedArguments(execution)
      if (rejection) return rejection
      const call = { id: execution.callId, name: execution.name, arguments: execution.arguments }
      if (isManagedMcp(execution)) call.pre_effect_error_codes = ['MCP_SESSION_EXPIRED']
      // DSH's local writer refuses an unobserved overwrite before modifying the target.
      if (call.name === 'write' && fileWrite && tools.get(call.name, agent) === fileWrite) {
        call.pre_effect_error_codes = ['FS_NOT_OBSERVED']
      }
      // Native escalation validation/decisions happen before shell or file
      // dispatch. Bind refusals to the actual scoped body and native policy.
      const requestedMode = call.arguments?.sandbox_permissions
      const sandboxTool = nativeSandboxTools.get(call.name)
      const currentMode = sandboxPolicy?.resolve?.({ session: agent?.session })?.mode
      const sandboxRequest = sandboxTool && tools.get(call.name, agent) === sandboxTool
        && ['workspace-write', 'danger-full-access'].includes(requestedMode)
        && typeof call.arguments?.justification === 'string' && currentMode
      if (sandboxRequest) call.pre_effect_error_codes = [...(call.pre_effect_error_codes ?? []), 'SANDBOX_ESCALATION_REJECTED']
      const operation_id = await rpc(message ? 'matrix.message.begin_tools' : 'begin_tools', { identity, calls: [call] })
      active = execution.rootCallId || call.id
      if (['subagent', 'fork'].includes(call.name) && !call.arguments?.run_in_background) delegation = operation_id
      uncertain = false
      try {
        let result = await next()
        let code = result?.error?.info?.code
        // Core records pre-dispatch sandbox denials under one receipt code.
        if (sandboxRequest && result?.error?.info?.name === 'SandboxEscalationError' &&
            ['SANDBOX_ESCALATION_INVALID_ARGUMENT', 'SANDBOX_ESCALATION_UNAVAILABLE',
             'SANDBOX_ESCALATION_CANCELLED', 'SANDBOX_ESCALATION_REJECTED'].includes(code)) {
          code = 'SANDBOX_ESCALATION_REJECTED'
        }
        const refused = result?.isError === true && call.pre_effect_error_codes?.includes(code)
        const mcpFailure = terminalMcpFailure(execution, result)
        const fileFailure = terminalFileFailure(execution, result)
        const readFailure = terminalReadFailure(execution, result)
        const subagentFailure = terminalSubagentFailure(execution, result)
        if (uncertain || !result || (result.isError && !readFailure && !refused && !mcpFailure && !fileFailure && !subagentFailure)
            || execution.signal?.aborted || !Array.isArray(result.content)) {
          // Keep the native failure available in durable session history. The
          // outstanding operation still fences the next inference/tool request.
          if (result?.isError && Array.isArray(result.content) && !execution.signal?.aborted) return result
          throw new Error('Native tool result is unconfirmed')
        }
        const receipt = { id: call.id, content: result.content, isError: result.isError === true }
        if (mcpFailure || fileFailure || readFailure || subagentFailure) receipt.status = 'error'
        if (refused) Object.assign(receipt, { status: 'error', effect: 'none', error_code: code })
        try {
          await rpc(message ? 'matrix.message.finish_tools' : 'finish_tools', { identity, operation_id, results: [receipt] })
        } catch (error) {
          // Let DSH persist the real tool/result before stopping the turn.
          // A receipt failure must neither replace that evidence nor permit
          // another tool/model request while Core still holds the operation.
          receiptFailure = error
        }
        return result
      } finally {
        active = undefined
        delegation = undefined
      }
    })
    queue = run.catch(() => {})
    return run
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
