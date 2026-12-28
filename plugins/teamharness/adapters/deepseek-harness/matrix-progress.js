import { createRequire } from "node:module";
import { execFile } from 'node:child_process'
import { recoveryCall } from './managed-native.js'

async function fileActivity(path, project) {
  if (!Array.isArray(path) && (typeof path !== 'string' || !path || path.length > 4096)) return
  return new Promise((resolve) => {
    const child = execFile('python3', ['/opt/agentteams/scripts/lib/run_file_activity.py'],
      { timeout: 650, maxBuffer: 16384 }, (error, stdout) => {
        if (error) return resolve(undefined)
        try {
          const info = JSON.parse(stdout)
          resolve((Array.isArray(path) ? info?.file_activity : info?.path) ? info : undefined)
        } catch { resolve(undefined) }
      })
    child.stdin?.on('error', () => resolve(undefined))
    child.stdin?.end(JSON.stringify(Array.isArray(path) ? { operation: "paths", paths: path, project } : { path, project }))
  })
}

export function progressRunId(identity, room, eventId) {
  if (identity?.task_id) return recoveryCall('task_run_id', identity)
  if (identity?.event_key) return `deepseek:message:${identity.event_key}:${identity.generation}`
  return `deepseek:message:${room}:${eventId}`
}

/** Display native events through the shared run-block contract, never as agent input. */
export class MatrixProgress {
  constructor(transport, session, runId, taskPhase, output) {
    if (output) {
      try {
        this.changes = createRequire(import.meta.url)('/opt/agentteams/scripts/lib/run_output_changes.cjs')(output)
      } catch { /* Optional Core helper. */ }
    }
    Object.assign(this, { transport, session, runId, taskPhase })
    this.closed = false
    this.calls = new Map()
    this.childCount = 0
    this.children = new Map()
    this.supplementId = undefined
    this.supplements = new Set()
    this.thinkingQueue = Promise.resolve()
    this.toolQueue = Promise.resolve()
    this.secrets = [transport.token, ...Object.entries(process.env)
      .filter(([key]) => /(?:TOKEN|PASSWORD|API_KEY|SECRET)$/.test(key)).map(([, value]) => value)]
      .filter(value => typeof value === 'string' && value.length >= 8)
  }

  safe(value, key = '') {
    if (/(?:^|_)(?:token|password|api_key|secret|authorization)$/i.test(key)) return '[REDACTED]'
    if (Array.isArray(value)) return value.map(item => this.safe(item))
    if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, this.safe(item, name)]))
    if (typeof value === 'string') {
      try {
        const parsed = JSON.parse(value)
        if (parsed && typeof parsed === 'object') return JSON.stringify(this.safe(parsed))
      } catch {}
      for (const secret of this.secrets) value = value.split(secret).join('[REDACTED]')
      return value.replace(/\bBearer\s+[A-Za-z0-9._~+\/-]+=*/gi, 'Bearer [REDACTED]')
        .replace(/((?:access_token|api_key|apiKey|password|secret|authorization)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,}]+)/gi, '$1"[REDACTED]"')
        .replace(/(https?:\/\/)[^/\s@]+@/g, '$1[REDACTED]@')
    }
    return value
  }

  bounded(value) {
    const safe = this.safe(value), text = JSON.stringify(safe)
    const bytes = Buffer.from(text)
    return bytes.length > 4096 ? { preview: bytes.subarray(0, 4093).toString('utf8').replace(/\uFFFD$/, '') + '…', truncated: true } : safe
  }

  get queue() {
    return Promise.all([this.thinkingQueue, this.toolQueue])
  }

  observe(session, event) {
    if (session !== this.session) return
    const segment = this.supplementId
    if (!['assistant/chunk', 'assistant/message', 'compaction/start', 'compaction/end', 'tool/call', 'tool/result', 'subagent/catalog', 'turn/end'].includes(event.type)) return
    if (event.type === 'assistant/chunk' && event.data.chunk?.type !== 'reasoning-delta') return
    const changes = new Map()
    if (this.changes && event.type === 'tool/call') {
      const { callId, name } = event.data
      if (['write', 'edit', 'bash'].includes(name)) {
        let command = false
        try {
          const args = JSON.parse(event.data.arguments)
          command = name === 'bash' && !args.background && !args.run_in_background
        } catch {}
        this.changes.start(callId, command)
      }
    } else if (this.changes && event.type === 'tool/result') {
      for (const result of event.data.message?.content ?? []) {
        if (result.type === 'tool-result') changes.set(result.toolCallId, this.changes.finish(result.toolCallId, !result.isError))
      }
    }
    this.enqueue(event, segment, changes)
  }

  observeChild(type, { parentSessionId, id, runId, stopReason }) {
    if (!parentSessionId || parentSessionId !== this.session.id || !id || !runId) return
    // Keep child output out of the parent Matrix room.
    this.enqueue({ type, data: { id, runId, stopReason } })
  }

  enqueue(event, segment, changes) {
    const lane = event.type.startsWith('assistant/') ? 'thinkingQueue' : 'toolQueue'
    const pending = event.type === 'turn/end' ? this.queue : this[lane]
    this[lane] = pending.then(() => this.publish(event, segment, changes)).catch(error => {
      console.error('Matrix native progress delivery failed:', error.message)
    })
  }

  continueAfter(eventId, original, supplement) {
    if (this.supplements.has(eventId)) return
    this.supplements.add(eventId)
    this.supplementId = eventId
    const context = { original_request: original.slice(0, 2500), latest_user_message: supplement.slice(0, 2500),
      tool_progress: [...this.calls.values()].slice(-4).map(call => call.block.status) }
    const task = new Promise((resolve, reject) => {
      const child = execFile('/opt/agentteams/harness-health', ['--supplement-feedback'],
        { timeout: 9000, maxBuffer: 8192 }, (error, output) => {
          if (error) return reject(error)
          try { resolve(JSON.parse(output).text) } catch (parseError) { reject(parseError) }
        })
      child.stdin.on('error', () => {})
      child.stdin.end(JSON.stringify(context))
    }).then(text => {
      if (text) return this.send({ type: 'text', text: this.safe(text) }, undefined, eventId, true)
    }).catch(() => console.error('Matrix supplement feedback was unavailable'))
    this.transport.deliveries.add(task)
    task.finally(() => this.transport.deliveries.delete(task))
  }

  async send(block, previous, segment, feedback = false) {
    // DSH is a raw Matrix client: never leak progress if room encryption changes.
    try {
      await this.transport.api(`/rooms/${encodeURIComponent(this.transport.room)}/state/m.room.encryption/`)
      throw new Error('Native progress requires an unencrypted Matrix room')
    } catch (error) {
      if (error.status !== 404 || error.code !== 'M_NOT_FOUND') throw error
    }
    const content = { msgtype: 'm.notice', body: block.text || (block.type === 'thinking' ? block.content : block.tool_name ? `${block.tool_name} · ${block.status}` : '执行过程'),
      'org.agentteams.progress_only': true, 'm.mentions': { user_ids: [] },
      'org.agentteams.run': { version: '1', run_id: this.runId, blocks: [block] } }
    if (segment) content['org.agentteams.run'].supplement_event_id = segment
    if (feedback) {
      content['org.agentteams.run'].supplement_ack = true
      content['m.relates_to'] = { 'm.in_reply_to': { event_id: segment } }
    }
    return this.transport.send(previous ? { ...content, ...(block.file_activity ? { 'org.agentteams.run': undefined } : {}), 'm.new_content': content,
      'm.relates_to': { rel_type: 'm.replace', event_id: previous } } : content)
  }

  async finishReasoning(summary, segment) {
    const stream = this.reasoning
    this.reasoning = undefined
    const text = summary || stream?.text
    if (text) await this.send({ type: 'thinking', content: this.safe(text).slice(0, 4096), isStreaming: false },
      stream?.eventId, stream ? stream.segment : segment)
  }

  async finish(kind, segment = this.supplementId) {
    if (this.closed) return
    await this.finishReasoning()
    await this.send({ type: 'end', kind, title: { completed: '已完成', quiet: '已处理', failed: '执行失败', cancelled: '已停止' }[kind] }, undefined, segment)
    this.closed = true
  }

  async publish({ type, data }, segment, changes) {
    if (type === 'subagent/catalog' || type === 'subagent/start') {
      // Catalog and start may arrive in either order. The name is unique within the parent.
      const id = type === 'subagent/catalog' ? data.childId : data.id
      if (!id) return
      const child = this.children.get(id) ?? {}
      if (type === 'subagent/catalog') child.name = data.name
      else child.runId ??= data.runId
      this.children.set(id, child)
      return
    }
    if (type === 'subagent/end') {
      const child = this.children.get(data.id)
      if (!child || child.runId !== data.runId || child.status) return
      child.status = data.stopReason === 'completed' ? 'completed' : data.stopReason === 'aborted' ? 'stopped' : 'failed'
      // A fast child can settle before the parent receives the activation receipt.
      const call = child.call
      if (call?.eventId) {
        call.block.subagents = call.block.subagents.map(row => ({ ...row, status: child.status }))
        await this.send(call.block, call.eventId, call.segment)
      }
      return
    }
    if (type === 'compaction/start' || type === 'compaction/end') {
      const id = 'context:' + data.compactionId
      const call = this.calls.get(id)
      const block = { type: 'tool_call', tool_name: 'context_compaction', tool_call_id: id,
        arguments: {}, started_at: call?.block.started_at ?? Date.now(), status: 'running' }
      if (type === 'compaction/end') {
        block.status = data.error ? 'failed' : 'succeeded'
        block.finished_at = Date.now()
      }
      const receipt = await this.send(block, call?.eventId, call ? call.segment : segment)
      this.calls.set(id, { block, eventId: call?.eventId ?? receipt.event_id, segment })
    } else if (type === 'turn/end') {
      const success = this.replied ? 'completed' : 'quiet'
      const kind = data.reason?.kind === 'completed' ? success : data.reason?.kind === 'error' ? 'failed' : 'cancelled'
      await this.finish(kind, segment)
    } else if (type === 'assistant/chunk' && data.chunk?.type === 'reasoning-delta' && data.chunk.text) {
      if (this.reasoning && (data.turn !== this.reasoning.turn || data.step !== this.reasoning.step)) {
        await this.finishReasoning()
      }
      const stream = this.reasoning ??= { turn: data.turn, step: data.step, text: '', segment }
      stream.text = (stream.text + data.chunk.text).slice(0, 4096)
      const now = Date.now()
      if (stream.last != null && now - stream.last < 2000) return
      stream.last = now
      const receipt = await this.send({ type: 'thinking', content: this.safe(stream.text), isStreaming: true },
        stream.eventId, stream.segment)
      stream.eventId ??= receipt.event_id
    } else if (type === 'assistant/message') {
      const content = data.message?.content ?? []
      const text = content.filter(block => block.type === 'text').map(block => block.text).join('').trim()
      this.replied = Boolean(text && text !== 'NO_REPLY')
      const summary = content.filter(block => block.type === 'reasoning' && block.text)
        .map(block => block.text).join('\n\n')
      await this.finishReasoning(summary, segment)
    } else if (type === 'tool/call' && !this.calls.has(data.callId)) {
      let args
      try { args = JSON.parse(data.arguments) } catch { args = { raw: data.arguments } }
      const block = { type: 'tool_call', tool_name: data.name, tool_call_id: data.callId,
        arguments: this.bounded(args && typeof args === 'object' && !Array.isArray(args) ? args : { value: args }),
        status: 'running', started_at: Date.now() }
      if (['write', 'edit'].includes(data.name)) {
        const info = await fileActivity(args?.path ?? args?.file_path ?? args?.filePath, this.session?.meta?.cwd)
        if (info) block.file_activity = info
      }
      if (['subagent', 'fork'].includes(data.name)) {
        const number = ++this.childCount
        const label = value => typeof value === 'string' ? this.safe(value).trim().split('\n', 1)[0] : ''
        const name = label(args?.name || args?.agent_name).slice(0, 48) || `DeepSeek-${number}`
        const task = label(args?.description || args?.task || args?.prompt).slice(0, 160)
        block.subagent_action = 'spawn_agent'
        block.subagent_target = task
        block.subagents = [{ id: `child-${number}`, name, task, status: 'running' }]
      }
      const receipt = await this.send(block, undefined, segment)
      this.calls.set(data.callId, { block, eventId: receipt.event_id, segment })
    } else if (type === 'tool/result') {
      for (const result of data.message?.content ?? []) {
        const call = this.calls.get(result.toolCallId)
        if (!call || result.type !== 'tool-result') continue
        call.block = { ...call.block, status: result.isError ? 'failed' : 'succeeded',
          result: this.bounded(result.content), finished_at: Date.now() }
        if (call.block.file_activity && call.eventId) call.block.arguments = { path: call.block.file_activity.path }
        const paths = changes?.get(result.toolCallId)
        if (paths?.length) Object.assign(call.block, await fileActivity(paths, this.session?.meta?.cwd))
        if (call.block.subagents) {
          // DSH returns {kind: 'activation', name} when delegation starts, before settlement.
          const name = !result.isError && data.meta?.kind === 'activation' && typeof data.meta.name === 'string' && data.meta.name
          const child = name && [...this.children.values()].find(entry => entry.name === name)
          if (child) child.call = call
          const status = result.isError ? 'failed' : child?.status ?? (child?.runId ? 'running' : 'created')
          call.block.subagents = call.block.subagents.map(row => ({
            ...row, name: name ? this.safe(name).slice(0, 48) : row.name, status,
          }))
        }
        await this.send(call.block, call.eventId, call.segment)
      }
    }
  }
}
