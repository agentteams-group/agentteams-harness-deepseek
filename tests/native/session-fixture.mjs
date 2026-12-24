import * as nativeRegistry from '@deepseek-ai/dsh-tool-registry-native'
import { ToolRuntime } from '@deepseek-ai/dsh-tools'
import { Context } from '@deepseek-ai/cordis'
import SessionProjections from '@deepseek-ai/dsh-session-projection'
import SessionData from '@deepseek-ai/dsh-session-data-persisted'
import { buildSessionHeader } from '@deepseek-ai/dsh-session'

export async function sessionContext() {
  const ctx = new Context()
  await ctx.plugin(SessionData).await()
  await ctx.plugin(SessionProjections).await()
  return ctx
}

export async function openSession(ctx, id, cwd) {
  const data = await ctx.sessionData.create(buildSessionHeader(id, { cwd }))
  const session = ctx.sessions.prepare(data, { mode: 'create' })
  await data.flush()
  const leave = ctx.sessions.enter(session)
  ctx.sessions.announce(session)
  let closed = false
  const close = async () => {
    if (closed) return
    closed = true
    leave()
    await data.close()
  }
  return { session, close }
}

export async function readSession(persistence, id) {
  const handle = await persistence.open(id, 'read')
  try { return { ...await handle.read(), header: handle.header } } finally { await handle.close() }
}

export async function installTools(ctx) {
  await ctx.plugin(ToolRuntime).await()
  await ctx.plugin(nativeRegistry).await()
}

export async function executeTool(tools, { agent, signal, callId, name, arguments: args }) {
  const batch = await tools.execute({ agent, signal, calls: [
    { type: 'tool-call', id: callId, name, arguments: JSON.stringify(args) },
  ] })
  return { ...batch.results[0].result, concludesTurn: batch.concluded }
}
