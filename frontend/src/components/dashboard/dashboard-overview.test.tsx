import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import { DashboardOverview } from './dashboard-overview'
import {
  DashboardRunningBadge,
  OperationalIssuesPanel,
  OverallHealthHero,
  TrafficOverviewPanel,
  StreamHealthMatrix,
} from './dashboard-visual-panels'
import type {
  DashboardSummaryResponse,
  HealthOverviewResponse,
  ObservabilitySummaryResponse,
  RetrySummaryResponse,
  RuntimeAlertSummaryResponse,
} from '../../api/types/gdcApi'

describe('Delivery health matrix accessibility', () => {
  it('names every destination, group and delivery-state link and exposes a scroll region', () => {
    render(<MemoryRouter><StreamHealthMatrix matrix={{
      rows: [{ label: 'Source group', streamCount: 1, streamIds: [1], cells: [
        { status: 'warning', routeCount: 1, problemStreamId: 1, problemRouteId: 2 },
      ] }],
      columns: [{ id: 3, name: 'Long destination name' }],
      totalRows: 2, totalColumns: 1,
    }} /></MemoryRouter>)
    expect(screen.getByRole('link', { name: 'Open stream group Source group' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open destination Long destination name' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Source group to Long destination name: warning · Route #2' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'View all stream groups' })).toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Scrollable delivery health matrix' })).toBeInTheDocument()
  })
})

const sampleDashboard = (): DashboardSummaryResponse => ({
  summary: {
    total_streams: 10,
    running_streams: 7,
    paused_streams: 1,
    error_streams: 0,
    stopped_streams: 2,
    rate_limited_source_streams: 0,
    rate_limited_destination_streams: 1,
    total_routes: 12,
    enabled_routes: 11,
    disabled_routes: 1,
    total_destinations: 4,
    enabled_destinations: 4,
    disabled_destinations: 0,
    recent_logs: 120,
    processed_events: 1378,
    delivery_outcome_events: 1172,
    recent_successes: 100,
    recent_failures: 15,
    recent_rate_limited: 5,
    current_runtime_streams_healthy: 6,
    current_runtime_streams_degraded: 1,
  },
  recent_problem_routes: [],
  recent_rate_limited_routes: [],
  recent_unhealthy_streams: [],
  runtime_engine_status: 'RUNNING',
  active_worker_count: 2,
  metrics_window_seconds: 3600,
  metric_meta: {},
  open_schema_field_drift_count: 3,
})

const snapshotParam = (params?: { snapshot_id?: string }) => params?.snapshot_id ?? FIXED_SNAPSHOT

const FIXED_SNAPSHOT = '2026-01-01T01:00:00Z'

const sampleObservability = (snapshot_id = FIXED_SNAPSHOT): ObservabilitySummaryResponse => ({
  snapshot_id,
  generated_at: snapshot_id,
  window: '1h',
  window_start: '2026-01-01T00:00:00Z',
  window_end: '2026-01-01T01:00:00Z',
  metric_contract_version: 'v1',
  totals: {
    streams_total: 10,
    streams_running: 7,
    routes_total: 12,
    routes_enabled: 11,
    healthy_routes: 9,
    idle_routes: 1,
    unhealthy_routes: 1,
    delivery_success_events: 100,
    delivery_failed_events: 15,
    retry_success_events: 3,
    retry_failed_events: 1,
    runtime_telemetry_rows: 120,
    lifecycle_rows: 5,
    processed_events: 1378,
    throughput_eps: 0.033,
    p95_latency_ms: null,
  },
  metric_contract: {},
  metric_meta: {},
})

const sampleHealth = (snapshot_id = '2026-01-01T01:00:00Z'): HealthOverviewResponse => ({
  time: { window: '1h', since: '2026-01-01T00:00:00Z', until: '2026-01-01T01:00:00Z', snapshot_id },
  filters: { stream_id: null, route_id: null, destination_id: null },
  scoring_mode: 'current_runtime',
  streams: { healthy: 6, degraded: 1, unhealthy: 0, critical: 0, excluded_no_outcome: 2 },
  routes: { healthy: 9, degraded: 1, unhealthy: 1, critical: 0 },
  destinations: { healthy: 4, degraded: 0, unhealthy: 0, critical: 0 },
  average_stream_score: 82,
  average_route_score: 88,
  average_destination_score: 95,
  worst_routes: [],
  worst_streams: [],
  worst_destinations: [],
})

vi.mock('../../api/runtimeSnapshotSync', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/runtimeSnapshotSync')>()
  return {
    ...actual,
    createRuntimeSnapshotId: () => '2026-01-01T01:00:00Z',
  }
})

vi.mock('../../api/gdcRuntime', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/gdcRuntime')>()
  return {
    ...actual,
    fetchRuntimeDashboardSummary: vi.fn(async (_limit: number, _window: string, params?: { snapshot_id?: string }) => ({
      ...sampleDashboard(),
      snapshot_id: snapshotParam(params),
      generated_at: snapshotParam(params),
      window_start: '2026-01-01T00:00:00Z',
      window_end: '2026-01-01T01:00:00Z',
    })),
    fetchRuntimeDashboardOutcomeTimeseries: vi.fn(async (params?: { snapshot_id?: string }) => ({
      snapshot_id: snapshotParam(params),
      generated_at: snapshotParam(params),
      metrics_window_seconds: 3600,
      buckets: [
        { bucket_start: '2026-01-01T00:15:00Z', success: 40, failed: 5, rate_limited: 2 },
        { bucket_start: '2026-01-01T00:30:00Z', success: 55, failed: 3, rate_limited: 1 },
        { bucket_start: '2026-01-01T00:45:00Z', success: 48, failed: 7, rate_limited: 0 },
      ],
    })),
    fetchRuntimeAlertSummary: vi.fn(async (): Promise<RuntimeAlertSummaryResponse> => ({
      items: [
        {
          stream_id: 1,
          stream_name: 'Payment API Stream',
          connector_name: 'Payment API',
          severity: 'ERROR',
          count: 4,
          latest_occurrence: '2026-01-01T00:30:00Z',
        },
      ],
    })),
    invalidateDashboardAnalyticsCache: vi.fn(),
  }
})

vi.mock('../../api/gdcRuntimeHealth', () => ({
  fetchHealthOverview: vi.fn(async (params?: { snapshot_id?: string }) => sampleHealth(params?.snapshot_id)),
}))

vi.mock('../../api/gdcRuntimeAnalytics', () => ({
  fetchRetriesSummary: vi.fn(async (params?: { snapshot_id?: string }): Promise<RetrySummaryResponse> => ({
    time: {
      window: '1h',
      since: '2026-01-01T00:00:00Z',
      until: '2026-01-01T01:00:00Z',
      snapshot_id: snapshotParam(params),
      generated_at: snapshotParam(params),
    },
    total_retry_outcome_events: 4,
    retry_success_events: 3,
    retry_failed_events: 1,
    retry_column_sum: 0,
  })),
}))

vi.mock('../../api/observabilitySummary', () => ({
  fetchObservabilitySummary: vi.fn(async (_window: string, params?: { snapshot_id?: string }) =>
    sampleObservability(snapshotParam(params)),
  ),
}))

vi.mock('../../api/gdcStreams', () => ({
  fetchStreamsList: vi.fn(async () => [
    { id: 1, name: 'Payment API Stream', connector_id: 10, source_id: 1, status: 'ERROR', enabled: true },
    { id: 2, name: 'Orders DB', connector_id: 11, source_id: 2, status: 'RUNNING', enabled: true },
  ]),
}))

vi.mock('../../api/gdcConnectors', () => ({
  fetchConnectorsList: vi.fn(async () => [
    { id: 10, name: 'Payment API', product_group: 'Payment API', connector_type: 'generic_http', source_type: 'HTTP_API_POLLING' },
    { id: 11, name: 'MySQL Orders DB', product_group: 'MySQL Orders DB', connector_type: 'relational_database', source_type: 'DATABASE_QUERY' },
  ]),
}))

vi.mock('../../api/gdcDestinations', () => ({
  fetchDestinationsList: vi.fn(async () => [
    {
      id: 1,
      name: 'Splunk Capacity Hot',
      destination_type: 'SYSLOG_TCP',
      enabled: true,
      config_json: {},
      rate_limit_json: {
        capacity_limit_eps: 100,
        capacity_warning_threshold_pct: 70,
        capacity_critical_threshold_pct: 85,
      },
      routes: [],
      streams_using_count: 1,
      created_at: null,
      updated_at: null,
    },
    {
      id: 2,
      name: 'Delivery Warning Only',
      destination_type: 'SYSLOG_TCP',
      enabled: true,
      config_json: {},
      rate_limit_json: {
        capacity_limit_eps: 100,
        capacity_warning_threshold_pct: 70,
        capacity_critical_threshold_pct: 85,
      },
      routes: [],
      streams_using_count: 1,
      created_at: null,
      updated_at: null,
    },
  ]),
}))

vi.mock('../../api/operationalSnapshot', () => ({
  clearOperationalSnapshotCache: vi.fn(),
  getOperationalSnapshot: vi.fn(async () => ({
    global: {
      health_status: 'DEGRADED',
      total_streams: 4,
      enabled_streams: 4,
      running_streams: 1,
      error_streams: 1,
      total_routes: 2,
      enabled_routes: 2,
      total_destinations: 2,
      enabled_destinations: 2,
      total_eps_1m: 150,
      total_eps_5m: 140,
      avg_latency_ms: 20,
      last_activity_at: null,
    },
    streams: [
      {
        stream_id: 1,
        stream_name: 'Payment API Stream',
        connector_id: 10,
        source_id: 1,
        enabled: true,
        status: 'ERROR',
        health_status: 'ERROR',
        eps_1m: 100,
        eps_5m: 95,
        success_rate_5m: 50,
        failure_rate_5m: 50,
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
        stream_id: 2,
        stream_name: 'Orders DB',
        connector_id: 11,
        source_id: 2,
        enabled: true,
        status: 'RUNNING',
        health_status: 'HEALTHY',
        eps_1m: 50,
        eps_5m: 45,
        success_rate_5m: 99,
        failure_rate_5m: 1,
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
        stream_id: 3,
        stream_name: 'Idle A',
        connector_id: 10,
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
        stream_name: 'Idle B',
        connector_id: 11,
        source_id: 4,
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
    ],
    routes: [],
    destinations: [
      {
        destination_id: 1,
        destination_name: 'Splunk Capacity Hot',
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
        last_error_message: 'Delivery degraded',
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
        message: 'Delivery degraded but capacity remains healthy',
        last_seen_at: null,
      },
    ],
    // Ordinary source fixtures represent a just-retrieved operational snapshot.
    // Explicit regression scenarios below supply their own stale timestamp.
    updated_at: new Date().toISOString(),
  })),
}))

vi.mock('../../api/gdcRetention', () => ({
  fetchRetentionStatus: vi.fn(async () => ({
    retention_enabled: true,
    supplement_next_after_utc: null,
    last_operational_retention_at: '2026-01-01T00:00:00Z',
    last_audit: null,
  })),
}))

function mainRegion() {
  return screen.getByRole('main')
}

describe('OperationalIssuesPanel summary truth', () => {
  it('does not claim a clean state when one issue category is unavailable', () => {
    render(
      <MemoryRouter>
        <OperationalIssuesPanel
          issues={{
            noDataStreams: 0,
            lowVolumeStreams: 0,
            schemaDriftCount: 0,
            destinationCapacityWarnings: null,
          }}
        />
      </MemoryRouter>,
    )

    const panel = screen.getByTestId('dashboard-operational-issues')
    expect(within(panel).getByText(/No open signals are currently known; some issue data is unavailable/i)).toBeInTheDocument()
    expect(within(panel).queryByText('No open operational signals.')).not.toBeInTheDocument()
  })

  it('keeps active signal count while disclosing partial issue data', () => {
    render(
      <MemoryRouter>
        <OperationalIssuesPanel
          issues={{
            noDataStreams: 2,
            lowVolumeStreams: 0,
            schemaDriftCount: 0,
            destinationCapacityWarnings: null,
          }}
        />
      </MemoryRouter>,
    )

    const panel = screen.getByTestId('dashboard-operational-issues')
    expect(within(panel).getByText(/2 open signals need attention; some issue data is unavailable/i)).toBeInTheDocument()
  })
})

describe('Dashboard semantic presentation', () => {
  it('renders unmeasured traffic metrics as Unknown, never 0 or a dash', () => {
    render(
      <MemoryRouter>
        <TrafficOverviewPanel
          traffic={{ incomingEvents: null, outgoingEvents: null, deliverySuccessRatePct: null, windowLabel: '5m' }}
        />
      </MemoryRouter>,
    )
    const panel = screen.getByTestId('dashboard-traffic-overview')
    for (const testId of ['dashboard-traffic-incoming', 'dashboard-traffic-outgoing', 'dashboard-traffic-gap', 'dashboard-traffic-success']) {
      const tile = within(panel).getByTestId(testId)
      const value = tile.querySelector('[data-metric-value]')
      expect(value).not.toBeNull()
      expect(value).toHaveAttribute('data-unknown', 'true')
      expect(value).toHaveTextContent(/^Unknown$/)
      expect(tile).not.toHaveTextContent('—')
    }
    expect(within(panel).getByTestId('dashboard-traffic-incoming')).toHaveAttribute('href', '/streams')
    expect(within(panel).getByTestId('dashboard-traffic-success')).toHaveAttribute('href', '/destinations')
  })

  it('keeps measured traffic values as MetricTile numbers', () => {
    render(
      <MemoryRouter>
        <TrafficOverviewPanel
          traffic={{ incomingEvents: 0, outgoingEvents: 0, deliverySuccessRatePct: 100, windowLabel: '5m' }}
        />
      </MemoryRouter>,
    )
    const incoming = screen.getByTestId('dashboard-traffic-incoming').querySelector('[data-metric-value]')
    expect(incoming).not.toHaveAttribute('data-unknown')
    expect(incoming).toHaveTextContent(/^0$/)
    expect(screen.getByTestId('dashboard-traffic-success').querySelector('[data-metric-value]')).toHaveTextContent('100.00%')
  })

  it('renders the Recommended next step card on theme-aware surfaces, without dark-only or gradient classes', async () => {
    render(
      <MemoryRouter>
        <main><DashboardOverview /></main>
      </MemoryRouter>,
    )
    const firstLevel = await within(mainRegion()).findByTestId('dashboard-first-level')
    const actionNeeded = within(firstLevel).getByTestId('dashboard-action-needed')
    const description = within(actionNeeded).getByTestId('dashboard-next-step-description')
    const card = description.parentElement?.parentElement
    expect(card).toBeTruthy()
    for (const element of [actionNeeded, card!, description, within(actionNeeded).getByTestId('dashboard-next-action')]) {
      expect(element.className).not.toMatch(/bg-slate-9|bg-black|\bfrom-|bg-gradient/)
    }
    expect(card).toHaveClass('bg-status-info-subtle', 'border-status-info-border')
    expect(description).toHaveClass('text-fg')
    expect(actionNeeded).toHaveClass('bg-surface-card', 'border-default')
  })

  it('styles the RUNNING / All Systems Operational pill with status-success aliases and Unknown as unmeasured', () => {
    render(<DashboardRunningBadge engineStatus="RUNNING" posture="healthy" />)
    const running = screen.getByTestId('dashboard-running-badge')
    expect(running).toHaveTextContent('All Systems Operational')
    expect(running).toHaveClass('border-status-success-border', 'bg-status-success-subtle', 'text-status-success')
    expect(running.className).not.toMatch(/emerald/)
    cleanup()
    render(<DashboardRunningBadge engineStatus={null} posture="healthy" />)
    const unknown = screen.getByTestId('dashboard-running-badge')
    expect(unknown).toHaveTextContent('Unknown')
    expect(unknown).not.toHaveTextContent('All Systems Operational')
    expect(unknown).toHaveClass('text-status-unknown')
    expect(unknown).not.toHaveClass('text-status-success')
  })

  it('scenario 1: an unknown posture (snapshot missing) never shows All Systems Operational, even with a RUNNING engine', () => {
    render(<DashboardRunningBadge engineStatus="RUNNING" posture="unknown" />)
    const badge = screen.getByTestId('dashboard-running-badge')
    expect(badge).not.toHaveTextContent('All Systems Operational')
  })

  it('scenario 11: the overall health hero labels an unknown posture Not verified, never Healthy', () => {
    render(
      <MemoryRouter>
        <OverallHealthHero
          health={{ healthy: 1, warning: 0, critical: 0, unknown: 2, posture: 'unknown' }}
          basisLabel="basis"
        />
      </MemoryRouter>,
    )
    expect(screen.getByTestId('dashboard-overall-posture-label')).toHaveTextContent('Not verified')
    expect(screen.getByTestId('dashboard-overall-posture-label')).not.toHaveTextContent('Healthy')
    expect(screen.getByTestId('dashboard-health-unknown')).toHaveTextContent('2')
    expect(screen.getByTestId('dashboard-overall-posture-label').className).not.toMatch(/emerald/)
  })
})

describe('DashboardOverview', () => {
  it('shows loading state before data resolves', async () => {
    const rt = await import('../../api/gdcRuntime')
    vi.mocked(rt.fetchRuntimeDashboardSummary).mockImplementationOnce(
      () =>
        new Promise<DashboardSummaryResponse | null>((resolve) => {
          globalThis.setTimeout(() => resolve(sampleDashboard()), 40)
        }),
    )
    render(
      <MemoryRouter>
        <DashboardOverview />
      </MemoryRouter>,
    )
    expect(screen.getByTestId('dashboard-loading')).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByTestId('dashboard-loading')).not.toBeInTheDocument())
  })

  it('does not render a duplicate Dashboard page heading under App Shell', async () => {
    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )
    await within(mainRegion()).findByTestId('dashboard-first-level')
    expect(screen.queryByRole('heading', { level: 1, name: 'Dashboard' })).not.toBeInTheDocument()
    expect(screen.queryByText('© 2025 Data Relay Platform')).not.toBeInTheDocument()
    expect(screen.queryByText(/All times shown in UTC/i)).not.toBeInTheDocument()
  })

  it('prioritizes exact unhealthy resources over generic catalog navigation', async () => {
    render(
      <MemoryRouter>
        <main><DashboardOverview /></main>
      </MemoryRouter>,
    )
    const firstLevel = await within(mainRegion()).findByTestId('dashboard-first-level')
    const attention = within(firstLevel).getByTestId('dashboard-action-needed')
    const prioritized = await within(attention).findByTestId('dashboard-priority-investigations')
    const stream = within(prioritized).getByTestId('dashboard-investigation-stream-1')
    const destination = within(prioritized).getByTestId('dashboard-investigation-destination-2')
    expect(stream).toHaveTextContent('Payment API Stream')
    expect(stream).toHaveAttribute('href', '/streams/1/runtime')
    expect(destination).toHaveTextContent('Delivery Warning Only')
    expect(destination).toHaveAttribute('href', '/destinations/2')
    expect(within(attention).getByTestId('dashboard-next-action')).toHaveAttribute('href', '/streams/1/runtime')
    expect(within(attention).getByTestId('dashboard-next-step-description')).toHaveTextContent('Payment API Stream')
  })

  it('makes page purpose, action-needed priority, and contextual help explicit', async () => {
    const user = userEvent.setup()
    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )

    const firstLevel = await within(mainRegion()).findByTestId('dashboard-first-level')
    expect(screen.getByTestId('dashboard-purpose-header')).toHaveTextContent(/What needs attention right now/i)
    const actionNeeded = within(firstLevel).getByTestId('dashboard-action-needed')
    expect(within(actionNeeded).getByRole('heading', { name: 'Action needed' })).toBeInTheDocument()
    expect(within(actionNeeded).getByRole('link', { name: /Streams needing health review/i })).toHaveAttribute(
      'href',
      '/streams',
    )
    expect(within(actionNeeded).getByRole('link', { name: /Streams with no data/i })).toHaveAttribute(
      'href',
      '/streams?filter=no-data',
    )
    expect(within(actionNeeded).getByRole('link', { name: /Destinations needing health review/i })).toHaveAttribute(
      'href',
      '/destinations',
    )
    expect(within(actionNeeded).getByTestId('dashboard-next-action')).toHaveAttribute('href', '/streams/1/runtime')
    expect(within(actionNeeded).getByTestId('dashboard-next-action')).toHaveTextContent('Review issue')
    expect(within(actionNeeded).getByTestId('dashboard-create-stream')).toHaveAttribute('href', '/streams/new')
    expect(within(actionNeeded).getByTestId('dashboard-next-step-description')).toHaveTextContent(
      'Investigate Payment API Stream — health error reported.',
    )

    await user.click(screen.getByRole('button', { name: 'Help' }))
    const dialog = screen.getByRole('dialog', { name: 'Dashboard' })
    expect(dialog).toHaveTextContent(/Create or edit Streams for collection/i)
    expect(dialog).toHaveTextContent(/Route Processing/i)
  })

  it('renders exact first-level charter sections only', async () => {
    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )
    const firstLevel = await within(mainRegion()).findByTestId('dashboard-first-level')
    expect(within(firstLevel).getByTestId('dashboard-action-needed')).toBeInTheDocument()
    expect(within(firstLevel).getByTestId('dashboard-overall-health-hero')).toBeInTheDocument()
    expect(within(firstLevel).getByTestId('dashboard-traffic-overview')).toBeInTheDocument()
    expect(within(firstLevel).getByTestId('dashboard-operational-issues')).toBeInTheDocument()
    expect(within(firstLevel).getByTestId('dashboard-drilldown')).toBeInTheDocument()

    expect(screen.queryByTestId('dashboard-overall-health-beacon')).not.toBeInTheDocument()
    expect(screen.queryByTestId('dashboard-system-health-summary')).not.toBeInTheDocument()
    expect(screen.queryByTestId('dashboard-kpi-strip')).not.toBeInTheDocument()
    expect(screen.queryByTestId('dashboard-stream-health-matrix')).not.toBeInTheDocument()
    expect(screen.queryByTestId('dashboard-events-over-time')).not.toBeInTheDocument()
    expect(screen.queryByTestId('dashboard-top-sources')).not.toBeInTheDocument()
    expect(screen.queryByTestId('dashboard-recent-alerts')).not.toBeInTheDocument()
    expect(screen.queryByTestId('dashboard-system-health')).not.toBeInTheDocument()
    expect(screen.queryByTestId('dashboard-operational-problems')).not.toBeInTheDocument()
  })

  it('shows Healthy / Warning / Critical overall health counts', async () => {
    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )
    const hero = await within(mainRegion()).findByTestId('dashboard-overall-health-hero')
    expect(within(hero).getByTestId('dashboard-overall-posture-label')).toHaveTextContent(/Critical|Warning|Healthy/)
    expect(within(hero).getByTestId('dashboard-health-healthy')).toBeInTheDocument()
    expect(within(hero).getByTestId('dashboard-health-warning')).toBeInTheDocument()
    expect(within(hero).getByTestId('dashboard-health-critical')).toBeInTheDocument()
  })

  it('shows Traffic Overview charter metrics', async () => {
    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )
    const traffic = await within(mainRegion()).findByTestId('dashboard-traffic-overview')
    expect(within(traffic).getByText('Incoming Events')).toBeInTheDocument()
    expect(within(traffic).getByText('Outgoing Events')).toBeInTheDocument()
    expect(within(traffic).getByText('Delivery Gap')).toBeInTheDocument()
    expect(within(traffic).getByTestId('dashboard-traffic-gap')).toBeInTheDocument()
    expect(within(traffic).getByText('Delivery Success Rate')).toBeInTheDocument()
    expect(within(traffic).getByTestId('dashboard-traffic-incoming')).toHaveAttribute('href', '/streams')
    expect(within(traffic).getByTestId('dashboard-traffic-outgoing')).toHaveAttribute('href', '/destinations')
  })

  it('shows Operational Issues charter categories with warning state drill-downs', async () => {
    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )
    const issues = await within(mainRegion()).findByTestId('dashboard-operational-issues')
    expect(within(issues).getByTestId('dashboard-issue-no-data')).toHaveAttribute('href', '/streams?filter=no-data')
    expect(within(issues).getByTestId('dashboard-issue-low-volume')).toHaveAttribute('href', '/streams?filter=low-volume')
    expect(within(issues).getByTestId('dashboard-issue-schema-drift')).toHaveAttribute('href', '/governance')
    expect(within(issues).getByTestId('dashboard-issue-destination-capacity')).toHaveAttribute(
      'href',
      '/destinations?filter=warning',
    )
    expect(within(issues).getByText('No Data Streams')).toBeInTheDocument()
    expect(within(issues).getByText('Schema Drift Count')).toBeInTheDocument()
    expect(within(issues).getByText('Destination Capacity Warning Count')).toBeInTheDocument()
    // Snapshot has 2 IDLE streams and 1 destination capacity warning
    await waitFor(() => {
      expect(within(issues).getByTestId('dashboard-issue-no-data')).toHaveTextContent('2')
      expect(within(issues).getByTestId('dashboard-issue-destination-capacity')).toHaveTextContent('1')
      expect(within(issues).getByTestId('dashboard-issue-schema-drift')).toHaveTextContent('3')
    })
  })

  it('shows capacity evidence as unavailable instead of claiming zero when the destination catalog fails', async () => {
    const destinationsApi = await import('../../api/gdcDestinations')
    vi.mocked(destinationsApi.fetchDestinationsList).mockResolvedValueOnce(null)

    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )

    const issues = await within(mainRegion()).findByTestId('dashboard-operational-issues')
    const capacity = within(issues).getByTestId('dashboard-issue-destination-capacity')
    await waitFor(() => expect(capacity).toHaveTextContent('Data unavailable'))
    expect(capacity).toHaveTextContent('—')
  })

  it('lists a Source 401 under Action needed, naming the Stream and the Connector with deep links (F-015)', async () => {
    const snapshotApi = await import('../../api/operationalSnapshot')
    const baseline = await snapshotApi.getOperationalSnapshot()
    const healthyStream = baseline?.streams.find((stream) => stream.health_status === 'HEALTHY')
    if (!baseline || !healthyStream) throw new Error('Missing healthy Stream test fixture')

    vi.mocked(snapshotApi.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      streams: [healthyStream],
      routes: [],
      destinations: [],
      problems: [{
        severity: 'critical',
        scope: 'stream',
        stream_id: healthyStream.stream_id,
        route_id: null,
        destination_id: null,
        title: `Stream ${healthyStream.stream_name}: source authentication failed (HTTP 401)`,
        message: 'The latest source request through Connector Okta Prod failed with HTTP 401.',
        last_seen_at: baseline.updated_at,
        error_code: 'SOURCE_AUTH_FAILED',
        http_status: 401,
        connector_id: 42,
        connector_name: 'Okta Prod',
      }],
    })

    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )

    const firstLevel = await within(mainRegion()).findByTestId('dashboard-first-level')
    const attention = within(firstLevel).getByTestId('dashboard-action-needed')
    const card = await within(attention).findByTestId(`dashboard-investigation-stream-${healthyStream.stream_id}`)
    expect(card).toHaveTextContent(healthyStream.stream_name)
    expect(card).toHaveTextContent('Source authentication failed (HTTP 401)')
    expect(card).toHaveAttribute('href', `/streams/${healthyStream.stream_id}/runtime`)
    const connector = within(attention).getByTestId(`dashboard-investigation-stream-${healthyStream.stream_id}-connector`)
    expect(within(connector).getByRole('link', { name: 'Okta Prod' })).toHaveAttribute('href', '/connectors/42')
    expect(within(attention).getByRole('heading', { name: 'Action needed' })).toBeInTheDocument()
  })

  it('does not claim no action is needed when the only missing evidence is a destination catalog', async () => {
    const snapshotApi = await import('../../api/operationalSnapshot')
    const baseline = await snapshotApi.getOperationalSnapshot()
    const healthyStream = baseline?.streams.find((stream) => stream.health_status === 'HEALTHY')
    if (!baseline || !healthyStream) throw new Error('Missing healthy Stream test fixture')

    vi.mocked(snapshotApi.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      global: {
        ...baseline.global,
        health_status: 'HEALTHY',
        total_streams: 1,
        enabled_streams: 1,
        running_streams: 1,
        error_streams: 0,
      },
      streams: [healthyStream],
      routes: [],
      destinations: [],
      problems: [],
    })
    const runtimeApi = await import('../../api/gdcRuntime')
    vi.mocked(runtimeApi.fetchRuntimeDashboardSummary).mockResolvedValueOnce({
      ...sampleDashboard(),
      open_schema_field_drift_count: 0,
    })
    const destinationApi = await import('../../api/gdcDestinations')
    vi.mocked(destinationApi.fetchDestinationsList).mockResolvedValueOnce(null)

    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )

    const firstLevel = await within(mainRegion()).findByTestId('dashboard-first-level')
    const issues = within(firstLevel).getByTestId('dashboard-operational-issues')
    await waitFor(() =>
      expect(within(issues).getByTestId('dashboard-issue-destination-capacity')).toHaveTextContent('Data unavailable'),
    )
    const attention = within(firstLevel).getByTestId('dashboard-action-needed')
    expect(within(attention).getByRole('heading', { name: 'Status partially available' })).toBeInTheDocument()
    expect(within(attention).queryByRole('heading', { name: 'No action needed' })).not.toBeInTheDocument()
    expect(within(attention).getByTestId('dashboard-next-action')).toHaveTextContent('Open Streams')
  })

  it('does not promise no action needed when the alerts service fails despite a clean runtime snapshot', async () => {
    const snapshotApi = await import('../../api/operationalSnapshot')
    const baseline = await snapshotApi.getOperationalSnapshot()
    const healthy = baseline?.streams.find((stream) => stream.health_status === 'HEALTHY')
    if (!baseline || !healthy) throw new Error('Missing healthy runtime fixture')
    vi.mocked(snapshotApi.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      global: {
        ...baseline.global,
        health_status: 'HEALTHY',
        total_streams: 1,
        enabled_streams: 1,
        running_streams: 1,
        error_streams: 0,
        total_routes: 0,
        enabled_routes: 0,
        total_destinations: 0,
        enabled_destinations: 0,
      },
      streams: [{ ...healthy, eps_1m: 20, eps_5m: 20, status: 'RUNNING', enabled: true }],
      routes: [],
      destinations: [],
      problems: [],
    })
    const runtime = await import('../../api/gdcRuntime')
    vi.mocked(runtime.fetchRuntimeDashboardSummary).mockResolvedValueOnce({
      ...sampleDashboard(),
      open_schema_field_drift_count: 0,
    })
    vi.mocked(runtime.fetchRuntimeAlertSummary).mockRejectedValueOnce(new Error('alerts unavailable'))

    render(<MemoryRouter><main><DashboardOverview /></main></MemoryRouter>)
    const first = await within(mainRegion()).findByTestId('dashboard-first-level')
    const action = within(first).getByTestId('dashboard-action-needed')
    await waitFor(() => expect(within(action).getByRole('heading', { name: 'Status partially available' })).toBeInTheDocument())
    expect(within(action).queryByRole('heading', { name: 'No action needed' })).not.toBeInTheDocument()
    expect(within(action).getByTestId('dashboard-unknown-signal-source')).toHaveTextContent('Alert feed unavailable')
    expect(within(action).getByTestId('dashboard-next-action')).toHaveAttribute('href', '/streams')
  })

  it('exposes drill-down links to existing operational surfaces', async () => {
    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )
    expect(await within(mainRegion()).findByTestId('dashboard-drilldown-streams')).toHaveAttribute('href', '/streams')
    expect(within(mainRegion()).getByTestId('dashboard-drilldown-data-flows')).toHaveAttribute('href', '/routes')
    expect(within(mainRegion()).getByTestId('dashboard-drilldown-destinations')).toHaveAttribute('href', '/destinations')
    expect(within(mainRegion()).getByTestId('dashboard-drilldown-logs')).toHaveAttribute('href', '/logs')
    expect(within(mainRegion()).getByTestId('dashboard-drilldown-governance')).toHaveAttribute('href', '/governance')
  })

  it('expires a formerly current Dashboard snapshot with auto-refresh Off, without another API fetch', async () => {
    const api = await import('../../api/operationalSnapshot')
    const baseline = await api.getOperationalSnapshot()
    if (!baseline) throw new Error('Missing operational snapshot fixture')
    vi.mocked(api.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      // Initially source-verified; expire naturally while the page stays open.
      updated_at: new Date(Date.now() - 88_000).toISOString(),
    })
    render(<MemoryRouter><main><DashboardOverview /></main></MemoryRouter>)
    const main = mainRegion()
    await within(main).findByTestId('dashboard-first-level')
    expect(within(main).queryByTestId('dashboard-snapshot-stale')).not.toBeInTheDocument()
    expect(screen.getByLabelText('Auto refresh interval')).toHaveValue('off')
    const callsAfterLoad = vi.mocked(api.getOperationalSnapshot).mock.calls.length

    // The clock invalidates evidence at 90s. A throttled CI runner may delay
    // timers, so trigger the supported tab-focus recheck instead of wall-clock waiting.
    const mockedNow = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 91_000)
    try {
      act(() => window.dispatchEvent(new Event('focus')))
      expect(within(main).getByTestId('dashboard-snapshot-stale')).toBeInTheDocument()
    } finally {
      mockedNow.mockRestore()
    }
    expect(within(main).getByTestId('dashboard-running-badge')).toHaveTextContent('Unknown')
    expect(within(main).getByTestId('dashboard-overall-posture-label')).toHaveTextContent('Not verified')
    expect(within(main).getByTestId('dashboard-traffic-evidence-caption')).toHaveTextContent('Last reported')
    expect(within(main).getByTestId('dashboard-issues-evidence-caption')).toHaveTextContent('Last reported')
    expect(vi.mocked(api.getOperationalSnapshot).mock.calls.length).toBe(callsAfterLoad)
  }, 8_000)

  it('re-evaluates evidence on tab focus after background timer throttling', async () => {
    const api = await import('../../api/operationalSnapshot')
    const baseline = await api.getOperationalSnapshot()
    if (!baseline) throw new Error('Missing operational snapshot fixture')
    const observedNow = Date.now()
    vi.mocked(api.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      updated_at: new Date(observedNow).toISOString(),
    })
    render(<MemoryRouter><main><DashboardOverview /></main></MemoryRouter>)
    const main = mainRegion()
    await within(main).findByTestId('dashboard-first-level')
    expect(within(main).queryByTestId('dashboard-snapshot-stale')).not.toBeInTheDocument()
    const mockedNow = vi.spyOn(Date, 'now').mockReturnValue(observedNow + 91_000)
    try {
      act(() => window.dispatchEvent(new Event('focus')))
      expect(within(main).getByTestId('dashboard-snapshot-stale')).toBeInTheDocument()
      expect(within(main).getByTestId('dashboard-running-badge')).toHaveTextContent('Unknown')
    } finally {
      mockedNow.mockRestore()
    }
  })

  it('marks old operational snapshots as last reported, rather than asserting live status', async () => {
    const snap = await import('../../api/operationalSnapshot')
    const baseline = await snap.getOperationalSnapshot()
    if (!baseline) throw new Error('Missing snapshot fixture')
    vi.mocked(snap.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      updated_at: '2026-01-01T00:00:00Z',
    })
    render(<MemoryRouter><main><DashboardOverview /></main></MemoryRouter>)
    const main = mainRegion()
    const banner = await within(main).findByTestId('dashboard-snapshot-stale')
    expect(banner).toHaveTextContent('last reported')
    const section = await within(main).findByTestId('dashboard-action-needed')
    expect(within(section).queryByText('Live operations')).not.toBeInTheDocument()
    expect(within(section).getByText('Last reported operations')).toBeInTheDocument()
    expect(within(main).getByTestId('dashboard-running-badge')).toHaveTextContent('Unknown')
    expect(within(main).getByTestId('dashboard-running-badge')).not.toHaveTextContent('All Systems Operational')
    expect(within(main).getByTestId('dashboard-overall-posture-label')).toHaveTextContent('Not verified')
    const traffic = within(main).getByTestId('dashboard-traffic-overview')
    expect(within(traffic).getByTestId('dashboard-traffic-evidence-caption'))
      .toHaveTextContent('Last reported 5m snapshot')
    expect(within(traffic).getByTestId('dashboard-traffic-success')).not.toHaveClass('text-emerald-700')
    const issues = within(main).getByTestId('dashboard-operational-issues')
    expect(within(issues).getByTestId('dashboard-issues-evidence-caption'))
      .toHaveTextContent('Last reported issue counts')
    expect(within(issues).queryByText('No issue')).not.toBeInTheDocument()
  })

  it('does not declare a stale zero-Stream snapshot to be a verified fresh installation', async () => {
    const snap = await import('../../api/operationalSnapshot')
    const baseline = await snap.getOperationalSnapshot()
    if (!baseline) throw new Error('Missing operational snapshot fixture')
    vi.mocked(snap.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      global: { ...baseline.global, health_status: 'HEALTHY', total_streams: 0,
        enabled_streams: 0, running_streams: 0, error_streams: 0, total_routes: 0, enabled_routes: 0 },
      streams: [], routes: [], destinations: [], problems: [],
      updated_at: '2026-01-01T00:00:00Z',
    })
    render(<MemoryRouter><main><DashboardOverview /></main></MemoryRouter>)
    const main = mainRegion()
    expect(await within(main).findByTestId('dashboard-snapshot-stale')).toBeInTheDocument()
    expect(within(main).queryByTestId('dashboard-empty-state')).not.toBeInTheDocument()
    expect(await within(main).findByTestId('dashboard-first-level')).toBeInTheDocument()
  })

  it.each([
    ['nonzero reported Routes', 'count'],
    ['an actual Route row', 'route'],
    ['an actual Stream row', 'stream'],
  ] as const)('does not claim a fresh installation with contradictory %s', async (_name, kind) => {
    const snap = await import('../../api/operationalSnapshot')
    const baseline = await snap.getOperationalSnapshot()
    if (!baseline || baseline.streams.length === 0) {
      throw new Error('Missing Stream/Route test fixture')
    }
    const orphanedRoute = {
      route_id: 900, stream_id: 1, stream_name: 'Orphaned Stream',
      destination_id: 5, destination_name: 'Receiver', destination_type: 'SYSLOG_TCP',
      enabled: true, failure_policy: 'RETRY_AND_BACKOFF', health_status: 'HEALTHY',
      delivered_eps_1m: 0, failed_eps_1m: 0, success_rate_5m: 0, retry_rate_5m: 0,
      avg_latency_ms: null, last_success_at: null, last_error_at: null, last_error_message: null,
    } as const
    vi.mocked(snap.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      global: {
        ...baseline.global,
        total_streams: 0,
        enabled_streams: 0,
        running_streams: 0,
        total_routes: kind === 'count' ? 1 : 0,
        enabled_routes: 0,
      },
      streams: kind === 'stream' ? [baseline.streams[0]!] : [],
      routes: kind === 'route' ? [orphanedRoute] : [],
      destinations: [],
      problems: [],
      updated_at: new Date().toISOString(),
    })
    render(<MemoryRouter><main><DashboardOverview /></main></MemoryRouter>)
    const main = mainRegion()
    expect(await within(main).findByTestId('dashboard-first-level')).toBeInTheDocument()
    expect(within(main).queryByTestId('dashboard-empty-state')).not.toBeInTheDocument()
  })

  it('does not claim No action needed when a healthy snapshot is too old to prove current health', async () => {
    const snap = await import('../../api/operationalSnapshot')
    const baseline = await snap.getOperationalSnapshot()
    const healthy = baseline?.streams.find((stream) => stream.health_status === 'HEALTHY')
    if (!baseline || !healthy) throw new Error('Missing healthy fixture')
    vi.mocked(snap.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      global: { ...baseline.global, health_status: 'HEALTHY', total_streams: 1,
        enabled_streams: 1, running_streams: 1, error_streams: 0, total_routes: 0,
        enabled_routes: 0, total_destinations: 0, enabled_destinations: 0 },
      streams: [{ ...healthy, eps_1m: 100, eps_5m: 100, enabled: true, status: 'RUNNING' }],
      routes: [], destinations: [], problems: [],
      updated_at: '2026-01-01T00:00:00Z',
    })
    const runtime = await import('../../api/gdcRuntime')
    vi.mocked(runtime.fetchRuntimeDashboardSummary).mockResolvedValueOnce({
      ...sampleDashboard(), open_schema_field_drift_count: 0,
    })
    const dest = await import('../../api/gdcDestinations')
    vi.mocked(dest.fetchDestinationsList).mockResolvedValueOnce([])
    render(<MemoryRouter><main><DashboardOverview /></main></MemoryRouter>)
    const first = await within(mainRegion()).findByTestId('dashboard-first-level')
    const action = within(first).getByTestId('dashboard-action-needed')
    await waitFor(() => expect(within(action).getByRole('heading', { name: 'Status partially available' })).toBeInTheDocument())
    expect(within(action).queryByRole('heading', { name: 'No action needed' })).not.toBeInTheDocument()
    expect(within(mainRegion()).getByTestId('dashboard-snapshot-stale')).toHaveTextContent('last reported')
    expect(within(action).getByTestId('dashboard-next-action')).toHaveAttribute('href', '/streams')
  })

  it('preserves ordinary snapshot labels on a freshly observed operational Dashboard', async () => {
    const snap = await import('../../api/operationalSnapshot')
    const baseline = await snap.getOperationalSnapshot()
    if (!baseline) throw new Error('Missing operational snapshot fixture')
    vi.mocked(snap.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline, updated_at: new Date().toISOString(),
    })
    render(<MemoryRouter><main><DashboardOverview /></main></MemoryRouter>)
    const main = mainRegion()
    const traffic = await within(main).findByTestId('dashboard-traffic-overview')
    expect(within(traffic).getByTestId('dashboard-traffic-evidence-caption'))
      .toHaveTextContent('Snapshot window 5m')
    expect(within(traffic).getByTestId('dashboard-traffic-evidence-caption'))
      .not.toHaveTextContent('Last reported')
    const issues = within(main).getByTestId('dashboard-operational-issues')
    expect(within(issues).getByTestId('dashboard-issues-evidence-caption'))
      .not.toHaveTextContent('Last reported')
  })

  it('shows resource-aware first-run steps without skipping the connector/destination catalog', async () => {
    const snap = await import('../../api/operationalSnapshot')
    vi.mocked(snap.getOperationalSnapshot).mockResolvedValueOnce({
      global: {
        health_status: 'HEALTHY',
        total_streams: 0,
        enabled_streams: 0,
        running_streams: 0,
        error_streams: 0,
        total_routes: 0,
        enabled_routes: 0,
        total_destinations: 0,
        enabled_destinations: 0,
        total_eps_1m: 0,
        total_eps_5m: 0,
        avg_latency_ms: null,
        last_activity_at: null,
      },
      streams: [],
      routes: [],
      destinations: [],
      problems: [],
      updated_at: new Date().toISOString(),
    } as Awaited<ReturnType<typeof snap.getOperationalSnapshot>>)
    const streams = await import('../../api/gdcStreams')
    vi.mocked(streams.fetchStreamsList).mockResolvedValueOnce([])

    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )
    const empty = await within(mainRegion()).findByTestId('dashboard-empty-state')
    expect(within(empty).getByText(/Welcome to Data Relay/i)).toBeInTheDocument()
    expect(within(empty).getByRole('heading', { name: /Set up your first data flow/i })).toBeInTheDocument()
    expect(within(empty).getByRole('link', { name: 'Review Connectors' })).toHaveAttribute('href', '/connectors')
    expect(within(empty).getByRole('link', { name: 'Review Destinations' })).toHaveAttribute('href', '/destinations')
    await waitFor(() => {
      expect(within(empty).getByTestId('dashboard-first-flow-source-state')).toHaveTextContent('2 registered')
      expect(within(empty).getByTestId('dashboard-first-flow-destination-state')).toHaveTextContent('2 registered')
      expect(within(empty).getByTestId('dashboard-first-flow-next')).toHaveAttribute('href', '/streams/new')
    })
    expect(screen.queryByTestId('dashboard-first-level')).not.toBeInTheDocument()
  })

  it('does not treat disabled saved receivers as ready for a first Data Flow', async () => {
    const snapshotApi = await import('../../api/operationalSnapshot')
    const baseline = await snapshotApi.getOperationalSnapshot()
    if (!baseline) throw new Error('Missing operational snapshot fixture')
    vi.mocked(snapshotApi.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      global: {
        ...baseline.global,
        total_streams: 0,
        enabled_streams: 0,
        running_streams: 0,
        error_streams: 0,
        total_routes: 0,
        enabled_routes: 0,
      },
      streams: [],
      routes: [],
      destinations: [],
      problems: [],
      updated_at: new Date().toISOString(),
    })
    const destinationsApi = await import('../../api/gdcDestinations')
    const saved = await destinationsApi.fetchDestinationsList()
    if (!saved?.length) throw new Error('Missing saved destinations in test fixture')
    vi.mocked(destinationsApi.fetchDestinationsList).mockResolvedValueOnce(
      saved.map((row) => ({ ...row, enabled: false })),
    )

    render(<MemoryRouter><main><DashboardOverview /></main></MemoryRouter>)
    const empty = await within(mainRegion()).findByTestId('dashboard-empty-state')
    await waitFor(() => {
      expect(within(empty).getByTestId('dashboard-first-flow-destination-state'))
        .toHaveTextContent('none enabled')
    })
    expect(within(empty).getByTestId('dashboard-first-flow-next')).toHaveAttribute('href', '/destinations')
    expect(within(empty).queryByRole('link', { name: 'Open Stream Wizard from setup checklist' }))
      .not.toBeInTheDocument()
  })

  it('fails closed on a malformed Connector catalog item instead of crashing first-run guidance', async () => {
    const snapshotApi = await import('../../api/operationalSnapshot')
    const baseline = await snapshotApi.getOperationalSnapshot()
    if (!baseline) throw new Error('Missing operational snapshot fixture')
    vi.mocked(snapshotApi.getOperationalSnapshot).mockResolvedValueOnce({
      ...baseline,
      global: { ...baseline.global, total_streams: 0, enabled_streams: 0, running_streams: 0, error_streams: 0,
        total_routes: 0, enabled_routes: 0 },
      streams: [], routes: [], destinations: [], problems: [],
      updated_at: new Date().toISOString(),
    })
    const connectorsApi = await import('../../api/gdcConnectors')
    vi.mocked(connectorsApi.fetchConnectorsList).mockResolvedValueOnce(
      [null] as unknown as Awaited<ReturnType<typeof connectorsApi.fetchConnectorsList>>,
    )

    render(<MemoryRouter><main><DashboardOverview /></main></MemoryRouter>)
    const firstRun = await within(mainRegion()).findByTestId('dashboard-empty-state')
    await waitFor(() => {
      expect(within(firstRun).getByTestId('dashboard-first-flow-source-state'))
        .toHaveTextContent('Not verified')
    })
    expect(within(firstRun).getByTestId('dashboard-first-flow-next')).toHaveAttribute('href', '/connectors')
    expect(within(firstRun).queryByRole('link', { name: 'Open Stream Wizard from setup checklist' }))
      .not.toBeInTheDocument()
  })

  it('does not misrepresent an unavailable snapshot as a fresh install or healthy status', async () => {
    const snap = await import('../../api/operationalSnapshot')
    vi.mocked(snap.getOperationalSnapshot).mockResolvedValueOnce(null)
    const user = userEvent.setup()

    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )
    expect(await within(mainRegion()).findByTestId('dashboard-load-error')).toHaveTextContent(/operational snapshot/i)
    const unavailable = await within(mainRegion()).findByTestId('dashboard-snapshot-unavailable')
    expect(within(unavailable).getByText(/Stream count, health and delivery status have not been verified/i)).toBeInTheDocument()
    expect(within(mainRegion()).queryByTestId('dashboard-empty-state')).not.toBeInTheDocument()
    expect(within(mainRegion()).queryByTestId('dashboard-first-level')).not.toBeInTheDocument()

    await user.click(within(unavailable).getByRole('button', { name: 'Retry status' }))
    expect(await within(mainRegion()).findByTestId('dashboard-first-level')).toBeInTheDocument()
    expect(within(mainRegion()).queryByTestId('dashboard-snapshot-unavailable')).not.toBeInTheDocument()
  })

  it('allows manual refresh from the toolbar', async () => {
    const user = userEvent.setup()
    const rt = await import('../../api/gdcRuntime')
    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )
    await within(mainRegion()).findByTestId('dashboard-first-level')
    const before = vi.mocked(rt.fetchRuntimeDashboardSummary).mock.calls.length
    await user.click(screen.getByRole('button', { name: /Refresh dashboard data now/i }))
    await waitFor(() => {
      expect(vi.mocked(rt.fetchRuntimeDashboardSummary).mock.calls.length).toBeGreaterThan(before)
    })
  })

  it('does not render removed operations center widgets', async () => {
    render(
      <MemoryRouter>
        <main>
          <DashboardOverview />
        </main>
      </MemoryRouter>,
    )
    await within(mainRegion()).findByTestId('dashboard-first-level')
    expect(screen.queryByTestId('ops-incident-summary')).not.toBeInTheDocument()
    expect(screen.queryByTestId('ops-why-panel')).not.toBeInTheDocument()
    expect(screen.queryByTestId('ops-action-panel')).not.toBeInTheDocument()
    expect(screen.queryByText('Operations Center')).not.toBeInTheDocument()
  })
})
