import { renameSync, writeFileSync } from 'node:fs'

export async function compactContext(ctx, agent) {
  await agent.whenIdle()
  const result = await ctx.get('compaction').compactNow(agent, AbortSignal.timeout(270000))
  if (!result) throw new Error('No safe DSH context range available for compaction')
}

export async function captureContext(ctx, agent, selection, path = process.env.TEAMHARNESS_DSH_USAGE_PATH) {
  if (!path) return
  const used = ctx.get('tokenMeter')?.measure(agent.session).totalTokens
  const info = await ctx.get('llm').resolveModelInfo(selection.provider, selection.model, AbortSignal.timeout(2000))
  const window = info.context?.contextWindow
  if (!Number.isSafeInteger(used) || used < 0 || !Number.isSafeInteger(window) || window <= 0) {
    throw new Error('Native DSH context measurement unavailable')
  }
  const temporary = path + '.' + process.pid
  writeFileSync(temporary, JSON.stringify({session: agent.session.id, used_tokens: used, window_tokens: window,
    read_only: !ctx.get('compaction')?.compactNow}), {mode: 0o600, flag: 'wx'})
  renameSync(temporary, path)
}
