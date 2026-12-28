import { TIMEOUTS } from './types.js'

/**
 * Actual destination evidence via the native webhook collector's HTTP readback
 * (e2e/lab/collectors/webhook_collector.py, GET /messages). The collector is the
 * same receiver the destinations post to (E2E_WEBHOOK_ECHO_URL, default
 * http://127.0.0.1:18091). Each stored delivery is rendered as one JSON block
 * starting with `"path"`, so the block parsers below stay unchanged.
 *
 * A missing or unreadable receiver fails loudly; it is never treated as
 * "not delivered".
 */
export function echoReceiverUrl(): string {
  return (process.env.E2E_WEBHOOK_ECHO_URL || 'http://127.0.0.1:18091').replace(/\/+$/, '')
}

type CollectorMessage = {
  path?: string
  method?: string
  headers?: Record<string, string>
  body?: unknown
  raw_body?: string
}

export async function echoLogsTail(tail = 5000): Promise<string> {
  const url = `${echoReceiverUrl()}/messages?limit=${Math.max(1, Math.trunc(tail))}`
  let payload: { messages?: CollectorMessage[] }
  try {
    const res = await fetch(url, { signal: AbortSignal.timeout(20_000) })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    payload = (await res.json()) as { messages?: CollectorMessage[] }
  } catch (e) {
    throw new Error(
      `native webhook receiver readback not configured or unreachable at ${url}: ${e}. ` +
        'Start e2e/lab/collectors/webhook_collector.py (WEBHOOK_COLLECTOR_PORT=18091) ' +
        'or set E2E_WEBHOOK_ECHO_URL to a receiver that serves GET /messages.',
    )
  }
  if (!Array.isArray(payload.messages)) {
    throw new Error(`native webhook receiver readback at ${url} returned no messages array`)
  }
  return payload.messages
    .map((m) =>
      JSON.stringify(
        {
          path: m.path ?? '',
          method: m.method ?? '',
          headers: m.headers ?? {},
          // Raw body only, so each delivery contributes each marker once.
          body: m.raw_body ?? (typeof m.body === 'string' ? m.body : JSON.stringify(m.body ?? null)),
        },
        null,
        4,
      ),
    )
    .join('\n')
}

export function deliveredInEcho(logs: string, marker: string, pathFragment: string): boolean {
  // Require marker and path in the SAME echo request block. Never use a loose
  // cross-block fallback (marker on path A + path B text elsewhere → false PASS).
  const key = `"path": "${pathFragment}"`
  let idx = 0
  while (true) {
    const m = logs.indexOf(key, idx)
    if (m < 0) break
    const next = logs.indexOf('\n{\n    "path": ', m + key.length)
    const block = logs.slice(m, next < 0 ? undefined : next)
    if (block.includes(marker)) return true
    idx = m + key.length
  }
  return false
}

export async function waitForDelivery(
  marker: string,
  pathFragment: string,
  timeoutMs = TIMEOUTS.deliveryMs,
  pollMs = 2000,
): Promise<boolean> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    const logs = await echoLogsTail()
    if (deliveredInEcho(logs, marker, pathFragment)) return true
    await new Promise((r) => setTimeout(r, pollMs))
  }
  return false
}

export function extractEchoBlock(logs: string, marker: string, pathFragment: string): string {
  const key = `"path": "${pathFragment}"`
  let idx = 0
  while (true) {
    const m = logs.indexOf(key, idx)
    if (m < 0) break
    const next = logs.indexOf('\n{\n    "path": ', m + key.length)
    const block = logs.slice(m, next < 0 ? undefined : next)
    if (block.includes(marker)) return block
    idx = m + key.length
  }
  return ''
}

export function echoPayloadLooksPartialMasked(block: string): boolean {
  if (!block) return false
  if (block.includes('test@example.invalid') || block.includes('maskme@example.com')) return false
  return /\*{2,}|@\*|\*+@/i.test(block) || /m\*+|te\*+/i.test(block)
}

export function echoPayloadLooksFullMasked(block: string): boolean {
  if (!block) return false
  if (block.includes('test@example.invalid') || block.includes('maskme@example.com')) return false
  return /\*{4,}|\[masked\]|redacted/i.test(block)
}

export function countMarkerInEcho(logs: string, marker: string): number {
  let count = 0
  let idx = 0
  while (true) {
    const m = logs.indexOf(marker, idx)
    if (m < 0) break
    count += 1
    idx = m + marker.length
  }
  return count
}
