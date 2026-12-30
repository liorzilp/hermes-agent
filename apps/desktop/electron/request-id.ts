/**
 * I9 request correlation id for every desktop -> gateway HTTP request.
 *
 * The Electron main process sends `X-Hermes-Request-Id` on each gateway HTTP
 * request; the gateway's StallDxHttpMiddleware logs it as
 * `stall-dx http id=<id> ...`. The same id rides the desktop's own failure
 * line (`Timed out connecting to Hermes backend after Nms (requestId=<id>)`,
 * the `[hermes:api ... requestId=<id>]` log prefix), so the desktop failure
 * and the gateway arrival/outcome line join by id.
 *
 * One `hermes:api` call can fan out into several gateway HTTP requests (remote
 * profile merges, per-profile reads, all-profile aggregates). `withRequestId`
 * makes the renderer's id ambient for the whole call (AsyncLocalStorage), so
 * every request that call makes carries that one id and joins the same desktop
 * failure line.
 *
 * Observation only: the header is extra request metadata the gateway already
 * accepts and logs, and the id suffix never changes an error's meaning.
 */
import { AsyncLocalStorage } from 'node:async_hooks'

const REQUEST_ID_HEADER = 'X-Hermes-Request-Id'
const requestIdScope = new AsyncLocalStorage<string>()

/** The renderer mints `dt-...` ids (src/api/client.ts); this is the main-process twin. */
function newRequestId(): string {
  return `dt-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

function ambientRequestId(): string {
  return requestIdScope.getStore() ?? ''
}

/** The caller's id when it passed a non-empty string, else the ambient id, else a fresh one. */
function resolveRequestId(explicit?: unknown): string {
  const value = typeof explicit === 'string' ? explicit.trim() : ''

  return value || ambientRequestId() || newRequestId()
}

/** Run `fn` with `requestId` as the ambient id for every gateway request it makes. */
function withRequestId<T>(requestId: unknown, fn: () => T): T {
  return requestIdScope.run(resolveRequestId(requestId), fn)
}

/** The request header pair; spread into the request's headers object. */
function requestIdHeader(requestId: string): Record<string, string> {
  return { [REQUEST_ID_HEADER]: requestId }
}

/** The desktop timeout line text. Without an id it is byte-identical to the old message. */
function timeoutMessage(timeoutMs: number, requestId?: string): string {
  const suffix = requestId ? ` (requestId=${requestId})` : ''

  return `Timed out connecting to Hermes backend after ${timeoutMs}ms${suffix}`
}

export { newRequestId, REQUEST_ID_HEADER, requestIdHeader, resolveRequestId, timeoutMessage, withRequestId }
