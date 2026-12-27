import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { fetchDestinationById, testDestination, type DestinationListItem, type DestinationRead } from '../../api/gdcDestinations'
import { fetchRouteFailuresAnalytics, fetchDeliveryOutcomesByDestination } from '../../api/gdcRuntimeAnalytics'
import { fetchDestinationHealthList } from '../../api/gdcRuntimeHealth'
import { searchRuntimeDeliveryLogs } from '../../api/gdcRuntime'
import {
  getOperationalSnapshot,
  type OperationalDestinationSnapshot,
  type OperationalRouteSnapshot,
  type OperationalSnapshotResponse,
} from '../../api/operationalSnapshot'
import type {
  DestinationDeliveryOutcomeRow,
  DestinationHealthRow,
  RouteFailuresAnalyticsResponse,
  RuntimeLogSearchItem,
} from '../../api/types/gdcApi'
import { formatApiErrorMessage } from '../../lib/api-error-message'
import { isRequestAborted } from '../../lib/request-abort'
import {
  computeDestinationCurrentEps,
  computeDestinationSuccessRate,
  connectedStreamIdsFromRoutes,
  failureCountFromAnalytics,
  mapLogToDeliveryActivity,
  mapLogToRecentFailure,
  resolveDestinationUiHealth,
  routeMetricsFromSnapshot,
  type DestinationUiHealth,
} from './destination-runtime-metrics'
import { DESTINATION_NOT_FOUND_MESSAGE, type DestinationHealthState } from './destination-detail-model'

const RUNTIME_WINDOW = '24h' as const

export type DestinationRecentLogsState = 'pending' | 'verified' | 'unavailable'

export type DestinationDetailRuntimeBundle = {
  destination: DestinationRead | null
  listRow: DestinationListItem | null
  uiHealth: DestinationUiHealth
  healthState: DestinationHealthState
  /** Observation time of the snapshot supplying the Route status and EPS. */
  snapshotUpdatedAt: string | null
  connectedStreams: { streamId: number; streamName: string }[]
  connectedRoutes: {
    routeId: string
    routeName: string
    streamId: number
    streamName: string
    deliveryMode: string
    status: 'ACTIVE' | 'PAUSED' | 'ERROR' | 'IDLE' | 'DEGRADED'
    turnedOffByFailurePolicy?: boolean
    epsAvg: number
    successRate5m: number | null
  }[]
  successRatePct: number | null
  currentEps: number | null
  failed24h: number | null
  avgLatencyMs: number | null
  /** Latest successful delivery. */
  lastDeliveryAt: string | null
  /** Latest delivery attempt, successful or not. */
  lastActivityAt: string | null
  lastErrorMessage: string | null
  recentActivity: ReturnType<typeof mapLogToDeliveryActivity>[]
  recentFailures: ReturnType<typeof mapLogToRecentFailure>[]
  /** A settled API search is not equivalent to an empty result from a failed API. */
  recentLogsState: DestinationRecentLogsState
  healthRow: DestinationHealthRow | null
  failuresAnalytics: RouteFailuresAnalyticsResponse | null
  loading: boolean
  runtimeLoading: boolean
  error: string | null
  refresh: () => Promise<void>
  runConnectivityTest: () => Promise<{ success: boolean; message: string }>
  testBusy: boolean
}

function healthStateFromUi(ui: DestinationUiHealth): DestinationHealthState {
  if (ui === 'Healthy') return 'HEALTHY'
  if (ui === 'Warning' || ui === 'Idle') return 'DEGRADED'
  if (ui === 'Critical') return 'ERROR'
  return 'DEGRADED'
}

function lastActivityIso(
  successAt: string | null | undefined,
  errorAt: string | null | undefined,
): string | null {
  if (!successAt && !errorAt) return null
  if (!successAt) return errorAt ?? null
  if (!errorAt) return successAt
  return Date.parse(successAt) >= Date.parse(errorAt) ? successAt : errorAt
}

function listRowFromSnapshot(
  detail: DestinationRead,
  scopedRoutes: OperationalRouteSnapshot[],
): DestinationListItem {
  return {
    ...detail,
    streams_using_count: new Set(scopedRoutes.map((r) => r.stream_id)).size,
    routes: scopedRoutes.map((r) => ({
      route_id: r.route_id,
      stream_id: r.stream_id,
      stream_name: r.stream_name?.trim() || `Stream #${r.stream_id}`,
      route_enabled: r.enabled,
      route_status: r.health_status,
    })),
  }
}

export function useDestinationDetailData(destinationId: number | null): DestinationDetailRuntimeBundle {
  const [destination, setDestination] = useState<DestinationRead | null>(null)
  const [listRow, setListRow] = useState<DestinationListItem | null>(null)
  const [snapshotDest, setSnapshotDest] = useState<OperationalDestinationSnapshot | null>(null)
  const [healthRow, setHealthRow] = useState<DestinationHealthRow | null>(null)
  const [outcomeRow, setOutcomeRow] = useState<DestinationDeliveryOutcomeRow | null>(null)
  const [failuresAnalytics, setFailuresAnalytics] = useState<RouteFailuresAnalyticsResponse | null>(null)
  const [snapshotRoutes, setSnapshotRoutes] = useState<OperationalSnapshotResponse['routes']>([])
  const [snapshotUpdatedAt, setSnapshotUpdatedAt] = useState<string | null>(null)
  const [recentLogs, setRecentLogs] = useState<RuntimeLogSearchItem[]>([])
  const [recentLogsState, setRecentLogsState] = useState<DestinationRecentLogsState>('pending')
  const [loading, setLoading] = useState(true)
  const [runtimeLoading, setRuntimeLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [testBusy, setTestBusy] = useState(false)
  const loadGenRef = useRef(0)
  const loadAbortRef = useRef<AbortController | null>(null)

  const load = useCallback(async () => {
    if (destinationId == null) {
      loadGenRef.current += 1
      loadAbortRef.current?.abort()
      setLoading(false)
      setRuntimeLoading(false)
      setError('Invalid destination id.')
      return
    }
    const gen = ++loadGenRef.current
    loadAbortRef.current?.abort()
    const abort = new AbortController()
    loadAbortRef.current = abort
    setLoading(true)
    setRuntimeLoading(true)
    setRecentLogsState('pending')
    setSnapshotUpdatedAt(null)
    setError(null)
    try {
      const detail = await fetchDestinationById(destinationId)
      if (gen !== loadGenRef.current || abort.signal.aborted) return
      if (detail == null) {
        setError(DESTINATION_NOT_FOUND_MESSAGE)
        setDestination(null)
        setListRow(null)
        return
      }
      setDestination(detail)
      setListRow({
        ...detail,
        streams_using_count: 0,
        routes: [],
      })
      setLoading(false)

      // Snapshot-first core + selective historical analytics.
      // Route-health is NOT needed for overview/routes EPS/status (snapshot-owned);
      // Health tab loads 24h route-health on demand.
      const [snapshot, healthList, failures, outcomes, logs] = await Promise.allSettled([
        getOperationalSnapshot(),
        fetchDestinationHealthList({ destination_id: destinationId, window: RUNTIME_WINDOW }),
        fetchRouteFailuresAnalytics({ destination_id: destinationId, window: RUNTIME_WINDOW }),
        fetchDeliveryOutcomesByDestination({ window: RUNTIME_WINDOW }),
        searchRuntimeDeliveryLogs({
          destination_id: destinationId,
          window: RUNTIME_WINDOW,
          limit: 20,
        }),
      ])
      if (gen !== loadGenRef.current || abort.signal.aborted) return

      const snapshotVal = snapshot.status === 'fulfilled' ? snapshot.value : null
      const healthListVal = healthList.status === 'fulfilled' ? healthList.value : null
      const failuresVal = failures.status === 'fulfilled' ? failures.value : null
      const outcomesVal = outcomes.status === 'fulfilled' ? outcomes.value : null
      const logsVal = logs.status === 'fulfilled' ? logs.value : null

      const scopedRoutes = (snapshotVal?.routes ?? []).filter((r) => r.destination_id === destinationId)
      const row = listRowFromSnapshot(detail, scopedRoutes)
      const snapDest = snapshotVal?.destinations?.find((d) => d.destination_id === destinationId) ?? null
      const hRow =
        (healthListVal?.rows ?? []).find((x) => x.destination_id === destinationId) ??
        healthListVal?.rows?.[0] ??
        null
      const oRow = (outcomesVal?.rows ?? []).find((x) => x.destination_id === destinationId) ?? null

      setListRow(row)
      setSnapshotDest(snapDest)
      setHealthRow(hRow)
      setOutcomeRow(oRow)
      setFailuresAnalytics(failuresVal)
      setSnapshotRoutes(scopedRoutes)
      setSnapshotUpdatedAt(snapshotVal?.updated_at ?? null)
      setRecentLogs(logsVal?.logs ?? [])
      setRecentLogsState(logsVal != null && Array.isArray(logsVal.logs) ? 'verified' : 'unavailable')

      if (snapshotVal == null && healthListVal == null && failuresVal == null && outcomesVal == null) {
        setError((prev) => prev ?? 'Runtime APIs unavailable for this destination.')
      }
    } catch (err) {
      if (abort.signal.aborted || gen !== loadGenRef.current) return
      if (!isRequestAborted(err)) {
        setError(formatApiErrorMessage(err, 'Failed to load destination detail.'))
        setDestination(null)
        setListRow(null)
        setSnapshotDest(null)
        setHealthRow(null)
        setOutcomeRow(null)
        setFailuresAnalytics(null)
        setSnapshotRoutes([])
        setSnapshotUpdatedAt(null)
        setRecentLogs([])
        setRecentLogsState('unavailable')
      }
    } finally {
      if (gen === loadGenRef.current) {
        setLoading(false)
        setRuntimeLoading(false)
      }
    }
  }, [destinationId])

  useEffect(() => {
    void load()
    return () => {
      loadGenRef.current += 1
      loadAbortRef.current?.abort()
    }
  }, [load])

  const runConnectivityTest = useCallback(async () => {
    if (destinationId == null) return { success: false, message: 'Invalid destination.' }
    setTestBusy(true)
    try {
      const result = await testDestination(destinationId)
      await load()
      return { success: result.success, message: result.message }
    } catch (err) {
      return {
        success: false,
        // Includes the 403 case (a role that may not run tests): readable text, no status/code prefix.
        message: formatApiErrorMessage(err, 'Connection test failed.'),
      }
    } finally {
      setTestBusy(false)
    }
  }, [destinationId, load])

  const routeNameById = useMemo(() => {
    const m = new Map<number, string>()
    for (const r of listRow?.routes ?? []) {
      m.set(r.route_id, `Route #${r.route_id}`)
    }
    return m
  }, [listRow?.routes])

  const connectedRoutes = useMemo(() => {
    return (listRow?.routes ?? []).map((r) => {
      const metrics = routeMetricsFromSnapshot(r.route_id, snapshotRoutes, undefined)
      return {
        routeId: String(r.route_id),
        routeName: `Route #${r.route_id}`,
        streamId: r.stream_id,
        streamName: r.stream_name,
        deliveryMode: metrics.deliveryMode,
        status: r.route_enabled === false ? ('PAUSED' as const) : metrics.status,
        turnedOffByFailurePolicy: snapshotRoutes.some((s) => s.route_id === r.route_id && s.turned_off_by_failure_policy === true),
        epsAvg: metrics.epsAvg,
        successRate5m: metrics.successRate5m,
      }
    })
  }, [listRow?.routes, snapshotRoutes])

  const connectedStreams = useMemo(() => {
    const byId = new Map<number, string>()
    for (const r of listRow?.routes ?? []) {
      byId.set(r.stream_id, r.stream_name)
    }
    const ids = connectedStreamIdsFromRoutes(listRow?.routes ?? [])
    return ids.map((id) => ({
      streamId: id,
      streamName: byId.get(id) ?? `Stream #${id}`,
    }))
  }, [listRow?.routes])

  const uiHealth = useMemo(
    () => resolveDestinationUiHealth(destination?.enabled ?? true, snapshotDest, healthRow),
    [destination?.enabled, snapshotDest, healthRow],
  )

  const successRatePct = useMemo(
    () => computeDestinationSuccessRate(healthRow, outcomeRow, snapshotDest),
    [healthRow, outcomeRow, snapshotDest],
  )

  const currentEps = useMemo(() => computeDestinationCurrentEps(snapshotDest), [snapshotDest])

  // Same source as the success rate, so the two figures always agree (BFS F-2743).
  const failed24h = useMemo(
    () => outcomeRow?.failure_events ?? failureCountFromAnalytics(failuresAnalytics),
    [outcomeRow, failuresAnalytics],
  )

  const recentActivity = useMemo(
    () => recentLogs.slice(0, 8).map((log) => mapLogToDeliveryActivity(log, routeNameById)),
    [recentLogs, routeNameById],
  )

  const recentFailures = useMemo(
    () =>
      recentLogs
        .filter((log) => {
          const statusRaw = String(log.status ?? '').toUpperCase()
          return statusRaw.includes('FAIL') || log.level === 'ERROR'
        })
        .slice(0, 6)
        .map((log) => mapLogToRecentFailure(log, routeNameById)),
    [recentLogs, routeNameById],
  )

  const lastDeliveryAt =
    failuresAnalytics?.last_success_at ?? healthRow?.metrics.last_success_at ?? snapshotDest?.last_success_at ?? null

  const lastActivityAt = useMemo(
    () =>
      lastActivityIso(
        lastDeliveryAt,
        failuresAnalytics?.last_failure_at ?? healthRow?.metrics.last_failure_at ?? snapshotDest?.last_error_at,
      ),
    [lastDeliveryAt, failuresAnalytics, healthRow, snapshotDest],
  )

  const lastErrorMessage = snapshotDest?.last_error_message ?? null

  const avgLatencyMs =
    failuresAnalytics?.latency_ms_avg ?? healthRow?.metrics.latency_ms_avg ?? snapshotDest?.avg_latency_ms ?? null

  return {
    destination,
    listRow,
    uiHealth,
    healthState: healthStateFromUi(uiHealth),
    snapshotUpdatedAt,
    connectedStreams,
    connectedRoutes,
    successRatePct,
    currentEps,
    failed24h,
    avgLatencyMs,
    lastDeliveryAt,
    lastActivityAt,
    lastErrorMessage,
    recentActivity,
    recentFailures,
    recentLogsState,
    healthRow,
    failuresAnalytics,
    loading,
    runtimeLoading,
    error,
    refresh: load,
    runConnectivityTest,
    testBusy,
  }
}
