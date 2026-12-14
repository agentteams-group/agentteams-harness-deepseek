import { createHash } from 'node:crypto'


export function matrixEventMessageId(eventId, attempt = 1) {
  const key = attempt > 1 ? `${eventId}:attempt:${attempt}` : eventId
  return `matrix-${createHash('sha256').update(key).digest('hex')}`
}


export function creationHint(context) {
  const sources = context?.sources
  if (!sources?.length || !['leader', 'manager', 'team_leader'].includes(context.role)) return ''
  if (sources.length === 1) {
    return "For task create, the framework binds this message automatically. Omit inputId and relatedInputIds. Never reuse earlier turns' references.\n"
  }
  const refs = sources.map(({ inputId, eventId }) => ({ inputId, eventId }))
  return "For task create, select the original request's inputId only from these current inputs. " +
    "Use relatedInputIds only for amendments to that request.\n[Task input references]\n" + JSON.stringify(refs) + "\n"
}
