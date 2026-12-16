import { spawn } from 'node:child_process'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'

// One ordered pipe per message. Never retry an ambiguous tool reservation or receipt.
export class TurnBridge {
  constructor(env = process.env) {
    const child = this.child = spawn(env.TEAMHARNESS_PYTHON || 'python3',
      [fileURLToPath(new URL('./turn-bridge.py', import.meta.url))], { env, stdio: ['pipe', 'pipe', 'inherit'] })
    this.lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]()
    this.queue = Promise.resolve()
    child.on('error', () => child.stdout.destroy())
    child.stdin.on('error', () => child.kill())
  }

  request(frame) {
    const run = this.queue.then(async () => {
      if (!this.child.stdin.writable) throw new Error('DSH turn bridge closed')
      this.child.stdin.write(JSON.stringify(frame) + '\n')
      const {value, done} = await this.lines.next()
      if (done) throw new Error('DSH turn bridge lost its response')
      const response = JSON.parse(value)
      if ('error' in response) throw new Error(response.error)
      return response.value
    })
    this.queue = run.catch(() => {})
    return run
  }

  rpc(action, fields) {
    return this.request({rpc: {...fields, action, runtime:'deepseek-harness', device_delivery:true}})
  }

  context(context, carrier) {
    return this.request({context, carrier})
  }

  close() {
    this.child.stdin.end()
  }
}
