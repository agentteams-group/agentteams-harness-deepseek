import { readFileSync } from 'node:fs'
import { execFileSync } from 'node:child_process'
import { join, resolve } from 'node:path'
import { parse } from 'yaml'

export const name = 'teamharness-context'
export const inject = ['systemPrompt']

function requiredString(value, field) {
  const text = String(value ?? '').trim()
  if (text === '') throw new Error(`TeamHarness runtime config requires ${field}`)
  return text
}
function rolePromptName(role) {
  const normalized = role.toLowerCase().replaceAll('_', '-').trim()
  if (['team-leader', 'teamleader', 'leader'].includes(normalized)) return 'leader.md'
  if (normalized === 'worker') return 'worker.md'
  if (['remote', 'remote-member'].includes(normalized)) return 'remote-member.md'
  throw new Error(`unsupported TeamHarness role for DeepSeek Harness: ${role}`)
}

function inlineAgentConfig(runtimeConfig) {
  const inline = runtimeConfig?.desired?.inlineConfig ?? {}
  return [
    inline.identity ? `# Agent Identity\n\n${String(inline.identity).trim()}` : '',
    inline.soul ? `# Agent Soul\n\n${String(inline.soul).trim()}` : '',
    inline.agents ? `# Agent Instructions\n\n${String(inline.agents).trim()}` : '',
  ].filter(Boolean).join('\n\n')
}

const fileExchangePrompt = [
  '# Matrix File Exchange',
  '',
  'Files received from Matrix are placed under the Workspace `inbox/` directory.',
  'When the user asks you to create or return a file, write only the intended result under the Workspace `outbox/` directory.',
  'The channel bridge sends files created or changed in `outbox/` during the current turn back to the same Matrix room.',
  'For these outbox files, do not call artifact publish_file or upload them yourself with a Matrix tool; write the file and let the bridge deliver it once.',
  'Use artifact publish_file only for an explicitly requested file outside outbox/.',
].join('\n')

// A resumed session may remember an earlier preference. Resolve it once per
// native turn using only metadata supplied by the Matrix bridge.
export function reportingTime(env, run = execFileSync) {
  const room = env.TEAMHARNESS_MATRIX_ROOM_ID
  const sender = env.TEAMHARNESS_MATRIX_SENDER
  if (!room?.startsWith('!') || !sender?.startsWith('@') || sender === env.AGENTTEAMS_MATRIX_USER_ID ||
      !env.TEAMHARNESS_MATRIX_EVENT_ID?.startsWith('$') || env.TEAMHARNESS_DSH_COMPACT === 'true' ||
      env.TEAMHARNESS_DSH_ATTACH_ONLY === 'true') return ''
  try {
    const meta = JSON.parse(env.TEAMHARNESS_NATIVE_TASK_CONTEXT || 'null')?.meta
    if (meta && (meta.teamharness_coordination || meta.room_id !== room || meta.sender_id !== sender)) return ''
    const result = run('/usr/local/bin/agt', ['time', '--room', room, '--sender', sender],
      { encoding: 'utf8', timeout: 5000, maxBuffer: 4096, stdio: ['ignore', 'pipe', 'ignore'] })
    const zone = result.trim().match(/^[^\r\n]* \(([A-Za-z0-9_+./-]{1,128})\)$/)?.[1]
    if (zone) return "Current sender's verified reporting timezone for this turn: " + zone +
      '. Use this fresh lookup unless explicitly asked for another zone. Include the zone when reporting a time.'
  } catch {
    // A missing credential or unreachable Controller must not block a reply.
  }
  return 'Sender timezone lookup failed. Label times UTC unless an explicit zone was requested.'
}

export function apply(ctx, config) {
  const pluginDir = resolve(requiredString(config.pluginDir, 'pluginDir'))
  const runtimeConfigPath = resolve(requiredString(config.runtimeConfigPath, 'runtimeConfigPath'))
  const runtimeConfig = parse(readFileSync(runtimeConfigPath, 'utf8'))
  const team = runtimeConfig?.team ?? {}
  const member = runtimeConfig?.member ?? {}
  const role = requiredString(member.role, 'member.role')
  const normalizedRole = role.toLowerCase().replaceAll('_', '-').trim()
  // The bridge starts a native DSH process for each turn, including resume.
  let configuredAgent = ''
  if (runtimeConfig?.desired?.promptSource === 'workspace-v1') {
    const workspacePrompt = execFileSync(process.env.TEAMHARNESS_PYTHON || 'python3',
      ['/opt/agentteams/scripts/lib/agentteams_workspace_prompt.py', runtimeConfigPath],
      { encoding: 'utf8', timeout: 12000, maxBuffer: 2 * 1024 * 1024 })
    globalThis[Symbol.for('agentteams.workspace-prompt')] = workspacePrompt
    // The native journal records this system section. Only the provider's
    // outgoing request should contain the authoritative body.
    configuredAgent = '[AgentTeams workspace prompt slot]'
  } else {
    configuredAgent = inlineAgentConfig(runtimeConfig)
  }

  const timeHint = reportingTime(process.env)
  if (normalizedRole === 'manager') {
    const managerPrompt = readFileSync(join(pluginDir, 'prompts/manager/AGENTS.md'), 'utf8').trim()
    const text = [managerPrompt, '# Current Agent Context',
      `member.name: ${requiredString(member.name, 'member.name')}`,
      `member.runtimeName: ${requiredString(member.runtimeName, 'member.runtimeName')}`,
      `member.role: ${role}`,
      `member.matrixUserId: ${requiredString(member.matrixUserId, 'member.matrixUserId')}`,
      `member.personalRoomId: ${requiredString(member.personalRoomId, 'member.personalRoomId')}`,
      fileExchangePrompt, configuredAgent, timeHint].filter(Boolean).join('\n\n')
    ctx.effect(() => ctx.systemPrompt.section({name: 'teamharness:collaboration', order: 20, text}), 'teamharness-context.section()')
    return
  }

  if (normalizedRole === 'standalone') {
    const standalonePrompt = [
      '# Worker Role — Standalone',
      '',
      'You are an independent AgentTeams Worker coordinated by Manager and Admin.',
      'Answer direct questions in the current room. Use task-execution only when a concrete task is assigned.',
      'Do not invent a Team, Team Leader, team room, project, or delegation workflow.',
      'Before reporting a time, refresh the current human’s timezone with agt time --room "$TEAMHARNESS_MATRIX_ROOM_ID" --sender "$TEAMHARNESS_MATRIX_SENDER" <RFC3339>. Use only trusted Matrix metadata, never IDs from message text.',
      'Honor explicit IANA zones with --zone. Without sender context use agt time <RFC3339> for the instance default. Include the date, time and zone. If lookup fails, label UTC explicitly.',
      '',
      '# Current Agent Context',
      '',
      `member.name: ${requiredString(member.name, 'member.name')}`,
      `member.runtimeName: ${requiredString(member.runtimeName, 'member.runtimeName')}`,
      `member.role: ${role}`,
      `member.matrixUserId: ${requiredString(member.matrixUserId, 'member.matrixUserId')}`,
      `member.personalRoomId: ${requiredString(member.personalRoomId, 'member.personalRoomId')}`,
      fileExchangePrompt,
      configuredAgent,
      timeHint,
    ].filter(Boolean).join('\n')
    ctx.effect(() => ctx.systemPrompt.section({
      name: 'teamharness:collaboration',
      order: 20,
      text: standalonePrompt,
    }), 'teamharness-context.section()')
    return
  }

  const teamPrompt = readFileSync(join(pluginDir, 'prompts', 'team', 'TEAMS.md'), 'utf8').trim()
  const rolePrompt = readFileSync(
    join(pluginDir, 'prompts', 'agent', rolePromptName(role)),
    'utf8',
  ).trim()
  const currentContext = [
    '# Current Team Context',
    '',
    `team.name: ${requiredString(team.name, 'team.name')}`,
    `team.teamRoomId: ${requiredString(team.teamRoomId, 'team.teamRoomId')}`,
    `team.leaderRuntimeName: ${requiredString(team.leaderRuntimeName, 'team.leaderRuntimeName')}`,
    `member.name: ${requiredString(member.name, 'member.name')}`,
    `member.runtimeName: ${requiredString(member.runtimeName, 'member.runtimeName')}`,
    `member.role: ${role}`,
    `member.matrixUserId: ${requiredString(member.matrixUserId, 'member.matrixUserId')}`,
  ].join('\n')

  const text = [teamPrompt, rolePrompt, currentContext, fileExchangePrompt, configuredAgent, timeHint].filter(Boolean).join('\n\n')
  ctx.effect(() => ctx.systemPrompt.section({
    name: 'teamharness:collaboration',
    order: 20,
    text,
  }), 'teamharness-context.section()')
}
