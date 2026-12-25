/**
 * View-model types and empty shell for stream runtime inspector layout.
 * Live values are merged from runtime APIs when available.
 */

import type { StreamRuntimeStatus } from '../../api/streamRows'

export type RuntimeHistoryTab =
  | 'runHistory'
  | 'delivery'
  | 'checkpoint'
  | 'routes'
  | 'logs'
  | 'errors'
  | 'metrics'
  | 'configuration'

export type RunHistoryRow = {
  runId: string
  startedAt: string
  duration: string
  status: 'Success' | 'Failed' | 'Held' | 'Partial' | 'Started' | 'Completed' | 'No events' | 'Unknown'
  events: number
  delivered: number
  failed: number
  /** Events a policy kept back (quarantine or block); no Destination refused them. */
  held?: number
  /** false for timeline-only run evidence: event/delivery totals were not reported by runtime metrics. */
  countsVerified?: boolean
  /** Current metrics API labels are run_complete log references, not authoritative run_id values. */
  idBasis?: 'run' | 'completion-record'
}

/**
 * Stable unique React keys for run rows. `runId` is not unique (metrics completion records can
 * repeat a run id), so a repeated id gets an occurrence suffix in list order.
 */
/**
 * Latest delivery evidence timestamp (success or failure). The scheduler tick (`last_run_at`)
 * is deliberately not an input: a poll or idle tick is not an event (F-163).
 */
export function latestEventTimestamp(
  successAt: string | null | undefined,
  errorAt: string | null | undefined,
): string | null {
  const a = successAt ?? null
  const b = errorAt ?? null
  if (!a && !b) return null
  if (!a) return b
  if (!b) return a
  const ta = Date.parse(a)
  const tb = Date.parse(b)
  if (!Number.isFinite(ta)) return b
  if (!Number.isFinite(tb)) return a
  return ta >= tb ? a : b
}

export function runHistoryRowKeys(rows: readonly Pick<RunHistoryRow, 'runId' | 'idBasis'>[]): string[] {
  const seen = new Map<string, number>()
  return rows.map((row) => {
    const base = `${row.idBasis ?? 'run'}:${row.runId}`
    const occurrence = (seen.get(base) ?? 0) + 1
    seen.set(base, occurrence)
    return occurrence === 1 ? base : `${base}#${occurrence}`
  })
}

export type RecentLogLine = {
  at: string
  level: 'INFO' | 'DEBUG' | 'WARN' | 'ERROR'
  message: string
  /** Original pipeline message when operator label differs. */
  rawMessage?: string
  errorCode?: string | null
  stage?: string
  /** IDs observed on the actual runtime timeline event, not inferred from labels. */
  runId?: string | null
  routeId?: number | null
  destinationId?: number | null
  duration: string
}

/** Newest timeline line that belongs to a run, skipping operator quarantine/replay actions. */
export function newestRunTimelineLine(lines: readonly RecentLogLine[]): RecentLogLine | null {
  for (const line of lines) {
    const stage = String(line.stage ?? '').toLowerCase()
    if (stage.startsWith('quarantine_event_') || stage.startsWith('replay_event_')) continue
    return line
  }
  return null
}

export type RouteHealthRow = {
  routeId?: number
  destinationId?: number
  destination: string
  typeLabel: string
  status: 'Healthy' | 'Degraded' | 'Error' | 'Unknown'
  deliveryPct: number
  latencyP95Ms: number
  failed1h: number
  lastError: string | null
  latencyTrend: readonly number[]
}

export type EventsOverTimeBucket = {
  bucket: string
  ingested: number
  mapped: number
  delivered: number
  failed: number
}

export type EventsBreakdownSlice = {
  key: string
  label: string
  value: number
  color: string
}

export type StreamHealthSignal = {
  label: string
  value: string
  detail?: string
  tone?: 'ok' | 'warn' | 'err' | 'neutral'
  sparkline?: readonly number[]
}

export type StreamRuntimeDetailView = {
  streamId: string
  name: string
  connectorName: string
  sourceTypeLabel: string
  pollingIntervalSec: number
  status: StreamRuntimeStatus
  lastUpdatedRelative: string
  statusSinceDisplay: string
  statusUptimeLabel: string
  events1h: number
  eventsPerMinApprox: number
  deliveryPct: number
  deliveryLabel: string
  latencyP95Ms: number
  latencyP50Ms: number
  latencyP99Label: string
  latencyTrend: readonly number[]
  lastCheckpointDisplay: string
  lastCheckpointRelative: string
  checkpointLagLabel: string
  routesTotal: number
  routesOk: number
  routesWarn: number
  routesErr: number
  eventsOverTime: readonly EventsOverTimeBucket[]
  eventsBreakdown: readonly EventsBreakdownSlice[]
  streamHealthSignals: readonly StreamHealthSignal[]
  runHistory: readonly RunHistoryRow[]
  recentLogs: readonly RecentLogLine[]
  routeHealth: readonly RouteHealthRow[]
}

const FLAT_LATENCY = [0, 0, 0, 0, 0, 0, 0] as const

/** Labels align with mergeStreamHealthSignals in runtimeHealthAdapter. */
const NEUTRAL_HEALTH_SIGNALS: readonly StreamHealthSignal[] = [
  { label: 'Source Connectivity', value: '—', tone: 'neutral' },
  { label: 'Polling', value: '—', tone: 'neutral' },
  { label: 'Rate Limit', value: '—', tone: 'neutral' },
  { label: 'Error Rate (1h)', value: '—', tone: 'neutral' },
  { label: 'Successive Failures', value: '—', tone: 'neutral' },
  { label: 'Backoff State', value: '—', tone: 'neutral' },
]

/** Empty shell before runtime API hydration. */
export function emptyStreamRuntimeDetail(streamId: string): StreamRuntimeDetailView {
  const title = /^\d+$/.test(streamId) ? `Stream ${streamId}` : streamId
  return {
    streamId,
    name: title,
    connectorName: '—',
    sourceTypeLabel: '—',
    pollingIntervalSec: 0,
    status: 'UNKNOWN',
    lastUpdatedRelative: '—',
    statusSinceDisplay: '—',
    statusUptimeLabel: '—',
    events1h: 0,
    eventsPerMinApprox: 0,
    deliveryPct: 0,
    deliveryLabel: '—',
    latencyP95Ms: 0,
    latencyP50Ms: 0,
    latencyP99Label: '—',
    latencyTrend: FLAT_LATENCY,
    lastCheckpointDisplay: '—',
    lastCheckpointRelative: '—',
    checkpointLagLabel: '—',
    routesTotal: 0,
    routesOk: 0,
    routesWarn: 0,
    routesErr: 0,
    eventsOverTime: [],
    eventsBreakdown: [],
    streamHealthSignals: NEUTRAL_HEALTH_SIGNALS,
    runHistory: [],
    recentLogs: [],
    routeHealth: [],
  }
}
