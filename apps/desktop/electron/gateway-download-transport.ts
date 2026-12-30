import http from 'node:http'
import https from 'node:https'

import { downloadAgentFor, withRetry } from './api-transport'
import { destroyStalledBody } from './gateway-file-download'
import { DEFAULT_FETCH_TIMEOUT_MS, resolveTimeoutMs } from './hardening'
import { nativeGatewayHttpHeaders } from './local-gateway'
import { requestIdHeader, resolveRequestId, timeoutMessage } from './request-id'

// Retry only the connection phase, never a save dialog or a partially saved body.
export async function downloadViaTokenToFile(url, token, ctx, finalizeGatewayDownload, options: any = {}) {
  const parsed = new URL(url)

  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error(`Unsupported Hermes backend URL protocol: ${parsed.protocol}`)
  }

  // I9: one correlation id per download; the connection retry shares it.
  const requestId = resolveRequestId(options.requestId)

  const res: http.IncomingMessage = await withRetry(async () => {
    const headers = options.gatewayDescriptor
      ? await nativeGatewayHttpHeaders(options.gatewayDescriptor, url)
      : options.bearer ? { Authorization: `Bearer ${options.bearer}` } : { 'X-Hermes-Session-Token': token }

    return new Promise<http.IncomingMessage>((resolve, reject) => {
      const client = parsed.protocol === 'https:' ? https : http
      const timeoutMs = resolveTimeoutMs(options.timeoutMs, DEFAULT_FETCH_TIMEOUT_MS)

      const req = client.request(parsed, {
        agent: downloadAgentFor(parsed.protocol), method: 'GET', headers: { ...requestIdHeader(requestId), ...headers }
      }, response => {
        req.setTimeout(0)
        resolve(response)
      })

      req.on('error', reject)
      req.setTimeout(timeoutMs, () => req.destroy(new Error(timeoutMessage(timeoutMs, requestId))))
      req.end()
    })
  }, { method: 'GET' })

  // Node does not follow redirects: never send a one-use grant to a new target.
  if (res.statusCode && res.statusCode >= 300 && res.statusCode < 400) {
    res.destroy()
    throw new Error(`Unexpected download redirect (${res.statusCode})`)
  }

  destroyStalledBody(res, resolveTimeoutMs(options.bodyIdleTimeoutMs, DEFAULT_FETCH_TIMEOUT_MS))

  return finalizeGatewayDownload(res, res.statusCode || 500, res.headers || {}, {
    ...ctx, abort: () => res.destroy()
  })
}
