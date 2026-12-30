/**
 * The Electron main process's JSON transport for Hermes gateway HTTP calls
 * (fetchJson / fetchPublicJson), plus the failure-line formatter.
 *
 * Extracted from main.ts so node tests can drive the REAL transport (a hanging
 * gateway, a timeout, the desktop failure line) without importing Electron.
 *
 * I9 (plan Rev 38 5 I9): every request carries `X-Hermes-Request-Id` (the
 * caller's id, else the ambient id of the IPC call being served, else a fresh
 * `dt-...`) and the timeout line prints the same id, so a desktop timeout joins
 * the gateway's `stall-dx http id=...` line by id.
 */
import crypto from 'node:crypto'
import http from 'node:http'
import https from 'node:https'

import { htmlResponseError, httpStatusError, jsonAgentFor, withRetry } from './api-transport'
import { DEFAULT_FETCH_TIMEOUT_MS, resolveTimeoutMs } from './hardening'
import { nativeGatewayHttpHeaders } from './local-gateway'
import { requestIdHeader, resolveRequestId, timeoutMessage } from './request-id'

interface GatewayJsonFetchDeps {
  /** HERMES_HOME the native gateway descriptor headers are read against. */
  hermesHome: string
  /** Configured remote-gateway headers for a URL (main.ts's header rules). */
  headersForRemoteRequest: (url: string) => Record<string, string>
}

function createGatewayJsonFetch({ hermesHome, headersForRemoteRequest }: GatewayJsonFetchDeps) {
  // Assemble a single-file multipart/form-data body (FastAPI `UploadFile`
  // endpoints, e.g. kanban attachments). Hand-rolled because node's http has no
  // FormData and the payload is one file — a dependency would be overkill.
  function multipartBody(upload) {
    const boundary = `----hermes-${crypto.randomBytes(12).toString('hex')}`
    const filename = String(upload.filename || 'file').replace(/["\r\n]/g, '_')

    const body = Buffer.concat([
      Buffer.from(
        `--${boundary}\r\n` +
          `Content-Disposition: form-data; name="file"; filename="${filename}"\r\n` +
          `Content-Type: ${upload.contentType || 'application/octet-stream'}\r\n\r\n`
      ),
      Buffer.from(upload.bytes),
      Buffer.from(`\r\n--${boundary}--\r\n`)
    ])

    return { body, contentType: `multipart/form-data; boundary=${boundary}` }
  }

  function fetchJson(url, token, options: any = {}) {
    // I9: one correlation id per logical request. Retry attempts share it, so every gateway
    // arrival line joins the one desktop failure line. The renderer's id rides in options.
    const requestId = resolveRequestId(options.requestId)

    // Retry policy lives in api-transport.ts: idempotent verbs retry on any
    // transient transport error; POST/PUT/DELETE only when the request provably
    // never reached the server (see shouldRetryRequest) — never double-submit.
    return withRetry(
      async (requestState: any) => {
        // Mint inside each retry: a grant authorizes exactly one HTTP request.
        const nativeHeaders = options.gatewayDescriptor
          ? await nativeGatewayHttpHeaders(options.gatewayDescriptor, url, hermesHome, options.method || 'GET', options.upload ? undefined : options.body)
          : null

        return new Promise((resolve, reject) => {
          const { body, contentType } = options.upload
            ? multipartBody(options.upload)
            : {
                body: options.body === undefined ? undefined : Buffer.from(JSON.stringify(options.body)),
                contentType: 'application/json'
              }

          const parsed = new URL(url)
          const client = parsed.protocol === 'https:' ? https : http
          const agent = jsonAgentFor(parsed.protocol)
          const timeoutMs = resolveTimeoutMs(options.timeoutMs, DEFAULT_FETCH_TIMEOUT_MS)

          if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
            reject(new Error(`Unsupported Hermes backend URL protocol: ${parsed.protocol}`))

            return
          }

          const req = client.request(
            parsed,
            {
              agent,
              method: options.method || 'GET',
              headers: {
                ...headersForRemoteRequest(url),
                ...(options.headers || {}),
                'Content-Type': contentType,
                ...requestIdHeader(requestId),
                ...(nativeHeaders || { 'X-Hermes-Session-Token': token }),
                // RFC 8252 native flow authenticates the gated gateway with a bearer
                // token instead of the loopback session-token header. When
                // ``options.bearer`` is set we send Authorization: Bearer <token>;
                // the gateway's OAuth gate verifies it via the provider stack with
                // no cookie involved.
                ...(options.bearer ? { Authorization: `Bearer ${options.bearer}` } : {}),
                ...(body ? { 'Content-Length': String(body.length) } : {})
              }
            },
            res => {
              const chunks = []
              res.on('error', reject)
              res.on('data', chunk => chunks.push(chunk))
              res.on('end', () => {
                const text = Buffer.concat(chunks).toString('utf8')

                if ((res.statusCode || 500) >= 400) {
                  reject(httpStatusError(res.statusCode, text, res.statusMessage))

                  return
                }

                // http.request never follows redirects, so any 3xx -- with an HTML
                // login page, an empty body, whatever -- is the request bouncing
                // off a proxy or a scheme/slash mismatch, never JSON.
                if (res.statusCode >= 300) {
                  reject(htmlResponseError(url, res.statusCode, res.headers.location))

                  return
                }

                if (!text) {
                  resolve(null)

                  return
                }

                // A 2xx response whose body is HTML means the request fell through
                // to the SPA index.html (e.g. an unregistered /api path). JSON.parse
                // would throw an opaque `Unexpected token '<'` here, so surface a
                // clear diagnostic with the offending URL instead.
                const looksHtml = /^\s*<(?:!doctype|html)/i.test(text)
                const contentType = String(res.headers['content-type'] || '')

                if (looksHtml || contentType.includes('text/html')) {
                  reject(htmlResponseError(url, res.statusCode))

                  return
                }

                try {
                  resolve(JSON.parse(text))
                } catch {
                  reject(new Error(`Invalid JSON from ${url} (status ${res.statusCode}): ${text.slice(0, 200)}`))
                }
              })
            }
          )

          req.on('error', reject)
          req.setTimeout(timeoutMs, () => {
            req.destroy(new Error(timeoutMessage(timeoutMs, requestId)))
          })

          // From here the request goes on the wire: a later transport error can no
          // longer prove the server didn't process it, so non-idempotent verbs must
          // not be retried past this point.
          requestState.bodySent = true

          if (body) {
            req.write(body)
          }

          req.end()
        })
      },
      { method: options.method || 'GET' }
    )
  }

  function fetchPublicJson(url, options: any = {}) {
    // Credential-free JSON GET/POST for public gateway endpoints
    // (``/api/status``, ``/api/auth/providers``). Unlike ``fetchJson`` it sends
    // NO ``X-Hermes-Session-Token`` header — used by the auth-mode probe before
    // any credentials exist, and any time we must not leak a token to an
    // endpoint that doesn't need one.
    // I9: every request carries a correlation id (options.requestId wins, else a fresh one).
    const requestId = resolveRequestId(options.requestId)

    return withRetry(
      (requestState: any) =>
        new Promise((resolve, reject) => {
          const body = options.body === undefined ? undefined : Buffer.from(JSON.stringify(options.body))
          let parsed

          try {
            parsed = new URL(url)
          } catch (error) {
            reject(new Error(`Invalid URL: ${error.message}`))

            return
          }

          const client = parsed.protocol === 'https:' ? https : http
          const agent = jsonAgentFor(parsed.protocol)
          const timeoutMs = resolveTimeoutMs(options.timeoutMs, DEFAULT_FETCH_TIMEOUT_MS)

          if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
            reject(new Error(`Unsupported Hermes backend URL protocol: ${parsed.protocol}`))

            return
          }

          const req = client.request(
            parsed,
            {
              agent,
              method: options.method || 'GET',
              headers: {
                ...headersForRemoteRequest(url),
                ...(options.headers || {}),
                'Content-Type': 'application/json',
                ...requestIdHeader(requestId),
                ...(body ? { 'Content-Length': String(body.length) } : {})
              }
            },
            res => {
              const chunks = []
              res.on('data', chunk => chunks.push(chunk))
              res.on('end', () => {
                const text = Buffer.concat(chunks).toString('utf8')

                if ((res.statusCode || 500) >= 400) {
                  reject(httpStatusError(res.statusCode, text, res.statusMessage))

                  return
                }

                if (res.statusCode >= 300) {
                  reject(htmlResponseError(url, res.statusCode, res.headers.location))

                  return
                }

                if (!text) {
                  resolve(null)

                  return
                }

                const looksHtml = /^\s*<(?:!doctype|html)/i.test(text)
                const contentType = String(res.headers['content-type'] || '')

                if (looksHtml || contentType.includes('text/html')) {
                  reject(htmlResponseError(url, res.statusCode))

                  return
                }

                try {
                  resolve(JSON.parse(text))
                } catch {
                  reject(new Error(`Invalid JSON from ${url} (status ${res.statusCode}): ${text.slice(0, 200)}`))
                }
              })
            }
          )

          req.on('error', reject)
          req.setTimeout(timeoutMs, () => {
            req.destroy(new Error(timeoutMessage(timeoutMs, requestId)))
          })

          // Past this point the request is on the wire — see fetchJson.
          requestState.bodySent = true

          if (body) {
            req.write(body)
          }

          req.end()
        }),
      { method: options.method || 'GET' }
    )
  }

  return { fetchJson, fetchPublicJson }
}

// Format an api-request failure for desktop.log. The renderer only ever sees
// the invoke rejection; the real stack lives here in main, so persist it
// before rethrowing. Clamp: paths and error detail must not bloat the log.
// I9: the id is the one the transport used (explicit request id, else the
// ambient id of this IPC call, else a fresh one) -- never a bare "none" while a
// gateway line carries a different id.
function formatApiRequestFailure(
  request: { method?: string; path?: string; requestId?: string } | null | undefined,
  error: unknown
): string {
  const method = String(request?.method ?? 'GET').toUpperCase()
  const path = String(request?.path ?? '(no path)').slice(0, 500)
  const requestId = resolveRequestId(request?.requestId)
  const detail = error instanceof Error ? (error.stack ?? error.message) : String(error)

  return `[hermes:api ${method} ${path} requestId=${requestId}] ${detail}`.slice(0, 6000)
}

export { createGatewayJsonFetch, formatApiRequestFailure }
