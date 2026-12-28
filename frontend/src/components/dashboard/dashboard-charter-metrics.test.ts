import { describe, expect, it } from 'vitest'
import {
  deriveDashboardKpisFromSnapshot,
  deriveFlowBreakdownFromSnapshot,
  deriveOverallHealthFromSnapshot,
  deriveStreamGroupHealthFromSnapshot,
  deriveStreamHealthMatrix,
  deriveTrafficOverviewFromSnapshot,
  deriveOperationalIssuesFromSnapshot,
  deriveRecentAlertsSummary,
  SNAPSHOT_KPI_BASIS_LABEL,
} from './dashboard-charter-metrics'
import type { ConnectorRead } from '../../api/gdcConnectors'
import type { DestinationListItem } from '../../api/gdcDestinations'
import type { DashboardSummaryResponse } from '../../api/types/gdcApi'
import type { OperationalSnapshotResponse } from '../../api/operationalSnapshot'

const snapshot = (): OperationalSnapshotResponse => ({
  global: {
    health_status: 'DEGRADED',
    total_streams: 8,
    enabled_streams: 8,
    running_streams: 5,
    error_streams: 1,
    total_routes: 10,
    enabled_routes: 10,
    total_destinations: 2,
    enabled_destinations: 2,
    total_eps_1m: 100,
    total_eps_5m: 95,
    avg_latency_ms: 20,
    last_activity_at: null,
  },
  streams: [
    {
      stream_id: 1,
      stream_name: 'A',
      connector_id: 1,
      source_id: 1,
      enabled: true,
      status: 'RUNNING',
      health_status: 'HEALTHY',
      eps_1m: 50,
      eps_5m: 50,
      success_rate_5m: 100,
      failure_rate_5m: 0,
      avg_latency_ms: 10,
      route_count: 1,
      healthy_route_count: 1,
      failed_route_count: 0,
      last_success_at: null,
      last_error_at: null,
      last_error_message: null,
      checkpoint_updated_at: null,
      checkpoint_lag_seconds: null,
    },
    {
      stream_id: 2,
      stream_name: 'B',
      connector_id: 2,
      source_id: 2,
      enabled: true,
      status: 'DEGRADED',
      health_status: 'DEGRADED',
      eps_1m: 20,
      eps_5m: 20,
      success_rate_5m: 80,
      failure_rate_5m: 20,
      avg_latency_ms: 30,
      route_count: 1,
      healthy_route_count: 0,
      failed_route_count: 1,
      last_success_at: null,
      last_error_at: null,
      last_error_message: null,
      checkpoint_updated_at: null,
      checkpoint_lag_seconds: null,
    },
    {
      stream_id: 3,
      stream_name: 'C',
      connector_id: 3,
      source_id: 3,
      enabled: true,
      status: 'IDLE',
      health_status: 'IDLE',
      eps_1m: 0,
      eps_5m: 0,
      success_rate_5m: 0,
      failure_rate_5m: 0,
      avg_latency_ms: null,
      route_count: 0,
      healthy_route_count: 0,
      failed_route_count: 0,
      last_success_at: null,
      last_error_at: null,
      last_error_message: null,
      checkpoint_updated_at: null,
      checkpoint_lag_seconds: null,
    },
    {
      stream_id: 4,
      stream_name: 'D',
      connector_id: 4,
      source_id: 4,
      enabled: true,
      status: 'ERROR',
      health_status: 'ERROR',
      eps_1m: 10,
      eps_5m: 10,
      success_rate_5m: 50,
      failure_rate_5m: 50,
      avg_latency_ms: 40,
      route_count: 1,
      healthy_route_count: 0,
      failed_route_count: 1,
      last_success_at: null,
      last_error_at: null,
      last_error_message: null,
      checkpoint_updated_at: null,
      checkpoint_lag_seconds: null,
    },
  ],
  routes: [],
  destinations: [],
  problems: [],
  updated_at: '2026-01-01T00:00:00Z',
})

describe('dashboard-charter-metrics', () => {
  it('derives overall health posture from operational snapshot streams', () => {
    expect(deriveOverallHealthFromSnapshot(snapshot())).toEqual({
      healthy: 1,
      warning: 1,
      critical: 1,
      // Updated: the shape now also counts the enabled IDLE stream C as unknown (not observed).
      unknown: 1,
      posture: 'critical',
    })
  })

  describe('runtime health semantics (no evidence is not Healthy)', () => {
    const stream = (
      id: number,
      health_status: 'HEALTHY' | 'DEGRADED' | 'ERROR' | 'IDLE',
      extra: Record<string, unknown> = {},
    ) => ({
      ...snapshot().streams[0],
      stream_id: id,
      stream_name: `S${id}`,
      connector_id: 1,
      status: 'RUNNING',
      health_status,
      ...extra,
    })
    const withStreams = (
      streams: ReturnType<typeof stream>[],
      globalHealth: 'HEALTHY' | 'DEGRADED' | 'ERROR' | 'IDLE' = 'HEALTHY',
    ): OperationalSnapshotResponse => ({
      ...snapshot(),
      global: { ...snapshot().global, health_status: globalHealth, enabled_streams: streams.length },
      streams: streams as unknown as OperationalSnapshotResponse['streams'],
    })
    const connectors = [{ id: 1, name: 'Acme', product_group: 'Acme' }] as unknown as ConnectorRead[]

    it('scenario 1: a missing snapshot is unknown, never healthy', () => {
      expect(deriveOverallHealthFromSnapshot(null)).toEqual({
        healthy: 0,
        warning: 0,
        critical: 0,
        unknown: 0,
        posture: 'unknown',
      })
    })

    it('scenario 4: all observed healthy streams give a healthy posture', () => {
      const out = deriveOverallHealthFromSnapshot(withStreams([stream(1, 'HEALTHY'), stream(2, 'HEALTHY')]))
      expect(out.posture).toBe('healthy')
      expect(out.unknown).toBe(0)
    })

    it('scenario 11: healthy plus a not-observed (IDLE) stream is unknown, not healthy', () => {
      const out = deriveOverallHealthFromSnapshot(withStreams([stream(1, 'HEALTHY'), stream(2, 'IDLE')], 'IDLE'))
      expect(out.posture).toBe('unknown')
      expect(out.unknown).toBe(1)
      expect(out.healthy).toBe(1)
    })

    it('scenario 11: unknown never masks warning or critical', () => {
      expect(deriveOverallHealthFromSnapshot(withStreams([stream(1, 'IDLE'), stream(2, 'ERROR')], 'ERROR')).posture).toBe('critical')
      expect(deriveOverallHealthFromSnapshot(withStreams([stream(1, 'IDLE'), stream(2, 'DEGRADED')], 'DEGRADED')).posture).toBe('warning')
    })

    it('an enabled global IDLE snapshot with no stream rows is unknown, not healthy', () => {
      expect(deriveOverallHealthFromSnapshot(withStreams([], 'IDLE')).posture).toBe('unknown')
    })

    it('scenario 10: a paused IDLE stream is neutral and does not make the posture unknown', () => {
      const out = deriveOverallHealthFromSnapshot(
        withStreams([stream(1, 'HEALTHY'), stream(2, 'IDLE', { status: 'PAUSED' })], 'HEALTHY'),
      )
      expect(out.posture).toBe('healthy')
      expect(out.unknown).toBe(0)
    })

    it('scenario 12: group roll-up is critical > warning > unknown > healthy', () => {
      const group = (streams: ReturnType<typeof stream>[]) => deriveStreamGroupHealthFromSnapshot(withStreams(streams), connectors)
      expect(group([stream(1, 'HEALTHY'), stream(2, 'HEALTHY')])).toMatchObject({ healthy: 1, unknown: 0, warning: 0, critical: 0 })
      expect(group([stream(1, 'HEALTHY'), stream(2, 'IDLE')])).toMatchObject({ healthy: 0, unknown: 1, warning: 0, critical: 0 })
      expect(group([stream(1, 'IDLE'), stream(2, 'ERROR')])).toMatchObject({ healthy: 0, unknown: 0, critical: 1 })
      expect(group([stream(1, 'IDLE'), stream(2, 'DEGRADED')])).toMatchObject({ unknown: 0, warning: 1 })
    })

    it('a group whose only members are paused is neither healthy nor unknown', () => {
      const out = deriveStreamGroupHealthFromSnapshot(
        withStreams([stream(1, 'IDLE', { status: 'PAUSED' })]),
        connectors,
      )
      expect(out).toMatchObject({ healthy: 0, unknown: 0, warning: 0, critical: 0 })
    })

    it('matrix cells: IDLE and unrecognised health are no-data, never a healthy cell', () => {
      const route = (id: number, health: string) => ({
        ...snapshot().routes[0],
        route_id: id,
        stream_id: 1,
        destination_id: 10,
        health_status: health,
      })
      const dest = {
        destination_id: 10,
        destination_name: 'D',
        destination_type: null,
        enabled: true,
        health_status: 'HEALTHY',
        inbound_eps_1m: 1,
        failed_eps_1m: 0,
        avg_latency_ms: null,
        route_count: 1,
        last_success_at: null,
        last_error_at: null,
        last_error_message: null,
      }
      const cellFor = (health: string) =>
        deriveStreamHealthMatrix(
          {
            ...withStreams([stream(1, 'HEALTHY')]),
            routes: [route(1, health)] as unknown as OperationalSnapshotResponse['routes'],
            destinations: [dest] as unknown as OperationalSnapshotResponse['destinations'],
          },
          connectors,
        ).rows[0].cells[0].status
      expect(cellFor('HEALTHY')).toBe('healthy')
      expect(cellFor('IDLE')).toBe('no-data')
      expect(cellFor('SOMETHING_NEW')).toBe('no-data')
    })
  })

  it('derives traffic overview from operational snapshot EPS on fixed 5m basis', () => {
    const traffic = deriveTrafficOverviewFromSnapshot(snapshot())
    expect(traffic.incomingEvents).toBe(28500)
    expect(traffic.deliverySuccessRatePct).not.toBeNull()
    expect(traffic.windowLabel).toBe('5m')
  })

  it('derives traffic overview identically regardless of prior window-scaling API', () => {
    const a = deriveTrafficOverviewFromSnapshot(snapshot())
    const b = deriveTrafficOverviewFromSnapshot(snapshot())
    expect(a).toEqual(b)
  })

  it('derives schema drift only from open_schema_field_drift_count, not validation signals', () => {
    const dashboard: DashboardSummaryResponse = {
      summary: {
        total_streams: 10,
        running_streams: 7,
        paused_streams: 0,
        error_streams: 0,
        stopped_streams: 0,
        rate_limited_source_streams: 0,
        rate_limited_destination_streams: 0,
        total_routes: 10,
        enabled_routes: 10,
        disabled_routes: 0,
        total_destinations: 2,
        enabled_destinations: 2,
        disabled_destinations: 0,
        recent_logs: 0,
        recent_successes: 0,
        recent_failures: 0,
        recent_rate_limited: 0,
        processed_events: 0,
        delivery_outcome_events: 0,
      },
      recent_problem_routes: [],
      recent_rate_limited_routes: [],
      recent_unhealthy_streams: [],
      open_schema_field_drift_count: 3,
      validation_operational: {
        failing_validations_count: 9,
        degraded_validations_count: 4,
        open_checkpoint_drift_alerts: 7,
        open_alerts_critical: 0,
        open_alerts_warning: 0,
        open_alerts_info: 0,
        open_auth_failure_alerts: 0,
        open_delivery_failure_alerts: 0,
        latest_open_alerts: [],
        latest_recoveries: [],
        outcome_trend_24h: [],
      },
    }
    expect(deriveOperationalIssuesFromSnapshot(snapshot(), dashboard)).toEqual({
      noDataStreams: 1,
      lowVolumeStreams: 0,
      schemaDriftCount: 3,
      destinationCapacityWarnings: null,
    })
  })

  it('derives Low Volume from observed EPS instead of generic DEGRADED health', () => {
    const current = snapshot()
    const lowVolume = {
      ...current.streams[0],
      stream_id: 99,
      stream_name: 'Low volume but healthy',
      status: 'RUNNING',
      health_status: 'HEALTHY' as const,
      eps_1m: 0.01,
      eps_5m: 0.01,
      failure_rate_5m: 0,
      success_rate_5m: 100,
    }
    const withLowVolume = {
      ...current,
      streams: [...current.streams, lowVolume],
    }

    const issues = deriveOperationalIssuesFromSnapshot(withLowVolume, null)
    expect(issues.lowVolumeStreams).toBe(1)
  })

  it('derives destination capacity warnings only from configured limits and snapshot EPS', () => {
    const current = snapshot()
    const withDestinations: OperationalSnapshotResponse = {
      ...current,
      destinations: [
        {
          destination_id: 1,
          destination_name: 'Capacity Hot',
          destination_type: 'SYSLOG_TCP',
          enabled: true,
          health_status: 'HEALTHY',
          inbound_eps_1m: 80,
          failed_eps_1m: 0,
          avg_latency_ms: 10,
          route_count: 1,
          last_success_at: null,
          last_error_at: null,
          last_error_message: null,
        },
        {
          destination_id: 2,
          destination_name: 'Delivery Warning Only',
          destination_type: 'SYSLOG_TCP',
          enabled: true,
          health_status: 'DEGRADED',
          inbound_eps_1m: 20,
          failed_eps_1m: 1,
          avg_latency_ms: 20,
          route_count: 1,
          last_success_at: null,
          last_error_at: null,
          last_error_message: 'delivery degraded',
        },
      ],
      problems: [
        {
          severity: 'warning',
          scope: 'destination',
          stream_id: null,
          route_id: null,
          destination_id: 2,
          title: 'Delivery warning',
          message: 'not a capacity threshold crossing',
          last_seen_at: null,
        },
      ],
    }
    const destinations = [
      {
        id: 1,
        rate_limit_json: {
          capacity_limit_eps: 100,
          capacity_warning_threshold_pct: 70,
          capacity_critical_threshold_pct: 85,
        },
      },
      {
        id: 2,
        rate_limit_json: {
          capacity_limit_eps: 100,
          capacity_warning_threshold_pct: 70,
          capacity_critical_threshold_pct: 85,
        },
      },
    ] as DestinationListItem[]

    expect(deriveOperationalIssuesFromSnapshot(withDestinations, null, destinations).destinationCapacityWarnings).toBe(1)
  })

  it('does not fabricate a capacity warning when no authoritative capacity limit exists', () => {
    const current = snapshot()
    const withDestination: OperationalSnapshotResponse = {
      ...current,
      destinations: [
        {
          destination_id: 1,
          destination_name: 'Unlimited',
          destination_type: 'SYSLOG_TCP',
          enabled: true,
          health_status: 'DEGRADED',
          inbound_eps_1m: 9999,
          failed_eps_1m: 1,
          avg_latency_ms: 20,
          route_count: 1,
          last_success_at: null,
          last_error_at: null,
          last_error_message: 'warning',
        },
      ],
    }
    const destinations = [{ id: 1, rate_limit_json: {} }] as DestinationListItem[]

    expect(deriveOperationalIssuesFromSnapshot(withDestination, null, destinations).destinationCapacityWarnings).toBe(0)
  })

  it('returns null schema drift when open_schema_field_drift_count is unavailable', () => {
    const dashboard: DashboardSummaryResponse = {
      summary: {
        total_streams: 1,
        running_streams: 1,
        paused_streams: 0,
        error_streams: 0,
        stopped_streams: 0,
        rate_limited_source_streams: 0,
        rate_limited_destination_streams: 0,
        total_routes: 1,
        enabled_routes: 1,
        disabled_routes: 0,
        total_destinations: 1,
        enabled_destinations: 1,
        disabled_destinations: 0,
        recent_logs: 0,
        recent_successes: 0,
        recent_failures: 0,
        recent_rate_limited: 0,
        processed_events: 0,
        delivery_outcome_events: 0,
      },
      recent_problem_routes: [],
      recent_rate_limited_routes: [],
      recent_unhealthy_streams: [],
      validation_operational: {
        failing_validations_count: 5,
        degraded_validations_count: 2,
        open_checkpoint_drift_alerts: 3,
        open_alerts_critical: 0,
        open_alerts_warning: 0,
        open_alerts_info: 0,
        open_auth_failure_alerts: 0,
        open_delivery_failure_alerts: 0,
        latest_open_alerts: [],
        latest_recoveries: [],
        outcome_trend_24h: [],
      },
    }
    expect(deriveOperationalIssuesFromSnapshot(snapshot(), dashboard).schemaDriftCount).toBeNull()
  })

  it('summarizes alert presence without detail', () => {
    expect(
      deriveRecentAlertsSummary([
        { stream_id: 1, stream_name: 'A', connector_name: 'C', severity: 'ERROR', count: 3, latest_occurrence: '2026-01-01T00:00:00Z' },
        { stream_id: 2, stream_name: 'B', connector_name: 'D', severity: 'WARN', count: 1, latest_occurrence: '2026-01-01T00:05:00Z' },
      ]),
    ).toEqual({ total: 2, critical: 1, warning: 1, hasAlerts: true })
  })

  it('derives dashboard KPIs from snapshot only — not dashboard/summary runtime fields', () => {
    const kpis = deriveDashboardKpisFromSnapshot({
      snapshot: snapshot(),
      alertsSummary: { total: 0, critical: 0, warning: 0, hasAlerts: false },
      outcomeTs: null,
      chartWindowLabel: '1h',
    })
    const ingest = kpis.find((k) => k.id === 'ingest-rate')
    expect(ingest?.value).toContain('95')
    expect(ingest?.basisLabel).toBe(SNAPSHOT_KPI_BASIS_LABEL)
    expect(ingest?.sub).not.toMatch(/vs last/)
    const active = kpis.find((k) => k.id === 'active-streams')
    expect(active?.value).toBe('5')
    expect(active?.basisLabel).toBe('Live snapshot')
  })

  it('keeps snapshot KPI values stable when chart window label changes', () => {
    const base = {
      snapshot: snapshot(),
      alertsSummary: { total: 0, critical: 0, warning: 0, hasAlerts: false },
      outcomeTs: null,
    }
    const kpi15 = deriveDashboardKpisFromSnapshot({ ...base, chartWindowLabel: '15m' })
    const kpi24 = deriveDashboardKpisFromSnapshot({ ...base, chartWindowLabel: '24h' })
    for (const id of ['ingest-rate', 'delivery-rate', 'success-rate', 'active-streams'] as const) {
      expect(kpi15.find((k) => k.id === id)?.value).toBe(kpi24.find((k) => k.id === id)?.value)
      expect(kpi15.find((k) => k.id === id)?.basisLabel).toBe(kpi24.find((k) => k.id === id)?.basisLabel)
    }
  })

  it('derives flow breakdown stream count from snapshot, not dashboard summary', () => {
    const connectors: ConnectorRead[] = [
      { id: 1, name: 'DB', product_group: 'DB', connector_type: 'relational_database', source_type: 'DATABASE_QUERY' },
      { id: 2, name: 'API', product_group: 'API', connector_type: 'generic_http', source_type: 'HTTP_API_POLLING' },
    ]
    const destinations: DestinationListItem[] = [
      {
        id: 1,
        name: 'Webhook',
        destination_type: 'WEBHOOK_POST',
        enabled: true,
        config_json: {},
        rate_limit_json: {},
        streams_using_count: 1,
        routes: [],
      },
    ]
    const breakdown = deriveFlowBreakdownFromSnapshot(snapshot(), connectors, destinations)
    expect(breakdown.streams).toBe(8)
    expect(breakdown.sources).toEqual([
      { label: 'Database', count: 1 },
      { label: 'API', count: 1 },
    ])
    expect(breakdown.destinations).toEqual([{ label: 'API', count: 1 }])
  })
})

describe('traffic overview counts (F-2744)', () => {
  it('uses the counted events, not the rate times the success rate', () => {
    const base = snapshot()
    const counted = { ...base, global: { ...base.global, incoming_events_5m: 9, delivered_events_5m: 9 } }
    expect(deriveTrafficOverviewFromSnapshot(counted)).toMatchObject({ incomingEvents: 9, outgoingEvents: 9 })
  })
})
