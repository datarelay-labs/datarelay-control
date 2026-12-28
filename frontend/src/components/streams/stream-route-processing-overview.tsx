import { ExternalLink, Loader2, RefreshCw, Route } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { fetchDestinationsList, type DestinationListItem } from '../../api/gdcDestinations'
import { fetchRouteClassificationEffective } from '../../api/gdcRouteClassification'
import { fetchRoutePolicyEffective } from '../../api/gdcRoutePolicy'
import { fetchRouteProtectionEffective } from '../../api/gdcRouteProtection'
import { fetchRouteTransformEffective } from '../../api/gdcRouteTransform'
import { fetchRoutesList, type RouteRead } from '../../api/gdcRoutes'
import { routeEditPath } from '../../config/nav-paths'
import { useMountAbortController } from '../../hooks/use-mount-abort-signal'
import { isRequestAborted } from '../../lib/request-abort'
import { cn } from '../../lib/utils'
import { RouteEditTransformPanel } from '../routes/route-edit-transform-panel'
import { StreamSharedProcessingSection } from './route-processing/stream-global-processing-section'
import { StreamRouteProcessingNavigator } from './route-processing/stream-route-processing-navigator'
import { RouteProcessingDetailHeader } from './route-processing/route-processing-detail-header'
import { RouteProcessingModeSelector } from './route-processing/route-processing-mode-selector'
import { RouteEffectiveProcessingSummary } from './route-processing/route-effective-processing-summary'
import { ROUTE_PROCESSING_COPY } from './route-processing/route-processing-labels'
import { ClassificationPanel } from './classification-panel'
import { ProtectionPanel } from './protection-panel'
import { PolicyPanel } from './policy-panel'
import { formatApiErrorMessage } from '../../lib/api-error-message'

type ProcessingStatus = 'Inherited' | 'Overridden' | 'Mixed'

type RouteProcessingStatuses = {
  transform: ProcessingStatus | null
  protection: ProcessingStatus | null
  classification: ProcessingStatus | null
  policy: ProcessingStatus | null
  latestChangeAt?: Partial<Record<'protection' | 'classification' | 'policy', string | null>>
}

type DetailTab = 'transform' | 'data_protection' | 'delivery'

const DETAIL_TABS: ReadonlyArray<{ key: DetailTab; label: string }> = [
  { key: 'transform', label: 'Transform' },
  { key: 'data_protection', label: 'Data Protection' },
  { key: 'delivery', label: 'Delivery' },
]

async function fetchConcernProcessingStatus(
  fetcher: (options?: { signal?: AbortSignal }) => Promise<{ processing_status?: ProcessingStatus; latest_rule_updated_at?: string | null } | null>,
  signal?: AbortSignal,
): Promise<{ status: ProcessingStatus | null; latestRuleUpdatedAt: string | null }> {
  try {
    const result = await fetcher({ signal })
    return { status: result?.processing_status ?? null, latestRuleUpdatedAt: result?.latest_rule_updated_at ?? null }
  } catch (e) {
    if (isRequestAborted(e)) throw e
    return { status: null, latestRuleUpdatedAt: null }
  }
}

async function fetchRouteProcessingStatuses(
  routeId: number,
  signal?: AbortSignal,
): Promise<RouteProcessingStatuses> {
  const [transform, protection, classification, policy] = await Promise.all([
    fetchConcernProcessingStatus((opts) => fetchRouteTransformEffective(routeId, opts), signal),
    fetchConcernProcessingStatus((opts) => fetchRouteProtectionEffective(routeId, opts), signal),
    fetchConcernProcessingStatus((opts) => fetchRouteClassificationEffective(routeId, opts), signal),
    fetchConcernProcessingStatus((opts) => fetchRoutePolicyEffective(routeId, opts), signal),
  ])
  return {
    transform: transform.status,
    protection: protection.status,
    classification: classification.status,
    policy: policy.status,
    latestChangeAt: {
      protection: protection.latestRuleUpdatedAt,
      classification: classification.latestRuleUpdatedAt,
      policy: policy.latestRuleUpdatedAt,
    },
  }
}

function routeStatusesUseShared(statuses: RouteProcessingStatuses | undefined): boolean {
  if (!statuses) return false
  return (
    statuses.transform === 'Inherited' &&
    statuses.protection === 'Inherited' &&
    statuses.classification === 'Inherited' &&
    statuses.policy === 'Inherited'
  )
}

function StreamRouteDetailTabs({
  streamId,
  route,
  destinationLabel,
  destinationMissing,
  tab,
  onTabChange,
  processingStatuses,
  statusesPending,
  destinationUpdatedAt,
}: {
  streamId: number
  route: RouteRead
  destinationLabel: string | null
  destinationMissing: boolean
  tab: DetailTab
  onTabChange: (tab: DetailTab) => void
  processingStatuses: RouteProcessingStatuses | undefined
  statusesPending: boolean
  destinationUpdatedAt?: string | null
}) {
  const routeEditHref = routeEditPath(String(route.id))
  const usesShared = routeStatusesUseShared(processingStatuses)
  const routeMode = usesShared ? 'shared' : 'override'
  const visibleTabs = usesShared ? DETAIL_TABS.filter((item) => item.key === 'delivery') : DETAIL_TABS

  useEffect(() => {
    if (statusesPending || !processingStatuses) return
    if (usesShared && tab !== 'delivery') onTabChange('delivery')
    if (!usesShared && tab === 'delivery') onTabChange('transform')
  }, [usesShared, tab, onTabChange, statusesPending, processingStatuses])

  return (
    <section
      className="rounded-lg border border-slate-200/90 bg-white shadow-sm dark:border-gdc-border dark:bg-gdc-card"
      data-testid="route-processing-detail"
    >
      <RouteProcessingDetailHeader
        routeLabel={route.name?.trim() || `Route #${route.id}`}
        destinationLabel={destinationLabel}
        destinationMissing={destinationMissing}
        processingStatuses={processingStatuses}
        statusesPending={statusesPending}
        actions={
          <Link
            to={routeEditHref}
            className="inline-flex items-center gap-1 text-[11px] font-semibold text-violet-700 hover:underline dark:text-violet-300"
            data-testid="stream-route-open-route-edit"
          >
            Open Route Edit
            <ExternalLink className="h-3 w-3" aria-hidden />
          </Link>
        }
      />

      <div className="space-y-3 border-b border-slate-100 px-3 py-3 dark:border-gdc-border">
        <RouteProcessingModeSelector mode={routeMode} onChange={() => {}} readonly />
        {usesShared ? (
          <p className="text-[11px] text-slate-600 dark:text-gdc-muted" data-testid="stream-route-shared-mode-summary">
            {ROUTE_PROCESSING_COPY.routeUsesShared} Use{' '}
            <Link to={routeEditHref} className="font-semibold text-violet-700 hover:underline dark:text-violet-300">
              Route Edit
            </Link>{' '}
            to override processing for this route.
          </p>
        ) : (
          <p className="text-[11px] text-slate-600 dark:text-gdc-muted">
            This route overrides Shared Processing for one or more concerns. Edit in{' '}
            <Link to={routeEditHref} className="font-semibold text-violet-700 hover:underline dark:text-violet-300">
              Route Edit
            </Link>
            .
          </p>
        )}
      </div>

      <div className="flex flex-wrap gap-1 border-b border-slate-100 px-2 pt-2 dark:border-gdc-border" role="tablist">
        {visibleTabs.map((item) => (
          <button
            key={item.key}
            type="button"
            role="tab"
            aria-selected={tab === item.key}
            onClick={() => onTabChange(item.key)}
            className={cn(
              '-mb-px border-b-2 px-2.5 pb-2 text-[11px] font-semibold',
              tab === item.key
                ? 'border-violet-600 text-violet-700 dark:border-violet-400 dark:text-violet-300'
                : 'border-transparent text-slate-500 hover:text-slate-700 dark:text-gdc-muted',
            )}
            data-testid={`stream-route-detail-tab-${item.key}`}
          >
            {item.label}
          </button>
        ))}
      </div>

      <div className="space-y-3 p-3">
        <RouteEffectiveProcessingSummary statuses={processingStatuses} pending={statusesPending} latestChangeAt={processingStatuses?.latestChangeAt} routeUpdatedAt={route.updated_at} destinationUpdatedAt={destinationUpdatedAt} />
        {!usesShared && tab === 'transform' ? (
          <div className="space-y-3" data-testid="route-processing-transform-section">
            <RouteEditTransformPanel routeId={route.id} streamId={streamId} />
          </div>
        ) : null}

        {!usesShared && tab === 'data_protection' ? (
          <div className="space-y-4" data-testid="route-processing-data-protection-section">
            <section data-testid="route-processing-protection-section">
              <p className="mb-2 text-[11px] font-semibold text-slate-800 dark:text-slate-100">Protection Rules</p>
              <ProtectionPanel streamId={streamId} routeId={route.id} canOperate />
            </section>
            <section data-testid="route-processing-classification-section">
              <p className="mb-2 text-[11px] font-semibold text-slate-800 dark:text-slate-100">Schema Drift Policy</p>
              <ClassificationPanel streamId={streamId} routeId={route.id} canOperate />
            </section>
            <section data-testid="route-processing-policy-section">
              <p className="mb-2 text-[11px] font-semibold text-slate-800 dark:text-slate-100">Delivery Behavior</p>
              <PolicyPanel streamId={streamId} routeId={route.id} canOperate />
            </section>
          </div>
        ) : null}

        {tab === 'delivery' ? (
          <div className="space-y-2" data-testid="route-processing-delivery-section">
            <p className="text-[11px] text-slate-600 dark:text-gdc-muted">
              Delivery settings are route-specific — destination, failure policy, rate limits, and enable/disable.
            </p>
            <dl className="grid gap-2 text-[11px] sm:grid-cols-2">
              <div>
                <dt className="font-semibold text-slate-600 dark:text-gdc-muted">Enabled</dt>
                <dd className="text-slate-900 dark:text-slate-100">{route.enabled ? 'Yes' : 'No'}</dd>
              </div>
              <div>
                <dt className="font-semibold text-slate-600 dark:text-gdc-muted">Failure policy</dt>
                <dd className="text-slate-900 dark:text-slate-100">{route.failure_policy ?? '—'}</dd>
              </div>
            </dl>
            <Link
              to={routeEditPath(String(route.id))}
              className="inline-flex items-center gap-1 text-[11px] font-semibold text-violet-700 hover:underline dark:text-violet-300"
            >
              Edit delivery settings
              <ExternalLink className="h-3 w-3" aria-hidden />
            </Link>
          </div>
        ) : null}
      </div>
    </section>
  )
}

export function StreamRouteProcessingOverview({ streamId }: { streamId: number }) {
  const abortRef = useMountAbortController()
  const loadGenRef = useRef(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [routes, setRoutes] = useState<RouteRead[]>([])
  const [destinations, setDestinations] = useState<DestinationListItem[]>([])
  const [statusByRoute, setStatusByRoute] = useState<Record<number, RouteProcessingStatuses>>({})
  const [statusesLoading, setStatusesLoading] = useState(true)
  const [selectedRouteId, setSelectedRouteId] = useState<number | null>(null)
  const [detailTab, setDetailTab] = useState<DetailTab>('transform')

  const destinationById = useMemo(() => new Map(destinations.map((d) => [d.id, d])), [destinations])

  const load = useCallback(async () => {
    const gen = ++loadGenRef.current
    const isCurrent = () => loadGenRef.current === gen
    const fetchOpts = { signal: abortRef.current?.signal }
    setLoading(true)
    setStatusesLoading(true)
    setError(null)
    try {
      const [allRoutes, dests] = await Promise.all([
        fetchRoutesList(fetchOpts),
        fetchDestinationsList(fetchOpts),
      ])
      if (!isCurrent()) return
      const streamRoutes = (allRoutes ?? []).filter((r) => r.stream_id === streamId)
      setRoutes(streamRoutes)
      if (dests === null) {
        setError('Failed to load destinations. Check authentication and API connectivity.')
      } else {
        setDestinations(dests)
      }
      setSelectedRouteId((prev) => {
        if (prev != null && streamRoutes.some((r) => r.id === prev)) return prev
        return streamRoutes[0]?.id ?? null
      })
      const statuses: Record<number, RouteProcessingStatuses> = {}
      await Promise.all(
        streamRoutes.map(async (route) => {
          statuses[route.id] = await fetchRouteProcessingStatuses(route.id, fetchOpts.signal)
        }),
      )
      if (!isCurrent()) return
      setStatusByRoute(statuses)
    } catch (e) {
      if (!isCurrent() || isRequestAborted(e)) return
      setError(formatApiErrorMessage(e))
      setStatusByRoute({})
    } finally {
      if (isCurrent()) {
        setLoading(false)
        setStatusesLoading(false)
      }
    }
  }, [streamId, abortRef])

  useEffect(() => {
    void load()
    return () => {
      loadGenRef.current += 1
    }
  }, [load])

  const selectedRoute = routes.find((r) => r.id === selectedRouteId) ?? null

  // A late effective-status response must never reset the tab the user just chose.
  // Shared-only routes are redirected to Delivery by StreamRouteDetailTabs; route
  // selection itself resets to Transform in the navigator callback.
  return (
    <section
      id="route-processing-section"
      className="space-y-4 rounded-xl border border-slate-200/80 bg-white p-4 shadow-sm dark:border-gdc-border dark:bg-gdc-card"
      aria-label="Route Processing Overview"
      data-testid="route-processing-overview"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="inline-flex items-center gap-1.5 text-sm font-semibold text-slate-900 dark:text-slate-100">
          <Route className="h-4 w-4 text-violet-600 dark:text-violet-400" aria-hidden />
          Route Processing
        </p>
        <button
          type="button"
          disabled={loading}
          onClick={() => void load()}
          className="inline-flex h-7 items-center gap-1 rounded-md border border-slate-200/90 px-2 text-[11px] font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-60 dark:border-gdc-border dark:text-slate-200 dark:hover:bg-gdc-rowHover"
        >
          {loading ? <Loader2 className="h-3 w-3 animate-spin" aria-hidden /> : <RefreshCw className="h-3 w-3" aria-hidden />}
          Refresh
        </button>
      </div>

      {error ? (
        <p className="text-[11px] text-red-700 dark:text-red-300" role="alert">
          {error}
        </p>
      ) : null}

      <StreamSharedProcessingSection streamId={streamId} routeCount={routes.length} />

      <div className="grid gap-4 lg:grid-cols-[minmax(220px,0.85fr)_minmax(0,1.55fr)]" data-testid="route-processing-split-layout">
        <StreamRouteProcessingNavigator
          routes={routes}
          destinations={destinations}
          statusByRoute={statusByRoute}
          statusesLoading={statusesLoading}
          selectedRouteId={selectedRouteId}
          onSelect={(nextRouteId) => {
            setSelectedRouteId(nextRouteId)
            setDetailTab('transform')
          }}
          loading={loading}
        />

        {selectedRoute != null ? (
          <StreamRouteDetailTabs
            streamId={streamId}
            route={selectedRoute}
            destinationLabel={
              selectedRoute.destination_id != null
                ? destinationById.get(selectedRoute.destination_id)?.name?.trim() ??
                  `Destination #${selectedRoute.destination_id}`
                : null
            }
            destinationMissing={
              selectedRoute.destination_id == null ||
              !destinationById.get(selectedRoute.destination_id)
            }
            destinationUpdatedAt={
              selectedRoute.destination_id != null
                ? destinationById.get(selectedRoute.destination_id)?.updated_at ?? null
                : null
            }
            tab={detailTab}
            onTabChange={setDetailTab}
            processingStatuses={selectedRouteId != null ? statusByRoute[selectedRouteId] : undefined}
            statusesPending={statusesLoading && selectedRouteId != null && statusByRoute[selectedRouteId] === undefined}
          />
        ) : (
          <section
            className="flex min-h-[12rem] items-center justify-center rounded-lg border border-dashed border-slate-200/90 p-6 text-center dark:border-gdc-border"
            data-testid="route-processing-detail-empty"
          >
            <p className="text-[12px] text-slate-500 dark:text-gdc-muted">{ROUTE_PROCESSING_COPY.selectRouteDetail}</p>
          </section>
        )}
      </div>
    </section>
  )
}
