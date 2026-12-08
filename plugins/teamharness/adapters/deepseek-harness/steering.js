import { createServer } from 'node:net'

// The bridge owns the private socket directory and authenticates Matrix controls.
// A receipt means the native inbox was flushed, not that a tool was cancelled.
export async function openSteering(path, agent, { message, flush, beforeSteer = async () => {} }) {
  if (!path) return { close: async () => {} }
  const inputs = new Map()
  let pending = Promise.resolve()
  const server = createServer(socket => {
    let input = ''
    socket.setEncoding('utf8')
    socket.on('error', () => {})
    socket.on('data', chunk => {
      input += chunk
      if (!input.includes('\n')) return
      socket.pause()
      pending = pending.catch(() => {}).then(async () => {
        const request = JSON.parse(input.slice(0, input.indexOf('\n')))
        if (typeof request.event_id !== 'string' || typeof request.body !== 'string' || !request.body.trim()) {
          throw new Error('Invalid steering input')
        }
        let entry = inputs.get(request.event_id)
        if (entry) {
          if (entry.body !== request.body) throw new Error('Steering event changed')
          if (entry.committed) return { accepted: true }
        } else {
          if (agent.status === 'idle') return { accepted: false }
          const source = await beforeSteer(request)
          if (agent.status === 'idle') return { accepted: false }
          agent.steer(message(request))
          entry = { body: request.body, committed: false, source }
          inputs.set(request.event_id, entry)
        }
        try {
          await flush(request, entry.source)
        } catch (error) {
          return { retry: true, error: String(error) }
        }
        entry.committed = true
        return { accepted: true }
      })
      pending.then(receipt => socket.end(JSON.stringify(receipt) + '\n'),
        error => socket.end(JSON.stringify({ error: String(error) }) + '\n'))
    })
  })
  await new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(path, resolve)
  })
  return { close: async () => {
    await new Promise(resolve => server.close(resolve))
    await pending.catch(() => {})
  } }
}
