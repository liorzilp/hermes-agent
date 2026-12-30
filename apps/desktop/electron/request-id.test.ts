/**
 * I9 desktop -> gateway request correlation (plan Rev 38 5 I9): every gateway HTTP request carries
 * `X-Hermes-Request-Id` and the desktop's own timeout line prints the same id, so a desktop timeout
 * joins the gateway's `stall-dx http id=...` line by id.
 */
import http from 'node:http'
import type { AddressInfo } from 'node:net'

import { afterEach, expect, test, vi } from 'vitest'

import { destroyKeepaliveAgents } from './api-transport'
import { fetchPublicText } from './dashboard-token'
import { downloadViaTokenToFile as downloadViaNativeTokenToFile } from './gateway-download-transport'
import {
  downloadViaOauthSessionToFile,
  downloadViaTokenToFile,
  type GatewayOauthDownloadRequest,
  type GatewayOauthRequestOptions
} from './gateway-file-download-transport'
import { createMediaProtocolHandler, type MediaProtocolDependencies } from './media-protocol'
import { newRequestId, REQUEST_ID_HEADER, requestIdHeader, resolveRequestId, timeoutMessage, withRequestId } from './request-id'

const CONTEXT = { suggested: 'file.bin', fallbackName: 'file.bin' }

afterEach(() => destroyKeepaliveAgents())

async function hangingServer(): Promise<{ server: http.Server; url: string; headers: http.IncomingHttpHeaders[] }> {
  const headers: http.IncomingHttpHeaders[] = []

  const server = http.createServer((req, _res) => {
    headers.push(req.headers) // never answer: the desktop client's timeout is what fires
  })

  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address() as AddressInfo

  return { server, url: `http://127.0.0.1:${port}/api/status`, headers }
}

async function close(server: http.Server): Promise<void> {
  server.closeAllConnections()
  await new Promise<void>(resolve => server.close(() => resolve()))
}

function requestIdFrom(message: string): string {
  const match = /\(requestId=([^)]+)\)/.exec(message)

  return match ? match[1] : ''
}

test('resolveRequestId keeps the renderer id and mints a fresh dt- id when none was passed', () => {
  expect(resolveRequestId('dt-renderer-1')).toBe('dt-renderer-1')
  expect(resolveRequestId('  dt-trim-me  ')).toBe('dt-trim-me')
  expect(resolveRequestId(undefined)).toMatch(/^dt-[a-z0-9]+-[a-z0-9]{8}$/)
  expect(resolveRequestId('')).toMatch(/^dt-[a-z0-9]+-[a-z0-9]{8}$/)
  expect(newRequestId()).not.toBe(newRequestId())
})

test('timeoutMessage keeps the legacy text without an id and appends the id with one', () => {
  expect(timeoutMessage(2000)).toBe('Timed out connecting to Hermes backend after 2000ms')
  expect(timeoutMessage(2000, 'dt-x')).toBe('Timed out connecting to Hermes backend after 2000ms (requestId=dt-x)')
  expect(requestIdHeader('dt-x')).toEqual({ [REQUEST_ID_HEADER]: 'dt-x' })
})

test('withRequestId makes the renderer id ambient for every request an async call fans out into', async () => {
  const seen = await withRequestId('dt-renderer-9', async () => {
    await Promise.resolve()
    const first = resolveRequestId()
    await new Promise(resolve => setTimeout(resolve, 5))

    return [first, resolveRequestId(), withRequestId(undefined, () => resolveRequestId())]
  })

  expect(seen).toEqual(['dt-renderer-9', 'dt-renderer-9', 'dt-renderer-9'])
  expect(resolveRequestId('dt-explicit')).toBe('dt-explicit')
  expect(resolveRequestId()).toMatch(/^dt-/) // outside a scope: a fresh id per request
})

test('dashboard-token fetchPublicText sends the header and prints the same id in its timeout line', async () => {
  const { server, url, headers } = await hangingServer()

  try {
    const error = await fetchPublicText(url, { timeoutMs: 120 }).then(
      () => null,
      (reason: Error) => reason
    )

    const id = requestIdFrom(error?.message ?? '')
    expect(id).toMatch(/^dt-/)
    expect(error?.message).toContain('Timed out connecting to Hermes backend after 120ms (requestId=')
    expect(headers[0]['x-hermes-request-id']).toBe(id)
  } finally {
    await close(server)
  }
})

test('dashboard-token fetchPublicText sends an explicit requestId unchanged', async () => {
  const { server, url, headers } = await hangingServer()

  try {
    await expect(fetchPublicText(url, { timeoutMs: 100, requestId: 'dt-renderer-7' })).rejects.toThrow(
      '(requestId=dt-renderer-7)'
    )
    expect(headers[0]['x-hermes-request-id']).toBe('dt-renderer-7')
  } finally {
    await close(server)
  }
})

test('dashboard-token fetchPublicText prints the id when headers arrive but the body stalls', async () => {
  const headers: http.IncomingHttpHeaders[] = []

  const server = http.createServer((req, res) => {
    headers.push(req.headers)
    res.writeHead(200, { 'content-type': 'text/html' })
    res.write('<!doctype html><script>window.__HERMES') // partial body, then nothing
  })

  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address() as AddressInfo

  try {
    const error = await fetchPublicText(`http://127.0.0.1:${port}/`, { timeoutMs: 120 }).then(
      () => null,
      (reason: Error) => reason
    )

    const id = requestIdFrom(error?.message ?? '')

    expect(id).toMatch(/^dt-/)
    expect(error?.message).toContain('Timed out connecting to Hermes backend after 120ms (requestId=')
    expect(headers[0]['x-hermes-request-id']).toBe(id)
  } finally {
    await close(server)
  }
})

test('gateway file download (token transport) sends the header and prints the id on timeout', async () => {
  const { server, url, headers } = await hangingServer()

  try {
    const error = await downloadViaTokenToFile(url, 'tok', CONTEXT, {
      showSaveDialog: async () => ({ canceled: true })
    }, {
      timeoutMs: 120
    }).then(
      () => null,
      (reason: Error) => reason
    )

    expect(error?.message).toMatch(/Timed out connecting to Hermes backend after 120ms \(requestId=dt-/)
    expect(headers[0]['x-hermes-request-id']).toBe(requestIdFrom(error?.message ?? ''))
  } finally {
    await close(server)
  }
})

test('gateway native download transport sends the header and its timeout line carries the same id', async () => {
  const { server, url, headers } = await hangingServer()

  try {
    const error = await downloadViaNativeTokenToFile(url, 'tok', CONTEXT, async () => ({ saved: true }), {
      timeoutMs: 120
    }).then(
      () => null,
      (reason: Error) => reason
    )

    expect(error?.message).toMatch(/Timed out connecting to Hermes backend after 120ms \(requestId=dt-/)
    expect(headers[0]['x-hermes-request-id']).toBe(requestIdFrom(error?.message ?? ''))
  } finally {
    await close(server)
  }
})

test('gateway file download (OAuth cookie transport) passes the id header and prints it on timeout', async () => {
  const captured: GatewayOauthRequestOptions<object>[] = []

  const error = await downloadViaOauthSessionToFile(
    'http://127.0.0.1:9/api/fs/download?path=x',
    CONTEXT,
    {
      showSaveDialog: async () => ({ canceled: true }),
      getSession: () => ({}),
      request: options => {
        captured.push(options)

        return {
          on: () => undefined,
          abort: () => undefined,
          end: () => undefined
        } as unknown as GatewayOauthDownloadRequest
      }
    },
    { timeoutMs: 60 }
  ).then(
    () => null,
    (reason: Error) => reason
  )

  const id = requestIdFrom(error?.message ?? '')
  expect(id).toMatch(/^dt-/)
  expect(captured[0].headers).toEqual({ [REQUEST_ID_HEADER]: id })
})

test('media protocol remote fetch carries a request id header', async () => {
  const seen: string[] = []

  const deps: MediaProtocolDependencies = {
    ensureRemoteBearer: vi.fn(async () => null),
    fetchLocal: vi.fn(async () => new Response('local', { status: 206 })),
    fetchRemote: vi.fn(async (_url: string, headers: Headers) => {
      seen.push(headers.get(REQUEST_ID_HEADER) ?? '')

      return new Response('remote', { status: 206 })
    }),
    fetchRemoteWithCookies: vi.fn(async () => new Response('cookie', { status: 206 })),
    resolveLocalFile: vi.fn(async (filePath: string) => filePath),
    resolveRemoteConnection: vi.fn(async () => ({
      authMode: 'token' as const,
      baseUrl: 'https://gateway.test',
      mode: 'remote' as const,
      token: 'secret'
    }))
  }

  const response = await createMediaProtocolHandler(deps)({
    headers: new Headers(),
    method: 'GET',
    url: `hermes-media://remote/${encodeURIComponent('/tmp/clip.mp4')}`
  })

  expect(response.status).toBe(206)
  expect(seen[0]).toMatch(/^dt-/)
})
