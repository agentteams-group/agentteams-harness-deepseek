import { Readable } from 'node:stream'
import { WebStandardStreamableHTTPServerTransport } from '@modelcontextprotocol/server'

export class StreamableHTTPServerTransport extends WebStandardStreamableHTTPServerTransport {
  async serve(req, res, message) {
    const controller = new AbortController()
    res.on('close', () => controller.abort())
    const request = new Request('http://' + req.headers.host + req.url, {
      method: req.method, headers: req.headers, signal: controller.signal,
      body: message === undefined ? undefined : JSON.stringify(message),
    })
    const response = await this.handleRequest(request)
    res.writeHead(response.status, Object.fromEntries(response.headers))
    if (response.body) Readable.fromWeb(response.body).on('error', () => res.destroy()).pipe(res)
    else res.end()
  }
}
