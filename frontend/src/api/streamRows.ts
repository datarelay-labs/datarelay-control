import type { OperationalProblem, OperationalStreamSnapshot } from './operationalSnapshot'
import type {
  MappingUIConfigResponse,
  RecentDeliveryLogItem,
  StreamHealthResponse,
  StreamRead,
  StreamRuntimeStatsResponse,
  StreamStatsHealthBulkEntry,
} from './types/gdcApi'
import { normalizeGdcStreamSourceType } from '../utils/sourceTypePresentation'
import { deriveStreamIssuesFromSnapshot, operationalStreamSuccessRatePct, problemsForEntity, selectStreamKpi } from '../lib/operational-snapshot-selectors'
import { estimatedHourlyEventsFromEps } from '../lib/low-volume-signal'

/** Maps to Stream.status / runtime-derived operational badge. */
export type StreamRuntimeStatus = 'RUNNING' | 'DEGRADED' | 'ERROR' | 'STOPPED' | 'IDLE' | 'UNKNOWN'

/** Streams console table + selected panel row shape (API-backed; never demo-filled). */
export type StreamConsoleRow = {
  id: string
  name: string
  connectorId: number | null
  connectorName: string
  /** From connector.product_group when API provides it (M31.1). */
  connectorProductGroup?: string | null
  sourceTypeLabel: string
  status: StreamRuntimeStatus
  /** Snapshot-derived operational health; distinct from runtime lifecycle status. */
  operationalHealthStatus?: OperationalStreamSnapshot['health_status'] | null
  /**
   * Worst severity of the stream-scoped operational problems (e.g. a Source 401/429/500 that the
   * snapshot reports as a problem without changing the stream health verdict). Same evidence the
   * Dashboard uses; null/undefined when the snapshot lists no problem for this stream.
   */
  operationalProblemSeverity?: 'critical' | 'warning' | null
  /** True while the backend lifecycle is STOPPING (stop accepted, worker or run lock still active). */
  stopping?: boolean
  /** Source/auth collection failure attributed to this stream by the snapshot (F-166). */
  sourceFailure?: { code: string; httpStatus: number | null; connectorName: string | null } | null
  /** Stream enabled flag from config/snapshot; false → Disabled (not Stopped/No Data). */
  enabled?: boolean
  /** False until runtime stats/health fetch completed for this row. */
  runtimeStatsAttempted: boolean
  /** True when either stats or health API returned a body for this stream. */
  hasRuntimeApiSnapshot: boolean
  /** Processed events in the selected metrics window (bulk `events_1h` field). */
  /** Current rate as events per hour; an estimate for low-volume checks, never shown as a count (BFS F-2756). */
  events1h: number
  /** Deliveries counted in the selected time range; empty until loaded or when the range has no count. */
  windowDeliveries?: number | null
  events24h: number
  /** Window-normalized ingest rate from bulk `events_per_second`. */
  ingestEps: number
  eps1m: number | null
  eps5m: number | null
  successRate5m: number | null
  runtimeIssue: string | null
  eventsTrend: readonly number[]
  lastCheckpointDisplay: string
  lastCheckpointRelative: string
  routesTotal: number
  routesOk: number
  routesDegraded: number
  routesError: number
  deliveryPct: number
  deliveryPctKnown: boolean
  latencyP95Ms: number
  latencyTrend: readonly number[]
  lastActivityRelative: string
  lastActivityWarn?: boolean
  streamType: string
  /** Underscore stream/source type for presentation (e.g. HTTP_API_POLLING). */
  streamTypeKey: string
  pollingIntervalSec: number
  createdAt: string
  createdBy: string
  sourceMethod: 'GET' | 'POST'
  sourceUrl: string
  authType: string
  timeoutSec: number
  rateLimitLabel: string
  checkpointValue: string
  checkpointUpdatedAt: string
  checkpointLagLabel: string
  /** Snapshot-derived checkpoint staleness used by operational drill-downs. */
  checkpointBehindDelivery?: boolean
  recentErrors: ReadonlyArray<{ message: string; relativeAt: string }>
}

const flatSpark = [0, 0, 0, 0, 0, 0, 0] as const

function safeNonNegInt(n: unknown): number {
  const x = typeof n === 'number' ? n : Number(n)
  if (!Number.isFinite(x) || x < 0) return 0
  return Math.floor(x)
}

function safePercent(numer: unknown, denom: unknown): number {
  const a = safeNonNegInt(numer)
  const b = safeNonNegInt(denom)
  if (b <= 0) return 0
  const raw = (100 * a) / b
  if (!Number.isFinite(raw)) return 0
  return Math.min(100, Math.max(0, raw))
}

/** Maps backend stream_status strings to UI row/badge status; unknown → UNKNOWN (neutral elsewhere). */
/** STOPPING is a distinct backend lifecycle state: the stop is accepted but not yet confirmed (F-176). */
export function isStreamStoppingStatus(s: string | null | undefined): boolean {
  return String(s ?? '').trim().toUpperCase() === 'STOPPING'
}

export function mapBackendStreamStatus(s: string | null | undefined): StreamRuntimeStatus {
  if (s == null || String(s).trim() === '') return 'UNKNOWN'
  const u = String(s).trim().toUpperCase()
  if (u === 'RUNNING') return 'RUNNING'
  if (u === 'ERROR') return 'ERROR'
  if (u === 'RATE_LIMITED_SOURCE' || u === 'RATE_LIMITED_DESTINATION') return 'DEGRADED'
  if (u === 'PAUSED' || u === 'STOPPED' || u === 'STOPPING' || u === 'STOP_FAILED') return 'STOPPED'
  if (u === 'IDLE') return 'IDLE'
  if (u === 'UNKNOWN') return 'UNKNOWN'
  return 'UNKNOWN'
}

function formatRateLimitJson(r: Record<string, unknown> | null | undefined): string {
  if (!r || typeof r !== 'object') return '—'
  const pm = r.per_minute
  const burst = r.burst
  if (typeof pm === 'number') return `${pm}/min · burst ${typeof burst === 'number' ? burst : '—'}`
  return '—'
}

function recentErrorsFromRuntimeLogs(logs: RecentDeliveryLogItem[] | undefined): StreamConsoleRow['recentErrors'] {
  if (!logs?.length) return []
  const out: Array<{ message: string; relativeAt: string }> = []
  for (let i = logs.length - 1; i >= 0 && out.length < 5; i -= 1) {
    const log = logs[i]!
    const level = String(log.level ?? '').toUpperCase()
    const stage = String(log.stage ?? '').toLowerCase()
    if (level === 'ERROR' || stage.includes('failed') || stage.includes('failure')) {
      out.push({
        message: log.message || log.stage || 'Delivery event',
        relativeAt: log.created_at ?? '—',
      })
    }
  }
  return out
}

/** Prefer persisted stream entity fields over placeholders before runtime enrichment. */
export function mergeStreamReadIntoRow(s: StreamRead, row: StreamConsoleRow): StreamConsoleRow {
  const cfg = (s.config_json ?? {}) as Record<string, unknown>
  const methodRaw = String(cfg.http_method ?? cfg.method ?? 'GET').toUpperCase()
  const base = String(cfg.base_url ?? '').trim()
  const path = String(cfg.endpoint_path ?? cfg.endpoint ?? '').trim()
  const url = `${base}${path}`.trim()

  const polling =
    typeof s.polling_interval === 'number' && Number.isFinite(s.polling_interval)
      ? s.polling_interval
      : row.pollingIntervalSec

  const typeKey = s.source_type ?? s.stream_type ?? row.streamTypeKey
  const stLabel = String(typeKey ?? row.streamType).replace(/_/g, ' ')

  return {
    ...row,
    streamType: stLabel || row.streamType,
    streamTypeKey: normalizeGdcStreamSourceType(typeKey),
    pollingIntervalSec: polling,
    sourceMethod: methodRaw === 'POST' ? 'POST' : 'GET',
    sourceUrl: url || row.sourceUrl,
    timeoutSec:
      typeof cfg.timeout_sec === 'number' && Number.isFinite(cfg.timeout_sec) ? Number(cfg.timeout_sec) : row.timeoutSec,
    authType: cfg.auth_type != null ? String(cfg.auth_type) : row.authType,
    rateLimitLabel: formatRateLimitJson(s.rate_limit_json ?? undefined),
  }
}

/** Merge masked Source payload from mapping-ui config into display row. */
export function mergeMappingUiIntoRow(row: StreamConsoleRow, cfg: MappingUIConfigResponse): StreamConsoleRow {
  const sc = cfg.source_config ?? {}
  const methodRaw = String(sc.http_method ?? row.sourceMethod).toUpperCase()
  const base = String(sc.base_url ?? '')
  const path = String(sc.endpoint_path ?? '')
  const url = `${base}${path}`.trim()

  const sourceLabel = cfg.source_type ? cfg.source_type.replace(/_/g, ' ') : row.sourceTypeLabel

  return {
    ...row,
    sourceTypeLabel: sourceLabel,
    streamTypeKey: normalizeGdcStreamSourceType(cfg.source_type ?? row.streamTypeKey),
    sourceMethod: methodRaw === 'POST' ? 'POST' : 'GET',
    sourceUrl: url || row.sourceUrl,
    timeoutSec:
      typeof sc.timeout_sec === 'number' && Number.isFinite(sc.timeout_sec) ? Number(sc.timeout_sec) : row.timeoutSec,
    routesTotal: Math.max(row.routesTotal, cfg.routes?.length ?? 0),
  }
}

export type ConnectorRowMetadata = {
  name?: string | null
  product_group?: string | null
}

export function mergeConnectorIntoRow(
  row: StreamConsoleRow,
  connector: ConnectorRowMetadata | string | null | undefined,
): StreamConsoleRow {
  if (connector == null) return row
  if (typeof connector === 'string') {
    const n = connector.trim()
    return n ? { ...row, connectorName: n } : row
  }
  const n = (connector.name ?? '').trim()
  const pg = (connector.product_group ?? '').trim() || null
  if (!n && pg == null) return row
  return {
    ...row,
    ...(n ? { connectorName: n } : {}),
    ...(pg != null ? { connectorProductGroup: pg } : {}),
  }
}

/** @deprecated Prefer mergeConnectorIntoRow with connector metadata. */
export function mergeConnectorLabelIntoRow(row: StreamConsoleRow, connectorName: string | null | undefined): StreamConsoleRow {
  return mergeConnectorIntoRow(row, connectorName)
}

/**
 * Prefer readable remote-file and S3 checkpoint lines; other checkpoints summarize well-known keys
 * (last event, cursor, last timestamp, value) one per line, falling back to compact JSON (legacy truncation).
 */
export function formatCheckpointValueForConsole(value: Record<string, unknown> | null | undefined): string {
  if (!value || typeof value !== 'object') return '—'
  const lse = value.last_success_event
  const lseObj = lse && typeof lse === 'object' && !Array.isArray(lse) ? (lse as Record<string, unknown>) : null
  const isS3ish = Boolean(lseObj && 's3_key' in lseObj) || value.last_processed_etag != null
  const isRemoteish =
    Boolean(lseObj && ('gdc_remote_path' in lseObj || 'remote_path' in lseObj)) ||
    value.last_processed_file != null ||
    (value.last_processed_mtime != null && !isS3ish)

  if (isRemoteish && !isS3ish) {
    const fp = value.last_processed_file ?? value.last_processed_key
    const lines: string[] = []
    if (fp != null) lines.push(`last_processed_file: ${String(fp)}`)
    const mt = value.last_processed_mtime ?? value.last_processed_last_modified
    if (mt != null) lines.push(`last_processed_mtime: ${String(mt)}`)
    if (value.last_processed_size != null) lines.push(`last_processed_size: ${String(value.last_processed_size)}`)
    if (value.last_processed_offset != null) lines.push(`last_processed_offset: ${String(value.last_processed_offset)}`)
    if (value.last_processed_hash != null) lines.push(`last_processed_hash: ${String(value.last_processed_hash)}`)
    if (lines.length) {
      const full = JSON.stringify(value)
      const tail = full.length > 320 ? `\n… full_checkpoint_json truncated (${full.length} chars)` : `\n${full}`
      return lines.join('\n') + tail
    }
  }

  if (isS3ish && !isRemoteish) {
    const lines: string[] = []
    if (value.last_processed_key != null) lines.push(`last_processed_key: ${String(value.last_processed_key)}`)
    const lm = value.last_processed_last_modified
    if (lm != null) lines.push(`last_processed_last_modified: ${String(lm)}`)
    if (value.last_processed_etag != null) lines.push(`last_processed_etag: ${String(value.last_processed_etag)}`)
    if (lines.length) {
      const full = JSON.stringify(value)
      const tail = full.length > 320 ? `\n… full_checkpoint_json truncated (${full.length} chars)` : `\n${full}`
      return lines.join('\n') + tail
    }
  }

  const summary = genericCheckpointSummaryLines(value, lseObj)
  if (summary.length) return summary.join('\n')

  const json = JSON.stringify(value)
  return json.length > 160 ? `${json.slice(0, 160)}…` : json
}

function checkpointScalarText(v: unknown): string | null {
  if (typeof v === 'string') return v.trim() ? v : null
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  return null
}

/** Readable one-item-per-line summary of well-known generic checkpoint keys; nested objects are never printed as JSON. */
function genericCheckpointSummaryLines(
  value: Record<string, unknown>,
  lseObj: Record<string, unknown> | null,
): string[] {
  const lines: string[] = []
  if (lseObj) {
    const eventId = checkpointScalarText(lseObj.event_id)
    const ts = checkpointScalarText(lseObj.timestamp)
    if (eventId && ts) lines.push(`last event: ${eventId} @ ${ts}`)
    else if (eventId) lines.push(`last event: ${eventId}`)
    else if (ts) lines.push(`last event time: ${ts}`)
  }
  const cursor = checkpointScalarText(value.cursor)
  if (cursor) lines.push(`cursor: ${cursor}`)
  const lastTimestamp = checkpointScalarText(value.last_timestamp)
  if (lastTimestamp) lines.push(`last timestamp: ${lastTimestamp}`)
  const plainValue = checkpointScalarText(value.value)
  if (plainValue && plainValue !== cursor) lines.push(`value: ${plainValue}`)
  return lines
}

function baseRowFromStreamRead(s: StreamRead): StreamConsoleRow {
  const sid = String(s.id)
  const displayName = (s.name ?? '').trim() || `Stream ${s.id}`
  const stk = normalizeGdcStreamSourceType(s.source_type ?? s.stream_type)
  return {
    id: sid,
    name: displayName,
    connectorId: typeof s.connector_id === 'number' && Number.isFinite(s.connector_id) ? s.connector_id : null,
    connectorName: s.connector_id != null ? `Connector #${s.connector_id}` : '—',
    sourceTypeLabel: s.source_id != null ? `Source #${s.source_id}` : '—',
    status: mapBackendStreamStatus(s.status),
    operationalHealthStatus: null,
    operationalProblemSeverity: null,
    sourceFailure: null,
    enabled: s.enabled == null ? undefined : Boolean(s.enabled),
    runtimeStatsAttempted: false,
    hasRuntimeApiSnapshot: false,
    events1h: 0,
    events24h: 0,
    ingestEps: 0,
    eps1m: null,
    eps5m: null,
    successRate5m: null,
    runtimeIssue: null,
    eventsTrend: flatSpark,
    lastCheckpointDisplay: '—',
    lastCheckpointRelative: '—',
    routesTotal: 0,
    routesOk: 0,
    routesDegraded: 0,
    routesError: 0,
    deliveryPct: 0,
    deliveryPctKnown: false,
    latencyP95Ms: 0,
    latencyTrend: flatSpark,
    lastActivityRelative: '—',
    streamType: stk.replace(/_/g, ' '),
    streamTypeKey: stk,
    pollingIntervalSec: 60,
    createdAt: s.created_at ?? '—',
    createdBy: '—',
    sourceMethod: 'GET',
    sourceUrl: '—',
    authType: '—',
    timeoutSec: 30,
    rateLimitLabel: '—',
    checkpointValue: '—',
    checkpointUpdatedAt: '—',
    checkpointLagLabel: '—',
    checkpointBehindDelivery: false,
    recentErrors: [],
  }
}

function safeEps(n: unknown): number {
  const x = typeof n === 'number' ? n : Number(n)
  if (!Number.isFinite(x) || x < 0) return 0
  return x
}

function ingestTrendFromEps(eps5m: number | null, eps1m: number | null, ingestEps: number): readonly number[] {
  if (eps5m != null && eps1m != null && Number.isFinite(eps5m) && Number.isFinite(eps1m)) {
    const points = 7
    const out: number[] = []
    for (let i = 0; i < points; i += 1) {
      const t = i / Math.max(points - 1, 1)
      out.push(eps5m + (eps1m - eps5m) * t)
    }
    return out
  }
  if (ingestEps > 0) return [ingestEps]
  return flatSpark
}

export function enrichStreamRowFromOperationalSnapshot(
  base: StreamConsoleRow,
  snapshot: OperationalStreamSnapshot,
  problems: readonly OperationalProblem[] = [],
): StreamConsoleRow {
  const kpi = selectStreamKpi(snapshot, problems)
  const eps1m = kpi.eps1m ?? 0
  const eps5m = kpi.eps5m ?? 0
  const ingestEps = eps1m > 0 ? eps1m : eps5m > 0 ? eps5m : base.ingestEps
  const successRate5m = kpi.successRatePct
  const issues = deriveStreamIssuesFromSnapshot(snapshot, problems)
  const streamProblems = problemsForEntity(problems, 'stream', snapshot.stream_id)
  const operationalProblemSeverity: 'critical' | 'warning' | null = streamProblems.some((p) => p.severity === 'critical')
    ? 'critical'
    : streamProblems.length > 0
      ? 'warning'
      : null
  const sourceProblem = streamProblems.find(
    (p) =>
      p.error_code === 'SOURCE_AUTH_FAILED' ||
      p.error_code === 'SOURCE_FETCH_FAILED' ||
      p.error_code === 'SOURCE_POSTS_REJECTED',
  )
  const checkpointLagSeconds = snapshot.checkpoint_lag_seconds
  // Mirror backend should_flag_checkpoint_stale exactly: an enabled stream is stale when
  // it is actively delivering, lag is at least one hour, a successful delivery exists, and
  // the checkpoint is either missing entirely or older than the latest successful delivery.
  const activeDelivery = eps1m > 0 || eps5m > 0
  const checkpointBehindDelivery =
    activeDelivery &&
    checkpointLagSeconds != null &&
    checkpointLagSeconds >= 3600 &&
    snapshot.last_success_at != null &&
    (snapshot.checkpoint_updated_at == null ||
      Date.parse(snapshot.checkpoint_updated_at) < Date.parse(snapshot.last_success_at))
  const checkpointLagLabel = checkpointBehindDelivery ? `behind delivery · ${checkpointLagSeconds}s` : base.checkpointLagLabel

  return {
    ...base,
    name: (snapshot.stream_name ?? '').trim() || base.name,
    status: kpi.runtimeStatus,
    operationalHealthStatus: snapshot.health_status,
    operationalProblemSeverity,
    stopping: String(snapshot.status ?? '').trim().toUpperCase() === 'STOPPING',
    sourceFailure: sourceProblem
      ? {
          code: String(sourceProblem.error_code),
          httpStatus: typeof sourceProblem.http_status === 'number' ? sourceProblem.http_status : null,
          connectorName: sourceProblem.connector_name?.trim() || null,
        }
      : null,
    enabled: kpi.enabled,
    runtimeStatsAttempted: true,
    hasRuntimeApiSnapshot: true,
    eps1m: eps1m > 0 ? eps1m : base.eps1m,
    eps5m: eps5m > 0 ? eps5m : base.eps5m,
    successRate5m,
    ingestEps: ingestEps > 0 ? ingestEps : base.ingestEps,
    events1h: ingestEps > 0 ? estimatedHourlyEventsFromEps(eps1m, eps5m) : base.events1h,
    eventsTrend: ingestTrendFromEps(eps5m, eps1m, ingestEps),
    deliveryPct: successRate5m ?? base.deliveryPct,
    deliveryPctKnown:
      operationalStreamSuccessRatePct({
        eps_1m: eps1m,
        eps_5m: eps5m,
        success_rate_5m: successRate5m,
      }) != null,
    routesTotal: Math.max(base.routesTotal, kpi.routeCount),
    routesOk: kpi.healthyRouteCount,
    routesDegraded: Math.max(0, kpi.routeCount - kpi.healthyRouteCount - kpi.failedRouteCount),
    routesError: kpi.failedRouteCount,
    runtimeIssue: issues[0] ?? null,
    checkpointLagLabel,
    checkpointBehindDelivery,
    ...(snapshot.checkpoint_updated_at ? { checkpointUpdatedAt: snapshot.checkpoint_updated_at } : {}),
    ...(kpi.lastSuccessAt
      ? {
          lastActivityRelative: kpi.lastSuccessAt,
          lastActivityWarn: Boolean(kpi.lastErrorAt && !kpi.lastSuccessAt),
        }
      : kpi.lastErrorAt
        ? { lastActivityRelative: kpi.lastErrorAt, lastActivityWarn: true }
        : {}),
    recentErrors: kpi.lastErrorMessage
      ? [{ message: kpi.lastErrorMessage, relativeAt: kpi.lastErrorAt ?? '—' }]
      : base.recentErrors,
  }
}

export function mergeOperationalSnapshotIntoRow(
  row: StreamConsoleRow,
  snapshot: OperationalStreamSnapshot | null | undefined,
  problems: readonly OperationalProblem[] = [],
): StreamConsoleRow {
  if (!snapshot) return row
  return enrichStreamRowFromOperationalSnapshot(row, snapshot, problems)
}

export function enrichStreamRowWithRuntime(
  base: StreamConsoleRow,
  stats: StreamRuntimeStatsResponse | null,
  health: StreamHealthResponse | null,
  bulk?: StreamStatsHealthBulkEntry | null,
): StreamConsoleRow {
  let row: StreamConsoleRow = {
    ...base,
    runtimeStatsAttempted: true,
    hasRuntimeApiSnapshot: Boolean(stats ?? health ?? bulk),
  }

  if (bulk) {
    const eventsWindow = safeNonNegInt(bulk.events_1h)
    const ingestEps = safeEps(bulk.events_per_second)
    row = {
      ...row,
      events1h: eventsWindow > 0 ? eventsWindow : row.events1h,
      events24h: safeNonNegInt(bulk.events_24h),
      ingestEps,
      runtimeIssue: bulk.issue?.trim() ? bulk.issue.trim() : null,
      eventsTrend: ingestTrendFromEps(row.eps5m, row.eps1m, ingestEps),
      ...(bulk.last_event_at ? { lastActivityRelative: bulk.last_event_at } : {}),
    }
  }

  if (stats) {
    const sum = stats.summary
    const sendSuccess = safeNonNegInt(sum?.route_send_success)
    const sendFailed = safeNonNegInt(sum?.route_send_failed)
    const retrySuccess = safeNonNegInt(sum?.route_retry_success)
    const retryFailed = safeNonNegInt(sum?.route_retry_failed)
    const attempted = sendSuccess + sendFailed + retrySuccess + retryFailed
    const delivered = sendSuccess + retrySuccess
    const deliveryPct = safePercent(delivered, attempted)
    const eventsFromStats = safeNonNegInt(sum?.processed_events)
    const events1h = bulk ? row.events1h : eventsFromStats
    row = {
      ...row,
      events1h,
      eventsTrend: ingestTrendFromEps(row.eps5m, row.eps1m, row.ingestEps),
      deliveryPct,
      deliveryPctKnown: attempted > 0,
      status: mapBackendStreamStatus(stats.stream_status),
      latencyP95Ms: 0,
      latencyTrend: [...flatSpark],
    }

    const ls = stats.last_seen
    if (ls) {
      const ts = ls.success_at ?? ls.failure_at ?? ls.rate_limited_at
      if (ts) {
        row.lastActivityRelative = ts
        row.lastActivityWarn = Boolean(ls.failure_at && !ls.success_at)
      }
    }

    if (stats.checkpoint) {
      const rawVal = (stats.checkpoint.value ?? {}) as Record<string, unknown>
      row.checkpointValue = formatCheckpointValueForConsole(rawVal)
      row.lastCheckpointDisplay = String(stats.checkpoint.type ?? 'checkpoint')
      row.lastCheckpointRelative = 'stored'
      row.checkpointLagLabel = 'see Runtime inspector'
    }

    const logErrors = recentErrorsFromRuntimeLogs(stats.recent_logs ?? [])
    if (logErrors.length) row = { ...row, recentErrors: logErrors }

    if (stats.routes?.length) {
      row.routesTotal = Math.max(row.routesTotal, stats.routes.length)
      let ok = 0
      let deg = 0
      let err = 0
      for (const r of stats.routes) {
        const failed = safeNonNegInt(r.counts?.route_send_failed) + safeNonNegInt(r.counts?.route_retry_failed)
        const okish = safeNonNegInt(r.counts?.route_send_success) + safeNonNegInt(r.counts?.route_retry_success)
        if (failed === 0 && okish > 0) ok += 1
        else if (failed > 0) err += 1
        else deg += 1
      }
      row.routesOk = ok
      row.routesDegraded = deg
      row.routesError = err
    }
  }

  if (health?.summary) {
    const h = health.summary
    const ht = safeNonNegInt(h.total_routes)
    row.routesTotal = ht > 0 ? Math.max(row.routesTotal, ht) : row.routesTotal
    row.routesOk = safeNonNegInt(h.healthy_routes)
    row.routesDegraded = safeNonNegInt(h.degraded_routes)
    row.routesError = safeNonNegInt(h.unhealthy_routes)
    if (health.stream_status) row.status = mapBackendStreamStatus(health.stream_status)
  }

  return row
}

export function streamReadToConsoleRow(s: StreamRead): StreamConsoleRow {
  return mergeStreamReadIntoRow(s, baseRowFromStreamRead(s))
}
