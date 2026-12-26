import { useState } from 'react'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { StreamRuntimeDetailPage } from './stream-runtime-detail-page'
import { getUrl, jsonResponse } from '../../test/fetchMock'
import * as gdcRuntime from '../../api/gdcRuntime'
import * as gdcBackfill from '../../api/gdcBackfill'
import * as streamGovernanceSnapshot from '../../lib/stream-governance-snapshot'
import { setDisplayTimezoneCache } from '../../lib/display-timezone-cache'
import { formatPlatformTimestamp } from '../../lib/platform-timestamps'
import {
  persistRuntimeRefreshEvery,
  persistStreamRuntimeMetricsAutoRefresh,
} from '../../localPreferences'
import {
  notifyStreamGovernanceChanged,
  STREAM_GOVERNANCE_CHANGED_EVENT,
} from '../../lib/stream-governance-events'

const { mockFetchStreamById } = vi.hoisted(() => ({
  mockFetchStreamById: vi.fn(async (id: number) => ({
    id,
    name: `Stream ${id}`,
    stream_type: 'HTTP_API_POLLING',
    connector_id: 1,
  })),
}))

vi.mock('../../api/gdcStreams', () => ({
  fetchStreamById: mockFetchStreamById,
}))

vi.mock('../../api/gdcConnectors', () => ({
  fetchConnectorById: vi.fn(async () => null),
}))

vi.mock('../../api/gdcBackfill', () => ({
  replayStreamBackfill: vi.fn(),
}))

vi.mock('../../api/gdcRuntimePipelineDebug', () => ({
  runStreamPipelineDebug: vi.fn(async () => ({
    stream_id: 42,
    raw_event: null,
    mapped_event: null,
    enriched_event: null,
    formatted_payload: null,
    routes: [],
    warnings: [],
    errors: [],
  })),
}))

vi.mock('../../utils/mappingSourceSample', () => ({
  fetchMappingSourceSample: vi.fn(async () => ({
    ok: false,
    sourceType: 'HTTP_API_POLLING',
    rawPayload: null,
    treeDocument: {},
    unionSchema: null,
    extractedEvents: [],
    eventArrayPath: '',
    eventRootPath: '',
    sampleEventIndex: 0,
    message: 'No sample',
    recordsLabel: '—',
    fetchedAt: '',
  })),
}))

const emptyMetrics = {
  stream: {
    id: 42,
    name: 'Stream 42',
    status: 'RUNNING',
    last_run_at: null,
    last_success_at: null,
    last_error_at: null,
    last_checkpoint: null,
  },
  kpis: {
    events_last_hour: 0,
    delivered_last_hour: 0,
    failed_last_hour: 0,
    delivery_success_rate: 100,
    avg_latency_ms: 0,
    max_latency_ms: 0,
    error_rate: 0,
  },
  events_over_time: [] as [],
  route_health: [] as [],
  checkpoint_history: [] as [],
  recent_runs: [] as [],
  route_runtime: [] as [],
  recent_route_errors: [] as [],
}

function streamRuntimeMetricsFixture(params?: { snapshot_id?: string }) {
  const snapshot_id = params?.snapshot_id?.trim() || '2026-01-02T00:00:00Z'
  return {
    snapshot_id,
    generated_at: snapshot_id,
    stream: {
      id: 42,
      name: 'Stream 42',
      status: 'RUNNING',
      last_run_at: null,
      last_success_at: null,
      last_error_at: null,
      last_checkpoint: null,
    },
    kpis: {
      events_last_hour: 0,
      delivered_last_hour: 0,
      failed_last_hour: 0,
      delivery_success_rate: 100,
      avg_latency_ms: 0,
      max_latency_ms: 0,
      error_rate: 0,
    },
    events_over_time: [],
    route_health: [
      {
        route_id: 101,
        destination_name: 'Stellar Syslog',
        destination_type: 'SYSLOG_UDP',
        enabled: true,
        success_count: 1,
        failed_count: 0,
        last_success_at: null,
        last_failure_at: null,
        avg_latency_ms: 0,
        failure_policy: 'RETRY_AND_BACKOFF',
        last_error_message: null,
      },
    ],
    checkpoint_history: [],
    recent_runs: [],
    route_runtime: [],
    recent_route_errors: [],
  }
}

/** Same base metrics, but with events and deliveries observed in the window (source/mapping evidence). */
function observedStreamRuntimeMetricsFixture(params?: { snapshot_id?: string }) {
  const base = streamRuntimeMetricsFixture(params)
  return { ...base, kpis: { ...base.kpis, events_last_hour: 12, delivered_last_hour: 12 } }
}

vi.mock('../../api/gdcRuntime', () => ({
  fetchStreamRuntimeTimeline: vi.fn(async () => null),
  fetchStreamRuntimeStats: vi.fn(async () => null),
  fetchStreamRuntimeHealth: vi.fn(async () => null),
  fetchStreamRuntimeStatsHealth: vi.fn(async () => ({ stats: null, health: null })),
  invalidateStreamRuntimeReadCache: vi.fn(),
  fetchStreamCheckpointHistory: vi.fn(async () => null),
  searchRuntimeDeliveryLogs: vi.fn(async () => null),
  fetchStreamWebhookIngestObservability: vi.fn(async () => null),
  metricsWindowSeconds: (window: string) => {
    const seconds: Record<string, number> = { '15m': 900, '1h': 3600, '6h': 21600, '24h': 86400 }
    return seconds[window] ?? 3600
  },
  fetchStreamRuntimeMetrics: vi.fn(async (_id: number, _window: string, params?: { snapshot_id?: string }) =>
    streamRuntimeMetricsFixture(params),
  ),
  saveRuntimeRouteEnabledState: vi.fn(async () => null),
  fetchRuntimeRunTrace: vi.fn(async () => null),
  runStreamOnce: vi.fn(async () => ({
    stream_id: 42,
    outcome: 'completed',
    message: null,
    extracted_event_count: 1,
    mapped_event_count: 1,
    enriched_event_count: 1,
    delivered_batch_event_count: 1,
    checkpoint_updated: true,
    transaction_committed: true,
  })),
  startRuntimeStream: vi.fn(async () => null),
  stopRuntimeStream: vi.fn(async () => null),
}))

function emptyGovernanceSnapshot(
  overrides: Partial<streamGovernanceSnapshot.StreamGovernanceSnapshot> = {},
): streamGovernanceSnapshot.StreamGovernanceSnapshot {
  return {
    schemaDrift: null,
    sensitive: null,
    protection: null,
    policy: null,
    dynamicRouting: null,
    failover: null,
    replay: null,
    quarantine: null,
    ...overrides,
  }
}

function renderRuntimePage(streamId: string) {
  return render(
    <MemoryRouter initialEntries={[`/streams/${streamId}/runtime`]}>
      <Routes>
        <Route path="/streams/:streamId/runtime" element={<StreamRuntimeDetailPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('StreamRuntimeDetailPage invalid route identity', () => {
  it.each(['-1', '2%00', '0', '99999999999999999'])('rejects invalid stream id %s before loading runtime data', async (id) => {
    mockFetchStreamById.mockClear()
    renderRuntimePage(id)
    expect(await screen.findByText('Stream unavailable')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Back to Streams' })).toBeInTheDocument()
    expect(mockFetchStreamById).not.toHaveBeenCalled()
  })
})

describe('StreamRuntimeDetailPage routes section', () => {
  it('shows connected destination fields for stream routes', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = getUrl(input)
        const path = url.split('?')[0]
        const pathname = path.startsWith('http')
          ? (() => {
              try {
                return new URL(path).pathname
              } catch {
                return path
              }
            })()
          : path
        if (pathname === '/api/v1/routes' || pathname === '/api/v1/routes/') {
          return jsonResponse([
            {
              id: 101,
              stream_id: 42,
              destination_id: 201,
              failure_policy: 'RETRY_AND_BACKOFF',
              enabled: true,
            },
          ])
        }
        if (pathname === '/api/v1/destinations' || pathname === '/api/v1/destinations/') {
          return jsonResponse([
            {
              id: 201,
              name: 'Stellar Syslog',
              destination_type: 'SYSLOG_UDP',
              config_json: { host: '192.168.1.10', port: 514, protocol: 'udp' },
              rate_limit_json: {},
              enabled: true,
              streams_using_count: 1,
              routes: [{ route_id: 101, stream_id: 42, stream_name: 'Stream 42' }],
            },
          ])
        }
        return jsonResponse({ items: [] })
      }),
    )

    const user = userEvent.setup()
    renderRuntimePage('42')

    await user.click(await screen.findByTestId('stream-detail-tab-audit'))
    expect(await screen.findByTestId('stream-runtime-health-extension')).toBeInTheDocument()
    expect(await screen.findByRole('heading', { name: /Delivery paths · Operational/i })).toBeInTheDocument()
    expect(screen.getByText(/Committed delivery records · 1h aggregates/i)).toBeInTheDocument()
    expect(await screen.findByText('Stellar Syslog')).toBeInTheDocument()
    expect(screen.getByText(/SYSLOG_UDP/)).toBeInTheDocument()
    expect(screen.getByText('RETRY_AND_BACKOFF')).toBeInTheDocument()
    expect(screen.getByText('On')).toBeInTheDocument()
  })

  it('shows empty-state text when stream has no routes', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementationOnce(
      async (_id, _window, params) => ({
        ...streamRuntimeMetricsFixture(params),
        route_health: [],
        route_runtime: [],
        stream: emptyMetrics.stream,
        kpis: emptyMetrics.kpis,
      }),
    )
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = getUrl(input)
        const path = url.split('?')[0]
        const pathname = path.startsWith('http')
          ? (() => {
              try {
                return new URL(path).pathname
              } catch {
                return path
              }
            })()
          : path
        if (pathname === '/api/v1/routes' || pathname === '/api/v1/routes/') return jsonResponse([])
        if (pathname === '/api/v1/destinations' || pathname === '/api/v1/destinations/') return jsonResponse([])
        return jsonResponse({ items: [] })
      }),
    )

    const user = userEvent.setup()
    renderRuntimePage('42')

    await user.click(await screen.findByTestId('stream-detail-tab-audit'))
    expect(await screen.findByText('No routes for this stream')).toBeInTheDocument()
    expect(screen.getByText(/Connect a destination from the stream workflow/i)).toBeInTheDocument()
  })
})

describe('StreamRuntimeDetailPage webhook receiver', () => {
  it('shows push ingest panel without checkpoint wording', async () => {
    mockFetchStreamById.mockResolvedValueOnce({
      id: 42,
      name: 'Webhook Stream',
      connector_id: 1,
      source_id: 1,
      stream_type: 'WEBHOOK_RECEIVER',
      status: 'RUNNING',
      enabled: true,
      polling_interval: 60,
    })
    vi.mocked(gdcRuntime.fetchStreamWebhookIngestObservability).mockResolvedValue({
      stream_id: 42,
      stream_status: 'RUNNING',
      source_enabled: true,
      stream_enabled: true,
      receiver_key: 'rx-42',
      receiver_path: '/api/v1/ingest/webhook/rx-42',
      webhook_auth_mode: 'no_auth',
      window: '1h',
      window_start: '2026-05-21T10:00:00Z',
      window_end: '2026-05-21T11:00:00Z',
      ingest_attempts: 2,
      successful_deliveries: 2,
      failed_deliveries: 0,
      auth_failures: 0,
      malformed_payload_count: 0,
      recent_ingest: { at: null, outcome: 'none', stage: null, message: null, run_id: null },
      recent_logs: [],
    })

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = getUrl(input)
        const path = url.split('?')[0]
        const pathname = path.startsWith('http')
          ? (() => {
              try {
                return new URL(path).pathname
              } catch {
                return path
              }
            })()
          : path
        if (pathname === '/api/v1/routes' || pathname === '/api/v1/routes/') return jsonResponse([])
        if (pathname === '/api/v1/destinations' || pathname === '/api/v1/destinations/') return jsonResponse([])
        return jsonResponse({ items: [] })
      }),
    )

    const user = userEvent.setup()
    renderRuntimePage('42')
    await user.click(await screen.findByTestId('stream-detail-tab-audit'))
    expect(await screen.findByTestId('webhook-receiver-runtime-panel')).toBeInTheDocument()
    await waitFor(() => {
      expect(screen.getByTestId('webhook-metric-ingest-attempts')).toHaveTextContent('2')
    })
    expect(screen.queryByRole('heading', { name: /Checkpoint trace/i })).not.toBeInTheDocument()
    expect(screen.queryByText(/Last Checkpoint/i)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Checkpoint$/i })).not.toBeInTheDocument()
  })
})

describe('StreamRuntimeDetailPage backfill modal', () => {
  it.each([
    { status: 'COMPLETED', summary: { status: 'completed', sent: 2, failed: 0, skipped: 0 }, error: null },
    { status: 'FAILED', summary: null, error: 'Replay source unavailable' },
    {
      status: 'FAILED',
      summary: { status: 'failed', sent: 0, failed: 0, held: 3, skipped: 0 },
      error: 'Nothing was delivered. A policy kept the events back on 1 Route(s); see Quarantine and Violations in Governance.',
    },
    { status: 'RUNNING', summary: null, error: null },
    { status: 'CANCELLED', summary: null, error: null },
  ])('shows replay job $status even without a delivery summary', async ({ status, summary, error }) => {
    const user = userEvent.setup()
    vi.mocked(gdcBackfill.replayStreamBackfill).mockResolvedValue({
      id: 99,
      stream_id: 42,
      source_type: 'HTTP_API_POLLING',
      status,
      backfill_mode: 'TIME_RANGE_REPLAY',
      requested_by: 'test',
      created_at: '2026-05-12T12:00:00Z',
      started_at: '2026-05-12T12:00:01Z',
      completed_at: status === 'COMPLETED' || status === 'CANCELLED' ? '2026-05-12T12:00:02Z' : null,
      failed_at: status === 'FAILED' ? '2026-05-12T12:00:02Z' : null,
      source_config_snapshot_json: {},
      checkpoint_snapshot_json: null,
      runtime_options_json: {},
      progress_json: {},
      error_summary: error,
      delivery_summary_json: summary,
    })

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = getUrl(input)
        const path = url.split('?')[0]
        const pathname = path.startsWith('http')
          ? (() => {
              try {
                return new URL(path).pathname
              } catch {
                return path
              }
            })()
          : path
        if (pathname === '/api/v1/streams/42' || pathname.endsWith('/streams/42')) {
          return jsonResponse({
            id: 42,
            name: 'Stream 42',
            connector_id: 1,
            source_id: 1,
            stream_type: 'HTTP_API_POLLING',
            status: 'RUNNING',
            enabled: true,
            polling_interval: 60,
          })
        }
        if (pathname === '/api/v1/routes' || pathname === '/api/v1/routes/') {
          return jsonResponse([
            {
              id: 101,
              stream_id: 42,
              destination_id: 201,
              failure_policy: 'LOG_AND_CONTINUE',
              enabled: true,
            },
          ])
        }
        if (pathname === '/api/v1/destinations' || pathname === '/api/v1/destinations/') {
          return jsonResponse([
            {
              id: 201,
              name: 'Dest',
              destination_type: 'WEBHOOK_POST',
              config_json: { url: 'https://x.example/hook' },
              rate_limit_json: {},
              enabled: true,
              streams_using_count: 1,
              routes: [],
            },
          ])
        }
        return jsonResponse({ items: [] })
      }),
    )

    renderRuntimePage('42')
    await user.click(await screen.findByTestId('stream-detail-tab-audit'))

    await user.click(screen.getByTestId('stream-run-backfill-open'))
    expect(screen.getByTestId('stream-backfill-modal')).toBeInTheDocument()

    await user.click(screen.getByTestId('stream-backfill-submit'))
    expect(await screen.findByTestId('stream-backfill-live-confirm-dialog')).toBeInTheDocument()
    await user.click(screen.getByTestId('stream-backfill-live-confirm-dialog-confirm'))
    expect(gdcBackfill.replayStreamBackfill).toHaveBeenCalled()
    const result = within(await screen.findByTestId('stream-backfill-result'))
    expect(result.getByText(status, { exact: true })).toBeInTheDocument()
    if (summary) {
      expect(result.getByText('Sent').closest('li')).toHaveTextContent(String(summary.sent))
      expect(result.getByText('Failed').closest('li')).toHaveTextContent('0')
      // F-1606: a policy hold is named, not counted as a failure.
      expect(result.queryAllByText('Held by policy')).toHaveLength('held' in summary ? 2 : 0)
    } else {
      expect(result.getByText('Delivery summary unavailable.')).toBeInTheDocument()
      expect(result.queryByText('Sent', { exact: true })).not.toBeInTheDocument()
    }
    if (error) expect(result.getByText(error)).toBeInTheDocument()
  })
})

describe('StreamRuntimeDetailPage M17.2 layout', () => {
  afterEach(() => {
    localStorage.removeItem('gdc-platform-persona')
  })

  it('hides governance drawer for Connector Operator persona (M17.4)', async () => {
    localStorage.setItem('gdc-platform-persona', 'connector')
    renderRuntimePage('42')
    await screen.findByTestId('stream-monitoring-status-strip')
    expect(screen.queryByTestId('stream-governance-drawer')).not.toBeInTheDocument()
  })

  it('shows status-first layout with governance drawer for Governance Operator', async () => {
    const user = userEvent.setup()
    localStorage.setItem('gdc-platform-persona', 'governance')
    renderRuntimePage('42')
    const statusStrip = await screen.findByTestId('stream-monitoring-status-strip')
    expect(statusStrip).toBeInTheDocument()
    expect(statusStrip).toHaveTextContent('Ingest Rate')
    expect(statusStrip).toHaveTextContent('Delivery Rate')
    expect(statusStrip).toHaveTextContent('Success Rate')
    expect(statusStrip).toHaveTextContent('Last Event')
    expect(screen.getByTestId('stream-flow-timeline')).toBeInTheDocument()
    expect(screen.getByTestId('stream-recent-events-panel')).toBeInTheDocument()
    await user.click(screen.getByTestId('stream-detail-tab-audit'))
    expect(screen.getByTestId('stream-governance-drawer')).toBeInTheDocument()
    expect(screen.queryByTestId('schema-drift-panel')).not.toBeInTheDocument()
    await user.click(screen.getByTitle('Open Governance drawer'))
    expect(screen.getByTestId('stream-governance-drawer-workspace-link')).toHaveAttribute(
      'href',
      '/governance/workspace?stream_id=42',
    )
  })

  it('renders six-tab stream runtime shell', async () => {
    renderRuntimePage('42')
    expect(await screen.findByTestId('stream-detail-tabs')).toBeInTheDocument()
    expect(screen.getByTestId('stream-detail-tab-overview')).toBeInTheDocument()
    expect(screen.getByTestId('stream-detail-tab-metrics')).toBeInTheDocument()
    expect(screen.getByTestId('stream-detail-tab-events')).toBeInTheDocument()
    expect(screen.getByTestId('stream-detail-tab-schema')).toBeInTheDocument()
    expect(screen.getByTestId('stream-detail-tab-violations')).toBeInTheDocument()
    expect(screen.getByTestId('stream-detail-tab-audit')).toBeInTheDocument()
    expect(screen.getByTestId('stream-runtime-governance-workspace-link')).toHaveAttribute(
      'href',
      '/governance/workspace?stream_id=42',
    )
    expect(screen.getByTestId('stream-recent-issues-panel')).toBeInTheDocument()
    expect(screen.getByTestId('stream-why-panel')).toBeInTheDocument()
    expect(screen.getByTestId('stream-information-panel')).toBeInTheDocument()
  })

  it('distinguishes an unavailable runtime timeline from genuine zero recent events', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockResolvedValueOnce(null)
    const user = userEvent.setup()
    renderRuntimePage('42')
    const compact = await screen.findByTestId('stream-recent-events-panel')
    expect(await within(compact).findByText(/Recent timeline unavailable/)).toBeInTheDocument()
    expect(compact).not.toHaveTextContent('No recent events.')
    await user.click(screen.getByTestId('stream-detail-tab-events'))
    const full = screen.getByTestId('stream-recent-events-panel')
    expect(full).toHaveTextContent('Recent timeline unavailable')
    expect(within(full).getByRole('link', { name: 'View all logs' })).toHaveAttribute(
      'href', '/logs?stream_id=42',
    )
    expect(full).not.toHaveTextContent('No recent events.')
  })

  it('shows a real empty timeline as zero recent events, not an API failure', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockResolvedValueOnce({
      stream_id: 42, total: 0, items: [],
    })
    renderRuntimePage('42')
    const panel = await screen.findByTestId('stream-recent-events-panel')
    await waitFor(() => expect(gdcRuntime.fetchStreamRuntimeTimeline).toHaveBeenCalled())
    expect(await within(panel).findByText('No recent events.')).toBeInTheDocument()
    expect(panel).not.toHaveTextContent('Recent timeline unavailable')
  })

  it('lets operators investigate a modern route_runtime-only path with no legacy route_health row', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockResolvedValueOnce(null)
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementationOnce(async (_id, _window, params) => ({
      ...streamRuntimeMetricsFixture(params),
      route_health: [],
      route_runtime: [{
        route_id: 501,
        destination_id: 601,
        destination_name: 'Modern SIEM',
        destination_type: 'SYSLOG_UDP',
        enabled: false,
        route_status: 'DISABLED',
        success_rate: 0,
        events_last_hour: 2,
        delivered_last_hour: 0,
        failed_last_hour: 2,
        avg_latency_ms: 100,
        p95_latency_ms: 100,
        max_latency_ms: 100,
        eps_current: 0,
        retry_count_last_hour: 1,
        last_success_at: null,
        last_failure_at: '2026-10-11T09:00:00Z',
        last_error_message: 'Gateway transport error',
        last_error_code: 'TIMEOUT',
        failure_policy: 'RETRY_AND_BACKOFF',
        connectivity_state: 'DISABLED',
        disable_reason: 'Paused by operator',
        latency_trend: [],
        success_rate_trend: [],
      }],
    }))
    const user = userEvent.setup()
    renderRuntimePage('42')
    const panel = await screen.findByTestId('stream-recent-events-panel')
    const selector = await within(panel).findByLabelText('Filter recent events by Route')
    await user.selectOptions(selector, '501')
    const evidence = within(panel).getByRole('region', { name: 'Selected Route evidence' })
    expect(evidence).toHaveTextContent('Route #501')
    expect(evidence).toHaveTextContent('Last reported Route state: Disabled')
    expect(evidence).toHaveTextContent('Metrics-reported failed attempts (last hour): 2')
    expect(evidence).toHaveTextContent('Destination Modern SIEM')
    expect(evidence).toHaveTextContent('Timeline sample unavailable · Route event count not verified')
    expect(evidence).toHaveTextContent('Gateway outcome not verified in this sample')
    expect(within(evidence).getByRole('link', { name: 'Inspect recorded Route failures' })).toHaveAttribute(
      'href', '/logs?route_id=501&stream_id=42&status=failed',
    )
    expect(within(evidence).getByRole('link', { name: 'Analyze Route failure trend (24h)' })).toHaveAttribute(
      'href', '/monitoring/analytics?window=24h&stream_id=42&route_id=501',
    )
  })

  it('lets operators inspect a Route reported by Metrics even with no recent Route event', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockResolvedValueOnce(null)
    const user = userEvent.setup()
    renderRuntimePage('42')
    const panel = await screen.findByTestId('stream-recent-events-panel')
    const selector = await within(panel).findByLabelText('Filter recent events by Route')
    expect(within(selector).getByRole('option', { name: /^Route #101 — Stellar Syslog/ })).toBeInTheDocument()
    await user.selectOptions(selector, '101')
    expect(within(panel).getByRole('region', { name: 'Selected Route evidence' })).toHaveTextContent(
      'Gateway outcome not verified in this sample',
    )
    expect(within(panel).getByRole('link', { name: 'View all →' })).toHaveAttribute(
      'href', '/logs?route_id=101&stream_id=42',
    )
  })

  it('never carries prior-window Route metrics into a newly requested time range', async () => {
    const user = userEvent.setup()
    let resolve24h!: (metrics: ReturnType<typeof streamRuntimeMetricsFixture>) => void
    const pending24h = new Promise<ReturnType<typeof streamRuntimeMetricsFixture>>((resolve) => {
      resolve24h = resolve
    })
    const metricWithFailures = (
      params: { snapshot_id?: string } | undefined,
      failedCount: number,
    ) => {
      const base = streamRuntimeMetricsFixture(params)
      return {
        ...base,
        metrics_window_seconds: failedCount === 13 ? 3600 : 86400,
        route_health: base.route_health.map((row) => ({ ...row, failed_count: failedCount })),
      }
    }
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementation(async (_id, window, params) => {
      if (window === '24h') return pending24h
      return metricWithFailures(params, 13)
    })
    renderRuntimePage('42')
    const panel = await screen.findByTestId('stream-recent-events-panel')
    const selector = await within(panel).findByLabelText('Filter recent events by Route')
    await user.selectOptions(selector, '101')
    expect(within(panel).getByText('Metrics-reported failed attempts: 13')).toBeInTheDocument()

    await user.selectOptions(screen.getByTestId('stream-runtime-time-range'), '24h')
    await waitFor(() => expect(gdcRuntime.fetchStreamRuntimeMetrics).toHaveBeenCalledWith(
      42, '24h', expect.any(Object), expect.any(Object),
    ))
    expect(panel).not.toHaveTextContent('Metrics-reported failed attempts: 13')

    resolve24h(metricWithFailures(undefined, 2))
    const reloadedSelector = await within(panel).findByLabelText('Filter recent events by Route')
    await user.selectOptions(reloadedSelector, '101')
    expect(await within(panel).findByText('Metrics-reported failed attempts: 2')).toBeInTheDocument()
  })

  it('retains the actual selected Route investigation across Overview and Events tabs', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockResolvedValueOnce({
      stream_id: 42,
      total: 2,
      items: [
        {
          id: 1001,
          created_at: '2026-10-11T09:00:00Z',
          stream_id: 42,
          route_id: 17,
          destination_id: 71,
          run_id: 'run-17-observed',
          stage: 'route_send_failed',
          level: 'ERROR',
          status: 'FAILED',
          message: 'Gateway route 17 failure',
          error_code: 'TIMEOUT',
          retry_count: 0,
          http_status: null,
          latency_ms: 22,
        },
        {
          id: 1002,
          created_at: '2026-10-11T09:01:00Z',
          stream_id: 42,
          route_id: 23,
          destination_id: 73,
          run_id: 'run-23-observed',
          stage: 'route_send_success',
          level: 'INFO',
          status: 'SUCCESS',
          message: 'Gateway route 23 success',
          error_code: null,
          retry_count: 0,
          http_status: null,
          latency_ms: 13,
        },
      ],
    })
    const user = userEvent.setup()
    renderRuntimePage('42')
    const compact = await screen.findByTestId('stream-recent-events-panel')
    const picker = await within(compact).findByLabelText('Filter recent events by Route')
    await user.selectOptions(picker, '17')
    expect(within(compact).getByRole('region', { name: 'Selected Route evidence' })).toHaveTextContent('Route #17')

    await user.click(screen.getByTestId('stream-detail-tab-events'))
    const detailed = await screen.findByTestId('stream-recent-events-panel')
    expect(within(detailed).getByLabelText('Filter recent events by Route')).toHaveValue('17')
    expect(within(detailed).getByRole('region', { name: 'Selected Route evidence' })).toHaveTextContent('Gateway failure records: 1')
    expect(within(detailed).getByRole('link', { name: 'View all logs' })).toHaveAttribute(
      'href', '/logs?route_id=17&stream_id=42',
    )

    await user.click(screen.getByTestId('stream-detail-tab-overview'))
    const returned = await screen.findByTestId('stream-recent-events-panel')
    expect(within(returned).getByLabelText('Filter recent events by Route')).toHaveValue('17')
    expect(within(returned).getByRole('link', { name: 'View all →' })).toHaveAttribute(
      'href', '/logs?route_id=17&stream_id=42',
    )
  })

  it('ignores an API Metrics or Timeline response scoped to a different Stream identity', async () => {
    let resolveMetrics!: (value: Awaited<ReturnType<typeof gdcRuntime.fetchStreamRuntimeMetrics>>) => void
    const metricsPending = new Promise<Awaited<ReturnType<typeof gdcRuntime.fetchStreamRuntimeMetrics>>>(
      (resolve) => { resolveMetrics = resolve },
    )
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementationOnce(async () => metricsPending)
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockResolvedValueOnce({
      stream_id: 99, // bad identity: requested Stream 42
      total: 1,
      items: [{
        id: 401,
        created_at: '2026-10-11T06:00:00Z',
        stream_id: 99,
        route_id: 91,
        destination_id: 88,
        run_id: 'other-stream-run',
        stage: 'route_send_failed',
        level: 'ERROR',
        status: 'FAILED',
        message: 'Another Stream route failure',
        error_code: 'TIMEOUT',
        retry_count: 0,
        http_status: null,
        latency_ms: 9,
      }],
    })
    renderRuntimePage('42')
    await waitFor(() => expect(gdcRuntime.fetchStreamRuntimeMetrics).toHaveBeenCalled())
    const mismatched = streamRuntimeMetricsFixture()
    await act(async () => {
      resolveMetrics({
        ...mismatched,
        stream: { ...mismatched.stream, id: 99 },
      })
    })
    const panel = screen.getByTestId('stream-recent-events-panel')
    expect(within(panel).queryByLabelText('Filter recent events by Route')).not.toBeInTheDocument()
    expect(panel).not.toHaveTextContent('Another Stream route failure')
    expect(within(panel).getByRole('link', { name: 'View all →' })).toHaveAttribute(
      'href', '/logs?stream_id=42',
    )
  })

  it('does not carry pending previous-Stream route evidence into a new Stream investigation', async () => {
    const neverResolveTimeline = new Promise<null>(() => {})
    const neverResolveMetrics = new Promise<null>(() => {})
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockImplementation(async (id) => {
      if (id !== 42) return neverResolveTimeline
      return {
        stream_id: 42,
        total: 1,
        items: [{
          id: 9001,
          created_at: '2026-10-11T07:00:00Z',
          stream_id: 42,
          route_id: 17,
          destination_id: 71,
          run_id: 'run-stream-42-only',
          stage: 'route_send_failed',
          level: 'ERROR',
          status: 'FAILED',
          message: 'Stream 42 old Route 17 gateway timeout',
          error_code: 'TIMEOUT',
          retry_count: 0,
          http_status: null,
          latency_ms: 42,
        }],
      }
    })
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementation(async (id, _window, params) =>
      id === 42 ? streamRuntimeMetricsFixture(params) : neverResolveMetrics
    )
    function NavigateBetweenStreams() {
      const navigate = useNavigate()
      return <button type="button" onClick={() => navigate('/streams/99/runtime')}>Open Stream 99</button>
    }
    const user = userEvent.setup()
    render(
      <MemoryRouter initialEntries={['/streams/42/runtime']}>
        <NavigateBetweenStreams />
        <Routes>
          <Route path="/streams/:streamId/runtime" element={<StreamRuntimeDetailPage />} />
        </Routes>
      </MemoryRouter>,
    )
    const oldPanel = await screen.findByTestId('stream-recent-events-panel')
    expect(await within(oldPanel).findByLabelText('Filter recent events by Route')).toBeInTheDocument()
    expect(oldPanel).toHaveTextContent('Stream 42 old Route 17 gateway timeout')
    await user.selectOptions(within(oldPanel).getByLabelText('Filter recent events by Route'), '17')
    expect(within(oldPanel).getByRole('region', { name: 'Selected Route evidence' })).toHaveTextContent('Route #17')

    await user.click(screen.getByRole('button', { name: 'Open Stream 99' }))
    await screen.findByRole('heading', { name: 'Stream 99' })
    const newPanel = screen.getByTestId('stream-recent-events-panel')
    expect(within(newPanel).queryByLabelText('Filter recent events by Route')).not.toBeInTheDocument()
    expect(newPanel).not.toHaveTextContent('Stream 42 old Route 17 gateway timeout')
    expect(within(newPanel).getByRole('link', { name: 'View all →' })).toHaveAttribute('href', '/logs?stream_id=99')
  })

  it('does not carry a selected Route investigation into a different Stream', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockImplementation(async (id) => ({
      stream_id: Number(id),
      total: 1,
      items: [{
        id: 7000,
        created_at: '2026-10-11T09:00:00Z',
        stream_id: Number(id),
        route_id: 17, // intentionally same route number to catch stale cross-Stream scope
        destination_id: 71,
        run_id: 'run-source-switch',
        stage: 'route_send_failed',
        level: 'ERROR',
        status: 'FAILED',
        message: 'Observed route sample',
        error_code: 'TIMEOUT',
        retry_count: 0,
        http_status: null,
        latency_ms: 22,
      }],
    }))
    function Navigation() {
      const navigate = useNavigate()
      return <button type="button" onClick={() => navigate('/streams/99/runtime')}>Open different Stream</button>
    }
    const user = userEvent.setup()
    render(
      <MemoryRouter initialEntries={['/streams/42/runtime']}>
        <Navigation />
        <Routes>
          <Route path="/streams/:streamId/runtime" element={<StreamRuntimeDetailPage />} />
        </Routes>
      </MemoryRouter>,
    )
    const selector = await screen.findByLabelText('Filter recent events by Route')
    await user.selectOptions(selector, '17')
    expect(selector).toHaveValue('17')
    await user.click(screen.getByRole('button', { name: 'Open different Stream' }))
    await screen.findByRole('heading', { name: 'Stream 99' })
    const nextSelector = await screen.findByLabelText('Filter recent events by Route')
    expect(nextSelector).toHaveValue('all')
    expect(screen.queryByRole('region', { name: 'Selected Route evidence' })).not.toBeInTheDocument()
  })

  it('shows run history inside observability without placeholder tabs', async () => {
    const user = userEvent.setup()
    renderRuntimePage('42')
    await user.click(await screen.findByTestId('stream-detail-tab-audit'))
    expect(await screen.findByText('Run History')).toBeInTheDocument()
    expect(screen.getByTestId('stream-monitoring-observability')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Configuration' })).not.toBeInTheDocument()
    expect(screen.queryByText(/No additional tab-specific data/i)).not.toBeInTheDocument()
  })

  it('links real timeline Run IDs and labels unavailable counts without inventing delivery evidence', async () => {
    const actualRunId = 'run-20261011-confirmed'
    const event = (id: number, stage: string, time: string) => ({
      id,
      created_at: time,
      stream_id: 42,
      route_id: null,
      destination_id: null,
      run_id: actualRunId,
      stage,
      level: 'INFO',
      status: stage === 'run_complete' ? 'COMPLETED' : 'OK',
      message: stage,
      error_code: null,
      retry_count: 0,
      http_status: null,
      latency_ms: null,
    })
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockResolvedValueOnce({
      stream_id: 42,
      total: 3,
      items: [
        event(1, 'run_started', '2026-10-11T09:00:00Z'),
        event(2, 'source_fetch', '2026-10-11T09:00:01Z'),
        event(3, 'run_complete', '2026-10-11T09:02:00Z'),
      ],
    })
    const user = userEvent.setup()
    renderRuntimePage('42')
    await user.click(await screen.findByTestId('stream-detail-tab-audit'))
    const history = screen.getByRole('region', { name: 'Run history' })
    const link = await within(history).findByRole('link', { name: actualRunId })
    expect(link).toHaveAttribute('href', '/logs?stream_id=42&run_id=run-20261011-confirmed')
    const row = link.closest('tr')
    expect(row).not.toBeNull()
    expect(within(row!).getByText('Completed')).toBeInTheDocument()
    expect(within(row!).getAllByText('—')).toHaveLength(5)
    expect(screen.getByTestId('stream-run-history-timeline-basis')).toHaveTextContent(/not verified by runtime metrics/i)
    expect(within(history).queryByText(/^evt-/)).not.toBeInTheDocument()
  })

  it('explains unobserved Run history without calling the empty evidence healthy or complete', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockResolvedValueOnce(null)
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementationOnce(async (_id, _window, params) => ({
      ...streamRuntimeMetricsFixture(params),
      recent_runs: [],
    }))
    const user = userEvent.setup()
    renderRuntimePage('42')
    await user.click(await screen.findByTestId('stream-detail-tab-audit'))
    const history = screen.getByRole('region', { name: 'Run history' })
    const empty = await within(history).findByTestId('stream-run-history-unverified')
    expect(empty).toHaveTextContent('No run records verified in the loaded runtime evidence')
    expect(empty).toHaveTextContent('not proof that no runs occurred')
    expect(within(empty).getByRole('link', { name: 'Inspect Stream logs' })).toHaveAttribute(
      'href', '/logs?stream_id=42',
    )
  })

  it('does not show a verified Healthy chip in the violations pane without delivery outcomes', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockResolvedValueOnce(null)
    const user = userEvent.setup()
    renderRuntimePage('42')
    await user.click(await screen.findByTestId('stream-detail-tab-violations'))
    const issueRail = await screen.findByTestId('stream-issue-rail')
    await waitFor(() => {
      expect(issueRail).toHaveTextContent('Not verified')
      expect(issueRail).toHaveTextContent(/(Delivery outcomes not verified|Stream runtime status is not verified)/)
    })
    expect(within(issueRail).queryByText('Healthy')).not.toBeInTheDocument()
    expect(issueRail).not.toHaveTextContent('No active issues')
  })

  it('keeps the Recent Issues rail neutral without confirmed runtime or governance evidence', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockResolvedValueOnce(null)
    renderRuntimePage('42')
    const panel = await screen.findByTestId('stream-recent-issues-panel')
    await waitFor(() => {
      expect(panel).toHaveTextContent('Delivery outcomes not verified')
      expect(panel).toHaveTextContent('Schema drift summary not verified')
      expect(panel).toHaveTextContent('Sensitive findings summary not verified')
    })
    expect(panel).not.toHaveTextContent('No delivery failures')
    expect(panel.querySelectorAll('[data-evidence-status="unknown"]').length).toBeGreaterThanOrEqual(3)
    expect(within(panel).getByRole('link', { name: /View all/ })).toBeInTheDocument()
  })

  it('renders a no-events Metrics completion neutrally, without Partial warnings', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementationOnce(async (_id, _window, params) => ({
      ...streamRuntimeMetricsFixture(params),
      recent_runs: [{
        run_id: 'run-777',
        started_at: '2026-10-11T10:00:00Z',
        duration_ms: 0,
        status: 'NO_EVENTS',
        events: 0,
        delivered: 0,
        failed: 0,
      }],
    }))
    const user = userEvent.setup()
    renderRuntimePage('42')
    await user.click(await screen.findByTestId('stream-detail-tab-audit'))
    const history = screen.getByRole('region', { name: 'Run history' })
    const completionLabel = await within(history).findByText('Completion record run-777')
    const row = completionLabel.closest('tr')
    expect(row).not.toBeNull()
    expect(within(row!).getByText('No events')).toBeInTheDocument()
    expect(within(row!).queryByText('Partial')).not.toBeInTheDocument()
    expect(row).not.toHaveClass('bg-amber-500/[0.04]')
  })

  it('never deep-links a Metrics completion-record label as an exact run_id', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementationOnce(async (_id, _window, params) => ({
      ...streamRuntimeMetricsFixture(params),
      recent_runs: [{
        run_id: 'run-123456',
        started_at: '2026-10-11T10:00:00Z',
        duration_ms: 0,
        status: 'SUCCESS',
        events: 8,
        delivered: 7,
        failed: 1,
      }],
    }))
    const user = userEvent.setup()
    renderRuntimePage('42')
    await user.click(await screen.findByTestId('stream-detail-tab-audit'))
    const history = screen.getByRole('region', { name: 'Run history' })
    expect(await within(history).findByText('Completion record run-123456')).toBeInTheDocument()
    expect(within(history).queryByRole('link', { name: 'run-123456' })).not.toBeInTheDocument()
    expect(within(history).getByRole('link', { name: 'Browse completion logs' })).toHaveAttribute(
      'href', '/logs?stream_id=42&stage=run_complete',
    )
    expect(history).toHaveTextContent('8')
    expect(screen.getByTestId('stream-run-history-metrics-record-basis')).toHaveTextContent(/not verified run IDs/i)
    expect(within(history).getByRole('columnheader', { name: 'Observed At' })).toBeInTheDocument()
  })

  it('shows error state instead of monitoring shell when stream metadata fails to load', async () => {
    mockFetchStreamById.mockResolvedValueOnce(null)
    renderRuntimePage('42')
    expect(await screen.findByTestId('stream-runtime-load-error')).toBeInTheDocument()
    expect(screen.getByText(/Stream #42 was not found/i)).toBeInTheDocument()
    expect(screen.queryByTestId('stream-monitoring-status-strip')).not.toBeInTheDocument()
    expect(screen.queryByTestId('stream-detail-tabs')).not.toBeInTheDocument()
  })
})

describe('StreamRuntimeDetailPage lifecycle cleanup', () => {
  beforeEach(() => {
    mockFetchStreamById.mockImplementation(async (id: number) => ({
      id,
      name: `Stream ${id}`,
      stream_type: 'HTTP_API_POLLING',
      connector_id: 1,
    }))
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockResolvedValue(null)
    vi.mocked(gdcRuntime.fetchStreamRuntimeStatsHealth).mockResolvedValue({ stats: null, health: null })
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementation(
      async (_id, _window, params) => streamRuntimeMetricsFixture(params),
    )
    vi.spyOn(streamGovernanceSnapshot, 'fetchStreamGovernanceSnapshot').mockResolvedValue({
      schemaDrift: null,
      sensitive: null,
      protection: null,
      policy: null,
      dynamicRouting: null,
      failover: null,
      replay: null,
      quarantine: null,
    })
  })

  afterEach(() => {
    vi.useRealTimers()
    persistStreamRuntimeMetricsAutoRefresh(false)
    persistRuntimeRefreshEvery('off')
    setDisplayTimezoneCache({ userTimezone: null, platformDefaultTimezone: null })
  })

  it('runs initial runtime refresh once after stream metadata resolves', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockClear()
    vi.mocked(gdcRuntime.fetchStreamRuntimeStatsHealth).mockClear()
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockClear()
    vi.mocked(gdcRuntime.fetchStreamCheckpointHistory).mockClear()
    vi.mocked(gdcRuntime.fetchStreamRuntimeStats).mockClear()
    vi.mocked(gdcRuntime.fetchStreamRuntimeHealth).mockClear()
    const governanceSpy = vi.spyOn(streamGovernanceSnapshot, 'fetchStreamGovernanceSnapshot')

    renderRuntimePage('42')

    await waitFor(() => {
      expect(gdcRuntime.fetchStreamRuntimeTimeline).toHaveBeenCalledTimes(1)
    })
    expect(gdcRuntime.fetchStreamRuntimeStatsHealth).toHaveBeenCalledTimes(1)
    expect(gdcRuntime.fetchStreamRuntimeMetrics).toHaveBeenCalledTimes(1)
    expect(gdcRuntime.fetchStreamCheckpointHistory).not.toHaveBeenCalled()
    expect(gdcRuntime.fetchStreamRuntimeStats).not.toHaveBeenCalled()
    expect(gdcRuntime.fetchStreamRuntimeHealth).not.toHaveBeenCalled()

    await waitFor(() => {
      expect(governanceSpy).toHaveBeenCalledTimes(1)
    })
  })

  it('defers governance snapshot until after primary runtime refresh completes', async () => {
    let resolveTimeline!: (value: null) => void
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockClear()
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveTimeline = resolve
        }),
    )
    const governanceSpy = vi.spyOn(streamGovernanceSnapshot, 'fetchStreamGovernanceSnapshot').mockClear()

    renderRuntimePage('42')
    await waitFor(() => {
      expect(gdcRuntime.fetchStreamRuntimeTimeline).toHaveBeenCalled()
    })
    expect(governanceSpy).not.toHaveBeenCalled()

    resolveTimeline(null)
    await waitFor(() => {
      expect(governanceSpy).toHaveBeenCalledTimes(1)
    })
  })

  it('shows Stream creation time in the resolved explicit timezone, not an offset-stripped clock', async () => {
    setDisplayTimezoneCache({ userTimezone: 'UTC' })
    mockFetchStreamById.mockImplementationOnce(async (id) => ({
      id,
      name: `Stream ${id}`,
      connector_id: 1,
      stream_type: 'HTTP_API_POLLING',
      created_at: '2026-10-10T18:00:00+09:00',
    }))

    renderRuntimePage('42')
    const information = await screen.findByTestId('stream-information-panel')
    await waitFor(() => {
      expect(information).toHaveTextContent('2026-10-10 09:00 UTC')
    })
  })

  it('shows checkpoint history timestamps with their resolved time basis', async () => {
    setDisplayTimezoneCache({ userTimezone: 'UTC' })
    vi.mocked(gdcRuntime.fetchStreamCheckpointHistory).mockResolvedValueOnce({
      stream_id: 42,
      items: [{
        log_id: 1001,
        run_id: 'run-timestamp-probe',
        created_at: '2026-10-10T18:00:00+09:00',
        checkpoint_type: 'TIMESTAMP',
        update_reason: 'DELIVERY_SUCCEEDED',
        partial_success: false,
        checkpoint_after_preview: '123',
      }],
    })

    const user = userEvent.setup()
    renderRuntimePage('42')
    await user.click(await screen.findByTestId('stream-detail-tab-audit'))
    const trace = await screen.findByRole('region', { name: 'Sync position trace' })
    await waitFor(() => {
      expect(trace).toHaveTextContent('2026-10-10 09:00 UTC')
    })
  })

  it('uses the configured user timezone for the next scheduled run', async () => {
    const observedAt = new Date(Date.now() - 60_000).toISOString()
    const expectedNextAt = new Date(Date.parse(observedAt) + 3_600_000).toISOString()
    setDisplayTimezoneCache({ userTimezone: 'Pacific/Honolulu', platformDefaultTimezone: 'UTC' })
    mockFetchStreamById.mockImplementationOnce(async (id) => ({
      id,
      name: `Stream ${id}`,
      connector_id: 1,
      stream_type: 'HTTP_API_POLLING',
      status: 'RUNNING',
      polling_interval: 3600,
    }))
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementation(async (_id, _window, params) => {
      const response = streamRuntimeMetricsFixture(params)
      return { ...response, stream: { ...response.stream, last_run_at: observedAt } }
    })

    renderRuntimePage('42')
    const information = await screen.findByTestId('stream-information-panel')
    const expected = formatPlatformTimestamp(expectedNextAt, 'Pacific/Honolulu')
    await waitFor(() => {
      expect(information).toHaveTextContent('Next Run')
      expect(information).toHaveTextContent(expected)
    })
  })

  it('loads checkpoint history only when audit tab is selected', async () => {
    const user = userEvent.setup()
    vi.mocked(gdcRuntime.fetchStreamCheckpointHistory).mockClear()

    renderRuntimePage('42')
    await screen.findByTestId('stream-monitoring-status-strip')
    expect(gdcRuntime.fetchStreamCheckpointHistory).not.toHaveBeenCalled()

    await user.click(screen.getByTestId('stream-detail-tab-audit'))
    await waitFor(() => {
      expect(gdcRuntime.fetchStreamCheckpointHistory).toHaveBeenCalledTimes(1)
    })
  })

  it('reuses refresh-cycle snapshot_id for stats-health and metrics', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeStatsHealth).mockClear()
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockClear()

    renderRuntimePage('42')
    await waitFor(() => {
      expect(gdcRuntime.fetchStreamRuntimeStatsHealth).toHaveBeenCalledTimes(1)
      expect(gdcRuntime.fetchStreamRuntimeMetrics).toHaveBeenCalled()
    })

    const statsHealthSnapshot = vi.mocked(gdcRuntime.fetchStreamRuntimeStatsHealth).mock.calls[0]?.[3]?.snapshot_id
    const metricsSnapshot = vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mock.calls[0]?.[2]?.snapshot_id
    expect(statsHealthSnapshot).toBeTruthy()
    expect(metricsSnapshot).toBe(statsHealthSnapshot)
  })

  it('stops metrics auto-refresh polling after unmount', async () => {
    persistRuntimeRefreshEvery('10s')
    const { unmount } = renderRuntimePage('42')
    await waitFor(() => {
      expect(gdcRuntime.fetchStreamRuntimeMetrics).toHaveBeenCalled()
    })
    await screen.findByTestId('stream-monitoring-status-strip')
    const callsAfterMount = vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mock.calls.length
    expect(callsAfterMount).toBeGreaterThan(0)
    unmount()
    vi.useFakeTimers()
    await vi.advanceTimersByTimeAsync(90_000)
    expect(vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mock.calls.length).toBe(callsAfterMount)
  })

  it('skips stale refreshRuntimeData state updates after unmount', async () => {
    let resolveTimeline!: (value: null) => void
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockClear()
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveTimeline = resolve
        }),
    )
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockClear()
    const { unmount } = renderRuntimePage('42')
    await waitFor(() => {
      expect(gdcRuntime.fetchStreamRuntimeTimeline).toHaveBeenCalled()
    })
    expect(gdcRuntime.fetchStreamRuntimeMetrics).toHaveBeenCalled()
    unmount()
    resolveTimeline(null)
    await Promise.resolve()
    await Promise.resolve()
    expect(await screen.queryByTestId('stream-monitoring-status-strip')).not.toBeInTheDocument()
  })

  it('does not fetch governance on auto-refresh polls (request-count regression)', async () => {
    persistRuntimeRefreshEvery('10s')
    const pollCallbacks: Array<() => void> = []
    const setIntervalSpy = vi.spyOn(window, 'setInterval').mockImplementation(((handler: TimerHandler) => {
      if (typeof handler === 'function') {
        pollCallbacks.push(handler as () => void)
      }
      return 1 as unknown as ReturnType<typeof setInterval>
    }) as typeof setInterval)

    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mockClear()
    vi.mocked(gdcRuntime.fetchStreamRuntimeStatsHealth).mockClear()
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockClear()
    const governanceSpy = vi.spyOn(streamGovernanceSnapshot, 'fetchStreamGovernanceSnapshot').mockClear()

    renderRuntimePage('42')
    await waitFor(() => {
      expect(governanceSpy).toHaveBeenCalledTimes(1)
    })
    expect(gdcRuntime.fetchStreamRuntimeTimeline).toHaveBeenCalledTimes(1)
    expect(gdcRuntime.fetchStreamRuntimeStatsHealth).toHaveBeenCalledTimes(1)
    expect(gdcRuntime.fetchStreamRuntimeMetrics).toHaveBeenCalledTimes(1)
    expect(pollCallbacks.length).toBeGreaterThanOrEqual(1)

    const timelineBeforePoll = vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline).mock.calls.length
    const govBeforePoll = governanceSpy.mock.calls.length

    pollCallbacks[0]!()
    await waitFor(() => {
      expect(gdcRuntime.fetchStreamRuntimeTimeline).toHaveBeenCalledTimes(timelineBeforePoll + 1)
    })
    expect(governanceSpy).toHaveBeenCalledTimes(govBeforePoll)

    for (let i = 0; i < 5; i += 1) {
      pollCallbacks[0]!()
    }
    await waitFor(() => {
      expect(gdcRuntime.fetchStreamRuntimeTimeline).toHaveBeenCalledTimes(timelineBeforePoll + 6)
    })
    expect(gdcRuntime.fetchStreamRuntimeStatsHealth).toHaveBeenCalledTimes(timelineBeforePoll + 6)
    expect(gdcRuntime.fetchStreamRuntimeMetrics).toHaveBeenCalledTimes(timelineBeforePoll + 6)
    expect(governanceSpy).toHaveBeenCalledTimes(govBeforePoll)

    setIntervalSpy.mockRestore()
  })

  it('refetches governance after governance mutation invalidation and renders latest values', async () => {
    const governanceSpy = vi
      .spyOn(streamGovernanceSnapshot, 'fetchStreamGovernanceSnapshot')
      .mockResolvedValueOnce(
        emptyGovernanceSnapshot({
          schemaDrift: {
            stream_id: 42,
            open_count: 0,
            acknowledged_count: 0,
            resolved_count: 0,
            by_category: { field_added: 0, field_removed: 0, field_type_changed: 0 },
            baseline_version: 1,
            baseline_established_at: null,
            baseline_reset_at: null,
            drift_detection_enabled: true,
          },
        }),
      )
      .mockResolvedValueOnce(
        emptyGovernanceSnapshot({
          schemaDrift: {
            stream_id: 42,
            open_count: 3,
            acknowledged_count: 0,
            resolved_count: 0,
            by_category: { field_added: 3, field_removed: 0, field_type_changed: 0 },
            baseline_version: 1,
            baseline_established_at: null,
            baseline_reset_at: null,
            drift_detection_enabled: true,
          },
        }),
      )

    renderRuntimePage('42')
    await waitFor(() => {
      expect(governanceSpy).toHaveBeenCalledTimes(1)
    })
    await screen.findByTestId('stream-recent-issues-panel')
    expect(await screen.findByText('No open schema drift findings in loaded summary')).toBeInTheDocument()

    notifyStreamGovernanceChanged(42)

    await waitFor(() => {
      expect(governanceSpy).toHaveBeenCalledTimes(2)
    })
    expect(await screen.findByText('Schema drift detected')).toBeInTheDocument()
    expect(screen.getAllByText(/3 fields added/i).length).toBeGreaterThanOrEqual(1)
  })

  it('ignores stale governance responses after stream switch', async () => {
    let resolveA!: (value: streamGovernanceSnapshot.StreamGovernanceSnapshot) => void
    const governanceA = new Promise<streamGovernanceSnapshot.StreamGovernanceSnapshot>((resolve) => {
      resolveA = resolve
    })
    const governanceSpy = vi.spyOn(streamGovernanceSnapshot, 'fetchStreamGovernanceSnapshot').mockImplementation(async (id) => {
      if (id === 42) return governanceA
      return emptyGovernanceSnapshot({
        schemaDrift: {
          stream_id: 99,
          open_count: 1,
          acknowledged_count: 0,
          resolved_count: 0,
          by_category: { field_added: 1, field_removed: 0, field_type_changed: 0 },
          baseline_version: 1,
          baseline_established_at: null,
          baseline_reset_at: null,
          drift_detection_enabled: true,
        },
      })
    })

    const { unmount } = renderRuntimePage('42')
    await waitFor(() => {
      expect(governanceSpy).toHaveBeenCalledWith(42, expect.anything())
    })
    unmount()

    renderRuntimePage('99')
    await waitFor(() => {
      expect(governanceSpy).toHaveBeenCalledWith(99, expect.anything())
    })
    await screen.findByTestId('stream-recent-issues-panel')
    expect(await screen.findByText('Schema drift detected')).toBeInTheDocument()

    resolveA(
      emptyGovernanceSnapshot({
        schemaDrift: {
          stream_id: 42,
          open_count: 9,
          acknowledged_count: 0,
          resolved_count: 0,
          by_category: { field_added: 9, field_removed: 0, field_type_changed: 0 },
          baseline_version: 1,
          baseline_established_at: null,
          baseline_reset_at: null,
          drift_detection_enabled: true,
        },
      }),
    )
    await Promise.resolve()
    await Promise.resolve()
    expect(screen.queryByText(/9 fields added/i)).not.toBeInTheDocument()
    expect(screen.getByText('Schema drift detected')).toBeInTheDocument()
  })

  it('keeps governance drawer host mounted across tab switches (no remount duplication)', async () => {
    const user = userEvent.setup()
    localStorage.setItem('gdc-platform-persona', 'governance')
    renderRuntimePage('42')
    await screen.findByTestId('stream-monitoring-status-strip')
    expect(screen.getByTestId('stream-governance-drawer-host')).toBeInTheDocument()
    const host = screen.getByTestId('stream-governance-drawer-host')
    await user.click(screen.getByTestId('stream-detail-tab-audit'))
    expect(screen.getByTestId('stream-governance-drawer-host')).toBe(host)
    await user.click(screen.getByTestId('stream-detail-tab-overview'))
    expect(screen.getByTestId('stream-governance-drawer-host')).toBe(host)
    localStorage.removeItem('gdc-platform-persona')
  })
})

describe('StreamRuntimeDetailPage diagnosis overview', () => {
  afterEach(() => {
    localStorage.removeItem('gdc_platform_session_v1')
    mockFetchStreamById.mockImplementation(async (id: number) => ({
      id,
      name: `Stream ${id}`,
      stream_type: 'HTTP_API_POLLING',
      connector_id: 1,
    }))
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementation(
      async (_id: number, _window: string, params?: { snapshot_id?: string }) => streamRuntimeMetricsFixture(params),
    )
  })

  it('puts diagnosis ahead of runtime evidence and does not repeat the shell title', async () => {
    mockFetchStreamById.mockResolvedValue({
      id: 42,
      name: 'Stream 42',
      stream_type: 'HTTP_API_POLLING',
      connector_id: 1,
      status: 'RUNNING',
    })
    renderRuntimePage('42')
    const diagnosis = await screen.findByTestId('stream-diagnosis-overview')
    const evidence = screen.getByTestId('stream-runtime-evidence')
    expect(diagnosis.compareDocumentPosition(evidence) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Stream monitoring' })).not.toBeInTheDocument()
    expect(screen.getByRole('heading', { level: 2, name: 'Stream 42' })).toBeInTheDocument()
    expect(screen.getByTestId('stream-runtime-primary-actions')).toBeInTheDocument()
    const scheduler = await screen.findByRole('switch', { name: /Stream scheduler: Running/ })
    expect(scheduler).toBeInTheDocument()
    expect(scheduler).toHaveTextContent('Stop')
    expect(screen.getByRole('button', { name: 'Run Now' })).toBeInTheDocument()
    expect(screen.getByTestId('stream-runtime-secondary-actions')).toHaveTextContent('Export JSON')
  })

  it('shows exact-run delivery as unverified when the run trace is missing', async () => {
    const user = userEvent.setup()
    vi.mocked(gdcRuntime.runStreamOnce).mockResolvedValue({
      stream_id: 42,
      outcome: 'completed',
      message: null,
      extracted_event_count: 1,
      mapped_event_count: 1,
      enriched_event_count: 1,
      delivered_batch_event_count: 1,
      checkpoint_updated: true,
      transaction_committed: true,
      runtime_run_id: 'run-missing',
    })
    vi.mocked(gdcRuntime.fetchRuntimeRunTrace).mockResolvedValue(null)
    renderRuntimePage('42')
    await user.click(await screen.findByRole('button', { name: 'Run Now' }))
    const proof = await screen.findByTestId('stream-runtime-run-once-proof')
    expect(proof).toHaveAttribute('data-status', 'unverified')
    expect(proof).toHaveTextContent('Delivery unverified')
    expect(proof).not.toHaveTextContent('Delivery proven')
  })

  it('shows warning and critical causes with supported next steps', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockResolvedValue({
      ...streamRuntimeMetricsFixture(),
      stream: {
        id: 42,
        name: 'Stream 42',
        status: 'ERROR',
        last_run_at: null,
        last_success_at: null,
        last_error_at: '2026-01-02T00:00:00Z',
        last_checkpoint: { type: 'time', value: '2026-01-01T00:00:00Z' },
      },
      recent_route_errors: [{ message: 'HTTP 429 from destination' }],
    } as Awaited<ReturnType<typeof gdcRuntime.fetchStreamRuntimeMetrics>>)
    vi.spyOn(streamGovernanceSnapshot, 'fetchStreamGovernanceSnapshot').mockResolvedValue({
      schemaDrift: {
        stream_id: 42,
        open_count: 1,
        acknowledged_count: 0,
        resolved_count: 0,
        by_category: { field_added: 1, field_removed: 0, field_type_changed: 0 },
        baseline_version: 1,
        baseline_established_at: null,
        baseline_reset_at: null,
        drift_detection_enabled: true,
      },
      sensitive: null,
      protection: null,
      policy: null,
      dynamicRouting: null,
      failover: null,
      replay: null,
      quarantine: {
        stream_id: 42,
        quarantined_count: 3,
      },
    } as streamGovernanceSnapshot.StreamGovernanceSnapshot)

    renderRuntimePage('42')
    await waitFor(() => {
      expect(screen.getByTestId('stream-diagnosis-cause-destination')).toHaveAttribute('data-tone', 'critical')
    })
    expect(screen.getByTestId('stream-diagnosis-cause-schema-drift')).toHaveAttribute('data-tone', 'attention')
    expect(screen.getByTestId('stream-diagnosis-cause-protection')).toHaveAttribute('data-tone', 'critical')
    expect(screen.getByTestId('stream-diagnosis-summary')).toHaveTextContent('HTTP 429 from destination')
    expect(screen.getByTestId('stream-diagnosis-summary')).toHaveTextContent('3 events in quarantine')
    expect(screen.getByRole('link', { name: 'Review schema drift' })).toHaveAttribute('href', '/streams/42/runtime?tab=schema')
    expect(screen.getByRole('link', { name: 'Review protection findings' })).toHaveAttribute(
      'href',
      '/streams/42/runtime?tab=violations',
    )
  })

  it('shows checkpoint as not applicable for push ingest and keeps other tabs', async () => {
    const user = userEvent.setup()
    mockFetchStreamById.mockResolvedValue({
      id: 42,
      name: 'Webhook Stream',
      stream_type: 'WEBHOOK_RECEIVER',
      connector_id: 1,
    })
    renderRuntimePage('42')
    const checkpoint = await screen.findByTestId('stream-diagnosis-cause-checkpoint')
    expect(checkpoint).toHaveAttribute('data-tone', 'not_applicable')
    expect(checkpoint).toHaveTextContent('Push ingest does not use a checkpoint.')
    // F-1504: a push source has nothing to run by hand or to backfill.
    expect(screen.getByTestId('stream-runtime-push-source-note')).toHaveTextContent('send an event to that URL')
    expect(screen.queryByRole('button', { name: 'Run Now' })).not.toBeInTheDocument()
    expect(screen.queryByTestId('stream-run-backfill-open')).not.toBeInTheDocument()
    await user.click(screen.getByTestId('stream-detail-tab-metrics'))
    expect(screen.getByTestId('stream-monitoring-observability')).toBeInTheDocument()
    expect(screen.queryByTestId('stream-diagnosis-overview')).not.toBeInTheDocument()
    await user.click(screen.getByTestId('stream-detail-tab-events'))
    expect(screen.queryByTestId('stream-diagnosis-overview')).not.toBeInTheDocument()
  })

  it('shows an all-null checkpoint as Not observed yet (unknown), never Clear, with the raw row collapsed', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockResolvedValue({
      ...streamRuntimeMetricsFixture(),
      stream: {
        ...streamRuntimeMetricsFixture().stream,
        last_checkpoint: { type: 'EVENT_ID', value: { event_id: null, timestamp: null } },
      },
    } as Awaited<ReturnType<typeof gdcRuntime.fetchStreamRuntimeMetrics>>)
    renderRuntimePage('42')
    const checkpoint = await screen.findByTestId('stream-diagnosis-cause-checkpoint')
    const label = await within(checkpoint).findByText('Not observed yet')
    expect(checkpoint).toHaveAttribute('data-tone', 'unknown')
    expect(checkpoint).not.toHaveTextContent('Clear')
    const chip = label.closest('[data-status]')
    expect(chip).toHaveAttribute('data-status', 'unknown')
    const raw = within(checkpoint).getByText('Raw checkpoint').closest('details')
    expect(raw).not.toBeNull()
    expect(raw).not.toHaveAttribute('open')
    expect(raw).toHaveTextContent('"event_id":null')
    expect(screen.getByTestId('stream-information-panel')).not.toHaveTextContent('"event_id":null')
  })

  it('keeps rendering an observed checkpoint value as the latest position', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockResolvedValue({
      ...streamRuntimeMetricsFixture(),
      stream: {
        ...streamRuntimeMetricsFixture().stream,
        last_checkpoint: { type: 'EVENT_ID', value: { event_id: 'evt-00140', timestamp: null } },
      },
    } as Awaited<ReturnType<typeof gdcRuntime.fetchStreamRuntimeMetrics>>)
    renderRuntimePage('42')
    const checkpoint = await screen.findByTestId('stream-diagnosis-cause-checkpoint')
    await waitFor(() => expect(checkpoint).toHaveTextContent('evt-00140'))
    expect(checkpoint).toHaveAttribute('data-tone', 'clear')
    expect(within(checkpoint).queryByText('Not observed yet')).not.toBeInTheDocument()
    expect(within(checkpoint).queryByText('Raw checkpoint')).not.toBeInTheDocument()
  })

  it('marks Source, Mapping, Destination and Checkpoint as not observed/evaluated when no evidence exists (never Clear)', async () => {
    renderRuntimePage('42')
    const source = await screen.findByTestId('stream-diagnosis-cause-source')
    await waitFor(() => expect(source).toHaveAttribute('data-tone', 'unknown'))
    expect(within(source).getByText('Not observed yet')).toBeInTheDocument()
    expect(source).not.toHaveTextContent('Clear')
    const mapping = screen.getByTestId('stream-diagnosis-cause-mapping')
    expect(mapping).toHaveAttribute('data-tone', 'unknown')
    expect(within(mapping).getByText('Not evaluated yet')).toBeInTheDocument()
    const destination = screen.getByTestId('stream-diagnosis-cause-destination')
    expect(destination).toHaveAttribute('data-tone', 'unknown')
    expect(within(destination).getByText('No deliveries observed')).toBeInTheDocument()
    const checkpoint = screen.getByTestId('stream-diagnosis-cause-checkpoint')
    expect(checkpoint).toHaveAttribute('data-tone', 'unknown')
    expect(within(checkpoint).getByText('Not observed yet')).toBeInTheDocument()
    expect(screen.getByTestId('stream-diagnosis-summary')).not.toHaveTextContent(/No source, mapping/i)
  })

  it('marks Source and Mapping Clear once events and deliveries were observed in the window', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementation(
      async (_id: number, _window: string, params?: { snapshot_id?: string }) =>
        observedStreamRuntimeMetricsFixture(params) as Awaited<ReturnType<typeof gdcRuntime.fetchStreamRuntimeMetrics>>,
    )
    renderRuntimePage('42')
    const source = await screen.findByTestId('stream-diagnosis-cause-source')
    await waitFor(() => expect(source).toHaveAttribute('data-tone', 'clear'))
    expect(screen.getByTestId('stream-diagnosis-cause-mapping')).toHaveAttribute('data-tone', 'clear')
  })

  it('shows a stopped stream as neutral (inactive), not as an attention cause', async () => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementation(
      async (_id: number, _window: string, params?: { snapshot_id?: string }) => ({
        ...streamRuntimeMetricsFixture(params),
        stream: { ...streamRuntimeMetricsFixture(params).stream, status: 'STOPPED' },
      }) as Awaited<ReturnType<typeof gdcRuntime.fetchStreamRuntimeMetrics>>,
    )
    renderRuntimePage('42')
    const source = await screen.findByTestId('stream-diagnosis-cause-source')
    await waitFor(() => expect(source).toHaveAttribute('data-tone', 'inactive'))
    expect(source).toHaveTextContent('Stopped')
    expect(screen.getByTestId('stream-runtime-manual-run-note')).toHaveTextContent(/advance the live checkpoint/)
    expect(screen.getByTestId('stream-runtime-manual-run-note')).toHaveTextContent(/scheduler remains stopped/)
    expect(screen.getByTestId('stream-diagnosis-summary')).toHaveTextContent(/stopped or paused/i)
    expect(document.querySelector('[data-testid^="stream-diagnosis-cause-"][data-tone="attention"]')).toBeNull()
  })

  it('flags an observed checkpoint that is behind successful delivery as attention, and a fresh one as clear', async () => {
    const now = Date.now()
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementation(
      async (_id: number, _window: string, params?: { snapshot_id?: string }) => {
        const base = observedStreamRuntimeMetricsFixture(params)
        return {
          ...base,
          stream: {
            ...base.stream,
            last_success_at: new Date(now - 60_000).toISOString(),
            last_checkpoint: { type: 'EVENT_ID', value: { event_id: 'evt-00140', timestamp: null } },
          },
          checkpoint_history: [
            { updated_at: new Date(now - 3 * 3600_000).toISOString(), checkpoint_preview: 'evt-00140' },
          ],
        } as Awaited<ReturnType<typeof gdcRuntime.fetchStreamRuntimeMetrics>>
      },
    )
    renderRuntimePage('42')
    const checkpoint = await screen.findByTestId('stream-diagnosis-cause-checkpoint')
    await waitFor(() => expect(checkpoint).toHaveAttribute('data-tone', 'attention'))
    expect(checkpoint).toHaveTextContent('behind successful delivery')
  })

  it('does not show a green Healthy verdict in the why panel without observed delivery', async () => {
    renderRuntimePage('42')
    const panel = await screen.findByTestId('stream-why-panel')
    expect(panel).toHaveTextContent('Not verified')
    expect(panel).not.toHaveTextContent(/\bHealthy\b/)
  })

  it('hides runtime mutation controls for a read-only viewer', async () => {
    const { persistSession } = await import('../../auth/session')
    persistSession({
      access_token: 'test-token',
      refresh_token: 'test-refresh',
      expires_at: new Date(Date.now() + 3600_000).toISOString(),
      user: { username: 'viewer', role: 'VIEWER', status: 'ACTIVE' },
    })
    // Keep the test's Viewer session valid: this component test does not mount
    // PlatformSessionRoot, which otherwise redirects after a 401 response.
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse([])))
    renderRuntimePage('42')
    expect(await screen.findByText(/Read-only monitoring session/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Run Now' })).not.toBeInTheDocument()
    expect(screen.queryByTestId('stream-run-backfill-open')).not.toBeInTheDocument()
    expect(screen.getByText('Edit').closest('span')).toHaveAttribute('title', 'Viewer role cannot edit stream configuration.')
    expect(screen.queryByTestId('stream-runtime-governance-workspace-link')).not.toBeInTheDocument()
    const user = userEvent.setup()
    await user.click(screen.getByTestId('stream-detail-tab-schema'))
    expect(screen.getByTestId('stream-detail-delivery-panel')).toBeInTheDocument()
    expect(screen.getByTestId('schema-drift-panel')).toBeInTheDocument()
    expect(screen.queryByTestId('schema-drift-reset-baseline')).not.toBeInTheDocument()
    const { getSessionCapabilities } = await import('../../lib/rbac')
    const { readSession } = await import('../../auth/session')
    expect(readSession()?.user.role).toBe('VIEWER')
    expect(getSessionCapabilities().workspace_mutations).toBe(false)
    expect(screen.queryByRole('link', { name: 'Open mapping' })).not.toBeInTheDocument()
    expect(screen.getByText('Read-only Stream schema')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Inspect Stream delivery logs' }))
      .toHaveAttribute('href', '/logs?stream_id=42')
    expect(screen.getByRole('link', { name: 'Inspect Stream delivery trends (24h)' }))
      .toHaveAttribute('href', '/monitoring/analytics?window=24h&stream_id=42')
  })
})

function traceFor(runId: string, timeline: Array<Record<string, unknown>>) {
  return {
    run_id: runId,
    anchor_log_id: 1,
    stream_id: 42,
    connector: null,
    stream: { id: 42, name: 'Stream 42' },
    routes: [],
    destinations: [],
    timeline,
    checkpoint: null,
  }
}

function successTimeline(id = 1) {
  return {
    id,
    created_at: '2026-09-26T01:00:00Z',
    stage: 'route_send_success',
    level: 'info',
    status: 'ok',
    message: 'sent',
    route_id: 7,
    destination_id: 11,
    latency_ms: 10,
    retry_count: 0,
    http_status: 200,
    error_code: null,
  }
}

function runtimeAuthorityTimeline(params: {
  id: number
  runId: string
  createdAt: string
  status: string
  errorCode?: string | null
}) {
  return {
    stream_id: 42,
    total: 1,
    items: [
      {
        id: params.id,
        created_at: params.createdAt,
        stream_id: 42,
        route_id: null,
        destination_id: null,
        run_id: params.runId,
        stage: 'run_complete',
        level: params.errorCode ? 'error' : 'info',
        status: params.status,
        message: params.errorCode ? 'source failed' : 'run completed',
        error_code: params.errorCode ?? null,
        retry_count: 0,
        http_status: params.errorCode ? 404 : 200,
        latency_ms: 10,
      },
    ],
  }
}

const provenCounts = {
  route_delivery_success_count: 1,
  route_delivery_failure_count: 0,
  route_delivery_blocked_count: 0,
  route_delivery_review_count: 0,
  route_delivery_quarantine_count: 0,
  route_delivery_attempt_count: 1,
}

describe('StreamRuntimeDetailPage exact-run proof', () => {
  // Recovery is only Clear when the source was actually observed, so these scenarios supply observed events.
  afterEach(() => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementation(
      async (_id: number, _window: string, params?: { snapshot_id?: string }) => streamRuntimeMetricsFixture(params),
    )
  })

  beforeEach(() => {
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockImplementation(
      async (_id: number, _window: string, params?: { snapshot_id?: string }) =>
        observedStreamRuntimeMetricsFixture(params) as Awaited<ReturnType<typeof gdcRuntime.fetchStreamRuntimeMetrics>>,
    )
    mockFetchStreamById.mockImplementation(async (id: number) => ({
      id,
      name: `Stream ${id}`,
      stream_type: 'HTTP_API_POLLING',
      connector_id: null,
    }))
    vi.spyOn(streamGovernanceSnapshot, 'fetchStreamGovernanceSnapshot').mockResolvedValue(emptyGovernanceSnapshot())
    vi.mocked(gdcRuntime.fetchRuntimeRunTrace).mockReset()
    vi.mocked(gdcRuntime.runStreamOnce).mockReset()
  })

  it('projects an exact source failure into current health and diagnosis, then clears it after recovery', async () => {
    const user = userEvent.setup()
    vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mockClear()
    vi.mocked(gdcRuntime.runStreamOnce)
      .mockRejectedValueOnce(new Error('502: [SOURCE_HTTP_ERROR] HTTP 404 from /known-missing-path'))
      .mockResolvedValueOnce({
        stream_id: 42,
        outcome: 'completed',
        message: null,
        extracted_event_count: 1,
        mapped_event_count: 1,
        enriched_event_count: 1,
        delivered_batch_event_count: 1,
        checkpoint_updated: true,
        transaction_committed: true,
        runtime_run_id: 'run-recovered-source',
        ...provenCounts,
      })
    vi.mocked(gdcRuntime.fetchRuntimeRunTrace).mockResolvedValueOnce(
      traceFor('run-recovered-source', [successTimeline()]),
    )

    renderRuntimePage('42')
    const source = await screen.findByTestId('stream-diagnosis-cause-source')
    await waitFor(() => expect(source).toHaveAttribute('data-tone', 'clear'))
    const metricsCallsBeforeFailure = vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mock.calls.length

    await user.click(screen.getByRole('button', { name: 'Run Now' }))

    expect(await screen.findByRole('alert')).toHaveTextContent(/^HTTP 404 from \/known-missing-path$/)
    await waitFor(() => expect(source).toHaveAttribute('data-tone', 'critical'))
    expect(source).toHaveTextContent('The latest run failed at the source')
    expect(source).not.toHaveTextContent('No source failure is indicated')
    expect(screen.getByTestId('stream-diagnosis-summary')).toHaveTextContent('HTTP 404 from /known-missing-path')
    expect(screen.getByTestId('stream-diagnosis-step-edit-stream')).toHaveTextContent('Edit stream')
    expect(screen.getByTestId('stream-diagnosis-step-run-once')).toHaveTextContent('Run Now')
    expect(screen.getAllByText('ERROR', { exact: true }).length).toBeGreaterThan(0)
    expect(screen.getByTitle('Deploy: 100.0% delivered')).toBeInTheDocument()
    expect(screen.queryByTitle('Route Processing: Warning')).not.toBeInTheDocument()
    expect(screen.queryByTitle('Route Processing: Failed')).not.toBeInTheDocument()
    await waitFor(() =>
      expect(vi.mocked(gdcRuntime.fetchStreamRuntimeMetrics).mock.calls.length).toBeGreaterThan(
        metricsCallsBeforeFailure,
      ),
    )

    await user.click(screen.getByTestId('stream-diagnosis-step-run-once'))

    const recovered = await screen.findByTestId('stream-runtime-run-once-proof')
    expect(recovered).toHaveAttribute('data-status', 'proven')
    await waitFor(() => expect(source).toHaveAttribute('data-tone', 'clear'))
    expect(source).toHaveTextContent('No source failure is indicated by the current runtime status.')
    expect(screen.queryByText('HTTP 404 from /known-missing-path')).not.toBeInTheDocument()
  })


  it('clears a source failure override when authoritative runtime state advances externally', async () => {
    const user = userEvent.setup()
    vi.mocked(gdcRuntime.fetchStreamRuntimeTimeline)
      .mockResolvedValueOnce(
        runtimeAuthorityTimeline({
          id: 100,
          runId: 'run-before-failure',
          createdAt: '2026-10-05T01:00:00Z',
          status: 'ok',
        }),
      )
      .mockResolvedValueOnce(
        runtimeAuthorityTimeline({
          id: 101,
          runId: 'run-source-failure',
          createdAt: '2026-10-05T01:01:00Z',
          status: 'failed',
          errorCode: 'SOURCE_HTTP_ERROR',
        }),
      )
      .mockResolvedValueOnce(
        runtimeAuthorityTimeline({
          id: 102,
          runId: 'run-external-recovery',
          createdAt: '2026-10-05T01:02:00Z',
          status: 'ok',
        }),
      )
    vi.mocked(gdcRuntime.runStreamOnce).mockRejectedValueOnce(
      new Error('502: [SOURCE_HTTP_ERROR] HTTP 404 from /known-missing-path'),
    )

    renderRuntimePage('42')
    const source = await screen.findByTestId('stream-diagnosis-cause-source')
    await waitFor(() => expect(source).toHaveAttribute('data-tone', 'clear'))

    await user.click(screen.getByRole('button', { name: 'Run Now' }))

    await waitFor(() => expect(source).toHaveAttribute('data-tone', 'critical'))
    expect(screen.getByRole('alert')).toHaveTextContent('HTTP 404 from /known-missing-path')

    await user.click(screen.getByRole('button', { name: 'Refresh' }))

    await waitFor(() => expect(source).toHaveAttribute('data-tone', 'clear'))
    expect(source).toHaveTextContent('No source failure is indicated by the current runtime status.')
    expect(screen.queryByText(/HTTP 404 from/)).not.toBeInTheDocument()
  })

  it('shows proven, failed, partial, and unverified tones with the exact run id', async () => {
    const user = userEvent.setup()
    vi.mocked(gdcRuntime.runStreamOnce).mockResolvedValueOnce({
      stream_id: 42,
      outcome: 'completed',
      message: null,
      extracted_event_count: 1,
      mapped_event_count: 1,
      enriched_event_count: 1,
      delivered_batch_event_count: 1,
      checkpoint_updated: true,
      transaction_committed: true,
      runtime_run_id: 'run-proven',
      ...provenCounts,
    })
    vi.mocked(gdcRuntime.fetchRuntimeRunTrace).mockResolvedValueOnce(traceFor('run-proven', [successTimeline()]))
    renderRuntimePage('42')
    await user.click(await screen.findByRole('button', { name: 'Run Now' }))
    const proven = await screen.findByTestId('stream-runtime-run-once-proof')
    expect(proven).toHaveAttribute('data-status', 'proven')
    expect(proven).toHaveTextContent('Delivery proven')
    expect(proven.className).toMatch(/emerald/)
    expect(screen.getByTestId('stream-runtime-run-once-logs')).toHaveAttribute('href', '/logs?stream_id=42&run_id=run-proven')

    vi.mocked(gdcRuntime.runStreamOnce).mockResolvedValueOnce({
      stream_id: 42,
      outcome: 'completed',
      message: null,
      extracted_event_count: 1,
      mapped_event_count: null,
      enriched_event_count: null,
      delivered_batch_event_count: 0,
      checkpoint_updated: false,
      transaction_committed: true,
      runtime_run_id: 'run-failed',
      route_delivery_success_count: 0,
      route_delivery_failure_count: 1,
      route_delivery_blocked_count: 0,
      route_delivery_review_count: 0,
      route_delivery_quarantine_count: 0,
      route_delivery_attempt_count: 1,
    })
    vi.mocked(gdcRuntime.fetchRuntimeRunTrace).mockResolvedValueOnce(
      traceFor('run-failed', [{ ...successTimeline(), stage: 'route_send_failed', status: 'failed', http_status: 500 }]),
    )
    await user.click(screen.getByRole('button', { name: 'Run Now' }))
    await waitFor(() => expect(screen.getByTestId('stream-runtime-run-once-proof')).toHaveAttribute('data-status', 'failed'))
    const failed = screen.getByTestId('stream-runtime-run-once-proof')
    expect(failed).toHaveTextContent('Delivery failed')
    expect(failed.className).toMatch(/red/)

    vi.mocked(gdcRuntime.runStreamOnce).mockResolvedValueOnce({
      stream_id: 42,
      outcome: 'completed',
      message: null,
      extracted_event_count: 1,
      mapped_event_count: null,
      enriched_event_count: null,
      delivered_batch_event_count: 1,
      checkpoint_updated: false,
      transaction_committed: true,
      runtime_run_id: 'run-partial',
    })
    vi.mocked(gdcRuntime.fetchRuntimeRunTrace).mockResolvedValueOnce(
      traceFor('run-partial', [
        successTimeline(1),
        {
          ...successTimeline(2),
          route_id: 8,
          destination_id: 12,
          stage: 'destination_rate_limited',
          created_at: '2026-09-26T01:01:00Z',
        },
      ]),
    )
    await user.click(screen.getByRole('button', { name: 'Run Now' }))
    await waitFor(() => expect(screen.getByTestId('stream-runtime-run-once-proof')).toHaveAttribute('data-status', 'partial'))
    const partial = screen.getByTestId('stream-runtime-run-once-proof')
    expect(partial).toHaveTextContent('Partial delivery')
    expect(partial.className).toMatch(/amber/)

    vi.mocked(gdcRuntime.runStreamOnce).mockResolvedValueOnce({
      stream_id: 42,
      outcome: 'completed',
      message: null,
      extracted_event_count: 0,
      mapped_event_count: null,
      enriched_event_count: null,
      delivered_batch_event_count: 0,
      checkpoint_updated: false,
      transaction_committed: true,
      runtime_run_id: 'run-open',
    })
    vi.mocked(gdcRuntime.fetchRuntimeRunTrace).mockResolvedValueOnce(traceFor('run-open', []))
    await user.click(screen.getByRole('button', { name: 'Run Now' }))
    await waitFor(() => expect(screen.getByTestId('stream-runtime-run-once-proof')).toHaveAttribute('data-status', 'unverified'))
    const unverified = screen.getByTestId('stream-runtime-run-once-proof')
    expect(unverified).toHaveTextContent('Delivery unverified')
    expect(unverified.className).toMatch(/amber/)
  })

  it('clears the previous proof when the next run starts and still recovers after an unverified gap', async () => {
    const user = userEvent.setup()
    let releaseRun: (value: unknown) => void = () => {}
    vi.mocked(gdcRuntime.runStreamOnce)
      .mockResolvedValueOnce({
        stream_id: 42,
        outcome: 'completed',
        message: null,
        extracted_event_count: 1,
        mapped_event_count: null,
        enriched_event_count: null,
        delivered_batch_event_count: 0,
        checkpoint_updated: false,
        transaction_committed: true,
        runtime_run_id: 'run-failed',
        route_delivery_success_count: 0,
        route_delivery_failure_count: 1,
        route_delivery_blocked_count: 0,
        route_delivery_review_count: 0,
        route_delivery_quarantine_count: 0,
        route_delivery_attempt_count: 1,
      })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            releaseRun = resolve
          }),
      )
      .mockResolvedValueOnce({
        stream_id: 42,
        outcome: 'completed',
        message: null,
        extracted_event_count: 1,
        mapped_event_count: 1,
        enriched_event_count: 1,
        delivered_batch_event_count: 1,
        checkpoint_updated: true,
        transaction_committed: true,
        runtime_run_id: 'run-recovered',
        ...provenCounts,
      })
    vi.mocked(gdcRuntime.fetchRuntimeRunTrace)
      .mockResolvedValueOnce(
        traceFor('run-failed', [{ ...successTimeline(), stage: 'route_send_failed', status: 'failed', http_status: 500 }]),
      )
      .mockResolvedValueOnce(traceFor('run-gap', []))
      .mockResolvedValueOnce(traceFor('run-recovered', [successTimeline()]))

    renderRuntimePage('42')
    await user.click(await screen.findByRole('button', { name: 'Run Now' }))
    expect(await screen.findByTestId('stream-runtime-run-once-proof')).toHaveAttribute('data-status', 'failed')

    await user.click(screen.getByRole('button', { name: 'Run Now' }))
    await waitFor(() => {
      expect(screen.queryByTestId('stream-runtime-run-once-proof')).not.toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: 'Running…' })).toBeDisabled()
    releaseRun({
      stream_id: 42,
      outcome: 'completed',
      message: null,
      extracted_event_count: 0,
      mapped_event_count: null,
      enriched_event_count: null,
      delivered_batch_event_count: 0,
      checkpoint_updated: false,
      transaction_committed: true,
      runtime_run_id: 'run-gap',
    })
    expect(await screen.findByTestId('stream-runtime-run-once-proof')).toHaveAttribute('data-status', 'unverified')

    await user.click(screen.getByRole('button', { name: 'Run Now' }))
    const recovered = await screen.findByTestId('stream-runtime-run-once-proof')
    expect(recovered).toHaveAttribute('data-status', 'recovered')
    expect(recovered).toHaveTextContent('Delivery recovered')
    expect(screen.getByTestId('stream-runtime-run-once-logs')).toHaveAttribute('href', '/logs?stream_id=42&run_id=run-recovered')
  })

  it('drops proof and recovery history when the stream id changes', async () => {
    const user = userEvent.setup()
    vi.mocked(gdcRuntime.runStreamOnce).mockResolvedValue({
      stream_id: 42,
      outcome: 'completed',
      message: null,
      extracted_event_count: 1,
      mapped_event_count: 1,
      enriched_event_count: 1,
      delivered_batch_event_count: 1,
      checkpoint_updated: true,
      transaction_committed: true,
      runtime_run_id: 'run-proven',
      ...provenCounts,
    })
    vi.mocked(gdcRuntime.fetchRuntimeRunTrace).mockResolvedValue(traceFor('run-proven', [successTimeline()]))

    function Host() {
      const [streamId, setStreamId] = useState('42')
      return (
        <MemoryRouter key={streamId} initialEntries={[`/streams/${streamId}/runtime`]}>
          <button type="button" onClick={() => setStreamId('99')}>
            Open stream 99
          </button>
          <Routes>
            <Route path="/streams/:streamId/runtime" element={<StreamRuntimeDetailPage />} />
          </Routes>
        </MemoryRouter>
      )
    }

    render(<Host />)
    await user.click(await screen.findByRole('button', { name: 'Run Now' }))
    expect(await screen.findByTestId('stream-runtime-run-once-proof')).toHaveAttribute('data-status', 'proven')
    await user.click(screen.getByRole('button', { name: 'Open stream 99' }))
    await screen.findByRole('heading', { level: 2, name: 'Stream 99' })
    expect(screen.queryByTestId('stream-runtime-run-once-proof')).not.toBeInTheDocument()
  })
})

describe('stream-governance-events', () => {
  it('dispatches stream-scoped governance changed events', () => {
    const handler = vi.fn()
    window.addEventListener(STREAM_GOVERNANCE_CHANGED_EVENT, handler)
    notifyStreamGovernanceChanged(42)
    expect(handler).toHaveBeenCalledTimes(1)
    expect((handler.mock.calls[0]?.[0] as CustomEvent).detail).toEqual({ streamId: 42 })
    window.removeEventListener(STREAM_GOVERNANCE_CHANGED_EVENT, handler)
  })
})
