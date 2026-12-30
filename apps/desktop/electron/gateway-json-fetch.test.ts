/**
 * I9 hermes:api -> fetchJson -> desktop failure line join, driven through the REAL transport
 * against a real hanging HTTP server (the gateway that never answers) with an injected timeout.
 */
import http from 'node:http'
import type { AddressInfo } from 'node:net'

import { afterEach, expect, test } from 'vitest'

import { destroyKeepaliveAgents } from './api-transport'
import { createGatewayJsonFetch, formatApiRequestFailure } from './gateway-json-fetch'
import { withRequestId } from './request-id'

const { fetchJson, fetchPublicJson } = createGatewayJsonFetch({
  hermesHome: '/tmp/hermes-home',
  headersForRemoteRequest: () => ({})
})

afterEach(() => destroyKeepaliveAgents())

async function hangingServer(): Promise<{ server: http.Server; base: string; headers: http.IncomingHttpHeaders[] }> {
  const headers: http.IncomingHttpHeaders[] = []

  const server = http.createServer((req, _res) => {
    headers.push(req.headers) // never answer: the desktop client's timeout is what fires
  })

  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address() as AddressInfo

  return { server, base: `http://127.0.0.1:${port}`, headers }
}

async function close(server: http.Server): Promise<void> {
  server.closeAllConnections()
  await new Promise<void>(resolve => server.close(() => resolve()))
}

test('hermes:api -> fetchJson -> desktop failure line share the renderer request id', async () => {
  const { server, base, headers } = await hangingServer()

  try {
    const outcome = await withRequestId('dt-renderer-42', async () => {
      const error = await fetchJson(`${base}/api/sessions`, 'tok', { timeoutMs: 120 }).then(
        () => null,
        (reason: Error) => reason
      )

      // formatApiRequestFailure runs inside the same IPC scope in main.ts (the handler's catch).
      return { error, line: formatApiRequestFailure({ method: 'GET', path: '/api/sessions' }, error) }
    })

    const { error: caught, line } = outcome

    expect(caught?.message).toBe('Timed out connecting to Hermes backend after 120ms (requestId=dt-renderer-42)')
    expect(headers[0]['x-hermes-request-id']).toBe('dt-renderer-42')
    expect(line.startsWith('[hermes:api GET /api/sessions requestId=dt-renderer-42] ')).toBe(true)
    expect(line).toContain('Timed out connecting to Hermes backend after 120ms (requestId=dt-renderer-42)')
  } finally {
    await close(server)
  }
})

test('a request with no explicit id still joins: the ambient id is minted once and printed, never none', async () => {
  const { server, base, headers } = await hangingServer()

  try {
    const outcome = await withRequestId(undefined, async () => {
      const error = await fetchPublicJson(`${base}/api/status`, { timeoutMs: 120 }).then(
        () => null,
        (reason: Error) => reason
      )

      return { error, line: formatApiRequestFailure({ method: 'GET', path: '/api/status' }, error) }
    })

    const id = /\(requestId=([^)]+)\)/.exec(outcome.error?.message ?? '')?.[1] ?? ''

    expect(id).toMatch(/^dt-/)
    expect(headers[0]['x-hermes-request-id']).toBe(id)
    expect(outcome.line.startsWith(`[hermes:api GET /api/status requestId=${id}] `)).toBe(true)
    expect(outcome.line).not.toContain('requestId=none')
  } finally {
    await close(server)
  }
})
