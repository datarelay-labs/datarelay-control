import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ClipboardCopy,
  Loader2,
  Play,
  XCircle,
  Zap,
} from 'lucide-react'
import { memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { fetchDestinationsList, type DestinationListItem } from '../../../api/gdcDestinations'
import { deliveryProofStatusLabel, nextDeliveryProofPrior, type ExactRunDeliveryProof, type PriorDeliveryProof } from './deploy-delivery-proof'
import { proveStreamRunOnce } from './prove-stream-run-once'
import { isDestinationConnectivityVerified } from '../../../utils/destination-connectivity-health'
import {
  connectorDetailPath,
  logsExplorerPath,
  NAV_PATH,
  streamEditPath,
  streamRuntimePath,
} from '../../../config/nav-paths'
import { cn } from '../../../lib/utils'
import { buttonClassName } from '../../ui/button-classes'
import { WIZARD_LABEL } from '../../../lib/operator-vocabulary'
import {
  computeDeployReadiness,
  buildRouteProcessingSummary,
  computeRouteDeployReadiness,
  type DeployChecklistCategory,
  type DeployReadinessSnapshot,
  type RouteDeployReadinessSnapshot,
  type RouteDeployHealth,
  type RouteProcessingSummary,
} from './wizard-deploy-readiness'
import {
  deployIntentPersistLabel,
  formatProjectedCountLine,
} from './wizard-deploy-projection'
import { RouteProcessingConcernRow } from '../route-processing/route-processing-concern-row'
import { RouteDeployReadinessBadge } from '../route-processing/route-processing-status-badge'
import {
  ROUTE_PROCESSING_CONCERN_KEYS,
  ROUTE_PROCESSING_CONCERN_LABEL,
  routeProcessingStatusDisplayLabel,
} from '../route-processing/route-processing-labels'
import { DataProtectionReviewSummary } from './data-protection-review-summary'
import {
  buildFullRequestUrl,
  effectiveRequestHeaders,
  wizardEffectiveMappedFieldCount,
  wizardTransformReady,
  type AuthType,
  type WizardLegacySubstepKey,
  type WizardState,
} from './wizard-state'
import {
  wizardCreateIsConfigurationIncomplete,
  wizardCreateIsStartEligible,
} from './wizard-create-fail-closed'
import { formatTimestampWithResolvedTimezone } from '../../../lib/platform-timestamps'
import { formatApiErrorMessage } from '../../../lib/api-error-message'
import { PUSH_SOURCE_RUN_NOTE, resolveSourceTypePresentation } from '../../../utils/sourceTypePresentation'

export type StepDeployProps = {
  state: WizardState
  busy?: boolean
  isStarting?: boolean
  /** When false, hide Start Stream and Run Once. Defaults to true for the create wizard. */
  canRuntimeControl?: boolean
  onStart: () => void
  onNavigateToLegacySubstep: (key: WizardLegacySubstepKey) => void
  /** Edit mode supplies the scheduler state of the existing Stream. */
  existingStreamSchedulerActive?: boolean
  /** Create wizard: the created Stream was already started, so Start Stream has nothing left to do. */
  createdStreamActive?: boolean
  /** Edit mode: block Start and Run Once until the visible draft matches a confirmed save. */
  runtimeVerificationBlocked?: boolean
  /** Edit mode shares one Run Once controller with the page header. */
  sharedRunOnce?: {
    busy: boolean
    proof: ExactRunDeliveryProof | null
    error: string | null
    onRunOnce: () => void
  } | null
}

function formatScheduleHuman(sec: number): string {
  if (!Number.isFinite(sec) || sec <= 0) return '—'
  if (sec % 3600 === 0) return `Every ${sec / 3600} hour${sec === 3600 ? '' : 's'}`
  if (sec % 60 === 0) {
    const m = sec / 60
    return `Every ${m} minute${m === 1 ? '' : 's'}`
  }
  return `Every ${sec} seconds`
}

function formatTimestamp(ms: number | null): string {
  if (ms == null) return '—'
  return Number.isFinite(ms) ? formatTimestampWithResolvedTimezone(new Date(ms).toISOString()) : '—'
}

function formatIsoDate(iso: string | null | undefined): string {
  return formatTimestampWithResolvedTimezone(iso, { precision: 'second' })
}

function formatStreamDisplayId(id: number, createdIso?: string | null): string {
  let y = new Date().getFullYear()
  if (createdIso) {
    try {
      y = new Date(createdIso).getFullYear()
    } catch {
      /* keep current year */
    }
  }
  return `STR-${y}-${String(id).padStart(6, '0')}`
}

/** Database, S3, file and webhook sources sign in with their own fields, not with an HTTP auth type. */
function usesConnectorCredentials(sourceType: string | null | undefined): boolean {
  return Boolean(sourceType) && !String(sourceType).toUpperCase().startsWith('HTTP')
}

function authTypeLabel(authType: AuthType): string {
  switch (authType) {
    case 'NO_AUTH':
      return 'No auth'
    case 'API_KEY':
      return 'API Key'
    case 'OAUTH2_CLIENT_CREDENTIALS':
      return 'OAuth2'
    case 'JWT_REFRESH_TOKEN':
      return 'JWT refresh'
    case 'SESSION_LOGIN':
      return 'Session login'
    default:
      return authType.replace(/_/g, ' ')
  }
}

function RouteReadinessIcon({ status }: { status: RouteDeployHealth['status'] }) {
  if (status === 'ready') {
    return <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-600 dark:text-emerald-400" aria-hidden />
  }
  if (status === 'warning') {
    return <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-500" aria-hidden />
  }
  return <XCircle className="h-3.5 w-3.5 shrink-0 text-red-600 dark:text-red-400" aria-hidden />
}

function DeployRouteIntentNotice() {
  return (
    <div
      className="rounded-md border border-slate-200/90 bg-slate-50/80 px-3 py-2 dark:border-gdc-border dark:bg-gdc-section/60"
      data-testid="deploy-route-processing-intent-notice"
    >
      <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-600 dark:text-gdc-muted">
        Route Processing Intent
      </p>
      <p className="mt-1 text-[11px] leading-relaxed text-slate-700 dark:text-gdc-mutedStrong">
        Shows the route processing configuration selected for deployment. Complete Transform overrides persist as route
        Transform; Intent-only concerns may still differ from post-deploy effective config.
      </p>
    </div>
  )
}

function DeployRouteReadinessSummary({ snapshot }: { snapshot: RouteDeployReadinessSnapshot }) {
  return (
    <div data-testid="deploy-route-readiness-summary">
      <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-gdc-muted">
        Route Readiness
      </p>
      {snapshot.routes.length === 0 ? (
        <p className="mt-2 text-[11px] text-slate-600 dark:text-gdc-muted">No routes configured.</p>
      ) : (
        <ul className="mt-2 space-y-1.5">
          {snapshot.routes.map((route) => (
            <li
              key={route.routeKey}
              className="flex items-center gap-2 text-[11px] text-slate-800 dark:text-slate-100"
              data-testid={`deploy-route-readiness-row-${route.routeKey}`}
            >
              <RouteReadinessIcon status={route.status} />
              <span className="min-w-0 flex-1 truncate font-medium">{route.label}</span>
              <span className="shrink-0 text-[10px] text-slate-500 dark:text-gdc-muted">{route.statusLabel}</span>
            </li>
          ))}
        </ul>
      )}
      {snapshot.totalRoutes > 0 ? (
        <dl className="mt-3 space-y-1 border-t border-slate-100 pt-3 text-[11px] dark:border-gdc-border">
          <div className="flex justify-between gap-3">
            <dt className="text-slate-600 dark:text-gdc-muted">Ready Routes</dt>
            <dd className="font-semibold text-slate-900 dark:text-slate-100" data-testid="deploy-route-ready-count">
              {snapshot.readyCount} / {snapshot.totalRoutes}
            </dd>
          </div>
          <div className="flex justify-between gap-3">
            <dt className="text-slate-600 dark:text-gdc-muted">Warning Routes</dt>
            <dd className="font-semibold text-slate-900 dark:text-slate-100" data-testid="deploy-route-warning-count">
              {snapshot.warningCount} / {snapshot.totalRoutes}
            </dd>
          </div>
        </dl>
      ) : null}
    </div>
  )
}

function DeployRouteOverrideList({
  summary,
  routeReadiness,
}: {
  summary: RouteProcessingSummary
  routeReadiness: RouteDeployReadinessSnapshot
}) {
  const { projectedCounts } = summary
  return (
    <div data-testid="deploy-route-override-list">
      <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-gdc-muted">
        Projected Status Counts
      </p>
      <ul className="mt-1.5 space-y-1">
        {ROUTE_PROCESSING_CONCERN_KEYS.map((concern) => (
          <SummaryLine
            key={concern}
            label={ROUTE_PROCESSING_CONCERN_LABEL[concern]}
            value={formatProjectedCountLine(projectedCounts[concern])}
            data-testid={`deploy-projected-count-${concern}`}
          />
        ))}
      </ul>
      {routeReadiness.overrideRoutes.length > 0 ? (
        <div className="mt-3 border-t border-slate-100 pt-3 dark:border-gdc-border">
          <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-gdc-muted">
            Deploy Intent by Route
          </p>
          <ul className="mt-2 space-y-2">
            {routeReadiness.overrideRoutes.map((route) => (
              <li key={route.routeKey} data-testid={`deploy-route-override-${route.label}`}>
                <p className="text-[11px] font-semibold text-slate-900 dark:text-slate-100">{route.label}</p>
                <ul className="mt-0.5 space-y-0.5 pl-2">
                  {route.concerns.map(({ concern, status, persistKind }) => {
                    const persistLabel = deployIntentPersistLabel(persistKind)
                    return (
                      <li
                        key={concern}
                        className="text-[10px] text-slate-600 dark:text-gdc-muted"
                        data-testid={`deploy-route-override-${route.routeKey}-${concern}`}
                      >
                        {ROUTE_PROCESSING_CONCERN_LABEL[concern]} — {routeProcessingStatusDisplayLabel(status)}
                        {persistLabel ? ` (${persistLabel})` : ''}
                      </li>
                    )
                  })}
                </ul>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  )
}

function DeploySharedProcessingSummary({ snapshot }: { snapshot: RouteDeployReadinessSnapshot }) {
  const { sharedProcessing } = snapshot
  return (
    <div data-testid="deploy-shared-processing-summary">
      <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-gdc-muted">
        Shared Processing
      </p>
      <ul className="mt-2 space-y-1">
        {sharedProcessing.concerns.map((concern) => (
          <li key={concern} className="text-[11px] font-medium text-slate-800 dark:text-slate-100">
            {ROUTE_PROCESSING_CONCERN_LABEL[concern]}
          </li>
        ))}
      </ul>
      <p className="mt-3 text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-gdc-muted">
        Applied To
      </p>
      <p className="mt-1 text-[11px] font-semibold text-slate-900 dark:text-slate-100" data-testid="deploy-shared-processing-applied-count">
        {sharedProcessing.appliedToRouteCount} Route{sharedProcessing.appliedToRouteCount === 1 ? '' : 's'}
      </p>
    </div>
  )
}

function DeployRouteHealthCard({ route }: { route: RouteDeployHealth }) {
  return (
    <article
      className="rounded-lg border border-slate-200/90 bg-slate-50/60 p-3 dark:border-gdc-border dark:bg-gdc-elevated"
      data-testid={`deploy-route-health-card-${route.routeKey}`}
    >
      <div className="flex items-start justify-between gap-2">
        <h5 className="text-[12px] font-semibold text-slate-900 dark:text-slate-100">{route.label}</h5>
        <RouteDeployReadinessBadge
          status={route.status}
          data-testid={`deploy-route-health-status-${route.routeKey}`}
        />
      </div>
      <div className="mt-3">
        <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-gdc-muted">
          Projected Processing
        </p>
        <div className="mt-1.5 space-y-1">
          {ROUTE_PROCESSING_CONCERN_KEYS.map((concern) => (
            <RouteProcessingConcernRow key={concern} concern={concern} status={route.processing[concern]} />
          ))}
        </div>
      </div>
      {(route.warningReasons.length > 0 || route.errorReasons.length > 0) && (
        <ul className="mt-2 space-y-0.5 text-[11px] text-slate-700 dark:text-slate-300">
          {[...route.errorReasons, ...route.warningReasons].map((reason) => <li key={reason}>{reason}</li>)}
        </ul>
      )}
      {route.intentOnlyConcerns.length > 0 ? (
        <ul
          className="mt-2 space-y-0.5 border-t border-slate-200/80 pt-2 text-[10px] text-amber-800 dark:border-gdc-border dark:text-amber-200"
          data-testid={`deploy-route-intent-gaps-${route.routeKey}`}
        >
          {route.intentOnlyConcerns.map((concern) => (
            <li key={concern}>
              {ROUTE_PROCESSING_CONCERN_LABEL[concern]} — {routeProcessingStatusDisplayLabel(route.processing[concern])}{' '}
              (Intent only)
            </li>
          ))}
        </ul>
      ) : null}
    </article>
  )
}

function DeployRouteHealthCards({ snapshot }: { snapshot: RouteDeployReadinessSnapshot }) {
  if (snapshot.routes.length === 0) return null
  return (
    <section
      className="rounded-xl border border-slate-200/80 bg-slate-50/50 p-4 dark:border-gdc-border dark:bg-gdc-elevated"
      data-testid="deploy-route-health-cards"
    >
      <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-100">Route Health</h4>
      <p className="mt-1 text-xs text-slate-500 dark:text-gdc-muted">Deploy intent — projected status per route.</p>
      <div className="mt-3 grid gap-3 sm:grid-cols-2">
        {snapshot.routes.map((route) => (
          <DeployRouteHealthCard key={route.routeKey} route={route} />
        ))}
      </div>
    </section>
  )
}

const EditLink = memo(function EditLink({
  stepKey,
  label,
  onNavigateToLegacySubstep,
}: {
  stepKey: WizardLegacySubstepKey
  label?: string
  onNavigateToLegacySubstep: (k: WizardLegacySubstepKey) => void
}) {
  return (
    <button
      type="button"
      onClick={() => onNavigateToLegacySubstep(stepKey)}
      className="inline-flex items-center gap-0.5 text-xs font-semibold text-slate-700 hover:underline dark:text-slate-200"
    >
      {label ?? 'Edit'}
      <ChevronRight className="h-3 w-3" aria-hidden />
    </button>
  )
})

function DeployStatusBanner({ readiness }: { readiness: DeployReadinessSnapshot }) {
  const tone =
    readiness.status === 'ready'
      ? 'ok'
      : readiness.status === 'ready_with_warnings'
        ? 'warn'
        : 'err'

  const description =
    readiness.status === 'ready'
      ? 'Your stream configuration is valid. Create & Start Stream to begin collecting events.'
      : readiness.status === 'ready_with_warnings'
        ? 'Minimum requirements are met, but some checklist items need attention. You may still deploy.'
        : 'Complete required wizard steps before creating this stream.'

  const Icon = tone === 'ok' ? CheckCircle2 : AlertTriangle
  // The banner only ever points at rows the checklist below actually renders in red.
  const blockingRows = readiness.categories.filter((category) => category.tone === 'err')

  return (
    <section
      className={cn(
        'rounded-xl border px-5 py-4 shadow-sm',
        tone === 'ok'
          ? 'border-emerald-200/80 bg-emerald-500/[0.07] dark:border-emerald-500/30 dark:bg-emerald-500/10'
          : tone === 'warn'
            ? 'border-amber-200/80 bg-amber-500/[0.06] dark:border-amber-500/35 dark:bg-amber-500/10'
            : 'border-red-200/80 bg-red-500/[0.06] dark:border-red-500/35 dark:bg-red-500/10',
      )}
      data-testid="deploy-status-banner"
    >
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex min-w-0 items-start gap-3">
          <Icon
            className={cn(
              'mt-0.5 h-6 w-6 shrink-0',
              tone === 'ok' && 'text-emerald-600 dark:text-emerald-400',
              tone === 'warn' && 'text-amber-600 dark:text-amber-400',
              tone === 'err' && 'text-red-600 dark:text-red-400',
            )}
            aria-hidden
          />
          <div className="min-w-0">
            <p className="text-sm font-medium text-slate-600 dark:text-slate-400">Am I ready to deploy?</p>
            <p
              className={cn(
                'text-2xl font-semibold tracking-tight',
                tone === 'ok' && 'text-emerald-700 dark:text-emerald-300',
                tone === 'warn' && 'text-amber-700 dark:text-amber-300',
                tone === 'err' && 'text-red-700 dark:text-red-300',
              )}
              data-testid="deploy-status-label"
            >
              {readiness.statusLabel}
            </p>
            <p className="mt-1 text-sm leading-relaxed text-slate-700 dark:text-gdc-mutedStrong">{description}</p>
          </div>
        </div>
        {!readiness.canCreate ? (
          <div
            className="shrink-0 rounded-lg border border-red-200/70 bg-white/70 px-3 py-2 text-sm font-medium text-red-700 dark:border-red-500/30 dark:bg-red-950/30 dark:text-red-200 sm:max-w-sm"
            data-testid="deploy-blocking-reasons"
          >
            <p>Resolve red checklist items before creating.</p>
            {blockingRows.length > 0 ? (
              <ul className="mt-1 list-inside list-disc text-xs font-normal">
                {blockingRows.map((row) => (
                  <li key={row.key}>
                    <span className="font-semibold">{row.label}:</span> {row.summary}
                  </li>
                ))}
              </ul>
            ) : null}
          </div>
        ) : null}
      </div>
    </section>
  )
}

function DeployChecklist({
  categories,
  onNavigateToLegacySubstep,
}: {
  categories: DeployChecklistCategory[]
  onNavigateToLegacySubstep: (key: WizardLegacySubstepKey) => void
}) {
  return (
    <section
      className="rounded-xl border border-slate-200/80 bg-white p-4 shadow-sm dark:border-gdc-border dark:bg-gdc-card"
      data-testid="deploy-checklist"
    >
      <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-100">Deployment checklist</h4>
      <ul className="mt-3 space-y-2">
        {categories.map((category) => (
          <li
            key={category.key}
            className="flex items-start justify-between gap-3 rounded-lg border border-slate-100/90 px-3 py-2.5 text-sm dark:border-gdc-border"
            data-testid={`deploy-checklist-${category.key}`}
          >
            <div className="min-w-0">
              <div className="flex items-center gap-2 font-semibold text-slate-900 dark:text-slate-100">
                {category.tone === 'ok' ? (
                  <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600 dark:text-emerald-400" aria-hidden />
                ) : category.tone === 'warn' ? (
                  <AlertTriangle className="h-4 w-4 shrink-0 text-amber-500" aria-hidden />
                ) : (
                  <AlertTriangle className="h-4 w-4 shrink-0 text-red-600 dark:text-red-400" aria-hidden />
                )}
                <span>{category.label}</span>
              </div>
              <p className="mt-0.5 pl-6 text-xs text-slate-600 dark:text-gdc-muted">{category.summary}</p>
              {category.detail ? (
                <p className="mt-0.5 pl-6 text-xs text-slate-500 dark:text-gdc-muted">{category.detail}</p>
              ) : null}
            </div>
            <EditLink stepKey={category.stepKey} onNavigateToLegacySubstep={onNavigateToLegacySubstep} />
          </li>
        ))}
      </ul>
    </section>
  )
}

function DeployRouteDetailsDisclosure({
  routeProcessingSummary,
  routeDeployReadiness,
  defaultExpanded = false,
  children,
}: {
  routeProcessingSummary: RouteProcessingSummary
  routeDeployReadiness: RouteDeployReadinessSnapshot | null
  defaultExpanded?: boolean
  children: ReactNode
}) {
  const [expanded, setExpanded] = useState(defaultExpanded)
  const readyCount = routeDeployReadiness?.readyCount ?? 0
  const totalRoutes = routeProcessingSummary.totalRoutes

  useEffect(() => {
    if (defaultExpanded) setExpanded(true)
  }, [defaultExpanded])

  return (
    <section
      className="rounded-xl border border-slate-200/80 bg-white shadow-sm dark:border-gdc-border dark:bg-gdc-card"
      data-testid="deploy-route-details"
    >
      <button
        type="button"
        onClick={() => setExpanded((open) => !open)}
        className="flex w-full items-center justify-between gap-2 px-4 py-3 text-left"
        aria-expanded={expanded}
        data-testid="deploy-route-details-toggle"
      >
        <div className="min-w-0">
          <span className="text-sm font-semibold text-slate-900 dark:text-slate-100">Route delivery details</span>
          <p className="mt-0.5 text-xs text-slate-500 dark:text-gdc-muted">
            {totalRoutes} route{totalRoutes === 1 ? '' : 's'} configured
            {routeDeployReadiness ? ` · ${readyCount}/${totalRoutes} ready` : ' · readiness unavailable'}
          </p>
        </div>
        <ChevronDown
          className={cn('h-4 w-4 shrink-0 text-slate-500 dark:text-gdc-muted transition-transform', expanded && 'rotate-180')}
          aria-hidden
        />
      </button>
      {expanded ? <div className="space-y-4 border-t border-slate-100 px-4 py-4 dark:border-gdc-border">{children}</div> : null}
    </section>
  )
}

function DeployConfigurationSummary({
  state,
  destinations,
  onNavigateToLegacySubstep,
}: {
  state: WizardState
  destinations: DestinationListItem[]
  onNavigateToLegacySubstep: (key: WizardLegacySubstepKey) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const isRemote = state.connector.sourceType === 'REMOTE_FILE_POLLING'
  const fullUrl = buildFullRequestUrl(state.connector.hostBaseUrl, state.stream.endpoint)
  const mergedHeaders = effectiveRequestHeaders(state.connector, state.stream)
  const mappedCount = wizardEffectiveMappedFieldCount(state)
  const enrichmentCount = state.enrichment.filter((e) => e.fieldName.trim()).length
  const routeDrafts = state.destinations.routeDrafts
  const enabledRoutes = routeDrafts.filter((r) => r.enabled).length
  const destById = useMemo(() => new Map(destinations.map((d) => [d.id, d])), [destinations])
  const destinationLabelsByDraftKey = useMemo(() => {
    const labels = new Map<string, string>()
    for (const draft of routeDrafts) {
      const dest = destById.get(draft.destinationId)
      labels.set(draft.key, dest?.name?.trim() || `Destination #${draft.destinationId}`)
    }
    return labels
  }, [destById, routeDrafts])
  const eventArrayDisplay = state.stream.useWholeResponseAsEvent
    ? '(whole document)'
    : state.stream.eventArrayPath.trim()
      ? state.stream.eventArrayPath.trim().startsWith('$')
        ? state.stream.eventArrayPath.trim()
        : `$.${state.stream.eventArrayPath.trim()}`
      : '—'

  const templateMaterializationActive =
    state.connector.registryModuleId != null && state.connector.selectedTemplateIds.length > 0

  return (
    <section
      className="rounded-xl border border-slate-200/80 bg-white shadow-sm dark:border-gdc-border dark:bg-gdc-card"
      data-testid="deploy-configuration-summary"
    >
      <button
        type="button"
        onClick={() => setExpanded((open) => !open)}
        className="flex w-full items-center justify-between gap-2 px-4 py-3 text-left"
        aria-expanded={expanded}
      >
        <span className="text-[12px] font-semibold text-slate-900 dark:text-slate-100">Configuration Summary</span>
        <ChevronDown
          className={cn('h-4 w-4 shrink-0 text-slate-500 dark:text-gdc-muted transition-transform', expanded && 'rotate-180')}
          aria-hidden
        />
      </button>
      {expanded ? (
        <div className="space-y-4 border-t border-slate-100 px-4 py-4 dark:border-gdc-border">
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
            <SummaryChip label="Stream" value={state.stream.name.trim() || '—'} />
            <SummaryChip label="Schedule" value={formatScheduleHuman(state.stream.pollingIntervalSec)} />
            <SummaryChip label="Mapped outputs" value={String(mappedCount)} />
            <SummaryChip label="Transform rules" value={String(enrichmentCount)} />
          </div>

          {templateMaterializationActive ? (
            <div
              className="rounded-lg border border-violet-200/80 bg-violet-50/50 p-3 dark:border-violet-500/30 dark:bg-violet-500/5"
              data-testid="deploy-template-materialization"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-[12px] font-semibold text-slate-900 dark:text-slate-100">Template materialization</p>
                <EditLink stepKey="connector" label="Edit templates" onNavigateToLegacySubstep={onNavigateToLegacySubstep} />
              </div>
              <p className="mt-1 text-[11px] text-slate-600 dark:text-gdc-muted">
                Module{' '}
                <span className="font-mono text-violet-700 dark:text-violet-300">{state.connector.registryModuleId}</span>
              </p>
              <ul className="mt-2 space-y-1">
                {state.connector.selectedTemplateIds.map((templateId) => (
                  <li
                    key={templateId}
                    className="rounded-md border border-slate-200/80 bg-white px-2.5 py-1.5 text-[11px] dark:border-gdc-border dark:bg-gdc-card"
                    data-testid={`deploy-template-row-${templateId}`}
                  >
                    {templateId}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          <div className="grid gap-4 lg:grid-cols-2">
            <ConfigBlock title="Connection" edit={<EditLink stepKey="connector" onNavigateToLegacySubstep={onNavigateToLegacySubstep} />}>
              <ConfigRow label={WIZARD_LABEL.sourceConnection} value={state.connector.connectorName.trim() || '—'} />
              <ConfigRow
                label="Auth"
                value={
                  state.connector.authType === 'NO_AUTH' && usesConnectorCredentials(state.connector.sourceType)
                    ? 'Saved in the connector'
                    : authTypeLabel(state.connector.authType)
                }
              />
              <ConfigRow
                label="Last tested"
                value={state.apiTest.status === 'success' ? formatTimestamp(state.apiTest.finishedAt) : '—'}
              />
            </ConfigBlock>

            <ConfigBlock title={isRemote ? 'Remote files' : 'Request'} edit={<EditLink stepKey="stream" onNavigateToLegacySubstep={onNavigateToLegacySubstep} />}>
              {isRemote ? (
                <>
                  <ConfigRow label="Directory" value={state.stream.remoteDirectory.trim() || '—'} mono />
                  <ConfigRow label="File pattern" value={state.stream.filePattern.trim() || '*'} mono />
                </>
              ) : (
                <>
                  <ConfigRow label="Method" value={state.stream.httpMethod} />
                  <ConfigRow label="URL" value={fullUrl || '—'} mono />
                  <ConfigRow label="Headers" value={Object.keys(mergedHeaders).length ? Object.keys(mergedHeaders).join(', ') : 'None'} />
                </>
              )}
              <ConfigRow label="Record path" value={eventArrayDisplay} mono />
            </ConfigBlock>

            <ConfigBlock title={WIZARD_LABEL.syncPosition} edit={<EditLink stepKey="preview" onNavigateToLegacySubstep={onNavigateToLegacySubstep} />}>
              <ConfigRow
                label={WIZARD_LABEL.checkpointField}
                value={state.stream.checkpointSourcePath.trim() || 'Not set'}
                mono
              />
              <ConfigRow label={WIZARD_LABEL.checkpointType} value={state.stream.checkpointFieldType || '—'} />
              {state.connector.sourceType === 'HTTP_API_POLLING' && state.stream.checkpointSourcePath.trim() ? (
                <p className="text-[11px] leading-relaxed text-slate-600 dark:text-gdc-muted" data-testid="deploy-first-run-note">
                  The first run has no saved position yet, so it sends the same start value as a test without a saved position:
                  0 where the request asks for a time or cursor. If the API then returns only its newest events, collect the
                  older ones with Run Backfill on the Stream page after the start, or use {'{{start_ts}}'} in the request to
                  begin 24 hours back.
                </p>
              ) : null}
            </ConfigBlock>

            <ConfigBlock title="Delivery" edit={<EditLink stepKey="destinations" onNavigateToLegacySubstep={onNavigateToLegacySubstep} />}>
              <ConfigRow label={WIZARD_LABEL.deliveryPaths} value={`${routeDrafts.length} total · ${enabledRoutes} enabled`} />
              {routeDrafts.slice(0, 3).map((route) => {
                const dest = destById.get(route.destinationId)
                return (
                  <ConfigRow
                    key={route.key}
                    label={dest?.name?.trim() || `Destination #${route.destinationId}`}
                    value={route.enabled ? 'Enabled' : 'Disabled'}
                  />
                )
              })}
            </ConfigBlock>

            <div
              className="rounded-lg border border-slate-200/80 p-3 dark:border-gdc-border lg:col-span-2"
              data-testid="deploy-data-protection"
            >
              <div className="flex flex-wrap items-start justify-between gap-2">
                <DataProtectionReviewSummary
                  dataProtection={state.dataProtection}
                  routeDrafts={routeDrafts}
                  destinationLabelsByDraftKey={destinationLabelsByDraftKey}
                />
                <EditLink stepKey="mapping" label="Edit" onNavigateToLegacySubstep={onNavigateToLegacySubstep} />
              </div>
            </div>
          </div>
        </div>
      ) : null}
    </section>
  )
}

function DeployCreatedPanel({
  state,
  isStarting,
  canRuntimeControl,
  onStart,
  onNavigateToLegacySubstep,
  runtimeVerificationBlocked = false,
  sharedRunOnce = null,
  existingStreamSchedulerActive,
  createdStreamActive = false,
}: {
  state: WizardState
  isStarting: boolean
  canRuntimeControl: boolean
  onStart: () => void
  onNavigateToLegacySubstep: (key: WizardLegacySubstepKey) => void
  runtimeVerificationBlocked?: boolean
  sharedRunOnce?: StepDeployProps['sharedRunOnce']
  existingStreamSchedulerActive?: boolean
  createdStreamActive?: boolean
}) {
  const schedulerActive = existingStreamSchedulerActive === true || createdStreamActive
  const outcome = state.outcome
  const streamNumericId = outcome?.streamId ?? null
  const streamSlug = streamNumericId != null ? String(streamNumericId) : 'new'
  const displayId =
    streamNumericId != null ? formatStreamDisplayId(streamNumericId, outcome?.createdAt ?? null) : '—'
  const [copyFlash, setCopyFlash] = useState(false)
  const [runBusy, setRunBusy] = useState(false)
  const [runError, setRunError] = useState<string | null>(null)
  const [deliveryProof, setDeliveryProof] = useState<ExactRunDeliveryProof | null>(null)
  const priorProofRef = useRef<PriorDeliveryProof | null>(null)

  useEffect(() => {
    setDeliveryProof(null)
    setRunError(null)
    priorProofRef.current = null
  }, [streamNumericId])

  const handleCopyId = useCallback(async () => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(displayId)
        setCopyFlash(true)
        window.setTimeout(() => setCopyFlash(false), 1600)
      }
    } catch {
      /* ignore */
    }
  }, [displayId])

  const pushSource = resolveSourceTypePresentation(state.connector.sourceType).runtime.usesPushIngest
  const displayedRunBusy = sharedRunOnce ? sharedRunOnce.busy : runBusy
  const displayedRunError = sharedRunOnce ? sharedRunOnce.error : runError
  const displayedProof = sharedRunOnce ? sharedRunOnce.proof : deliveryProof

  const handleRunOnce = useCallback(async () => {
    if (!canRuntimeControl || streamNumericId == null || displayedRunBusy || isStarting || runtimeVerificationBlocked) return
    if (sharedRunOnce) {
      sharedRunOnce.onRunOnce()
      return
    }
    setRunBusy(true)
    setRunError(null)
    setDeliveryProof(null)
    try {
      const proof = await proveStreamRunOnce(streamNumericId, priorProofRef.current)
      priorProofRef.current = nextDeliveryProofPrior(streamNumericId, priorProofRef.current, proof)
      setDeliveryProof(proof)
    } catch (e) {
      setDeliveryProof(null)
      setRunError(formatApiErrorMessage(e))
    } finally {
      setRunBusy(false)
    }
  }, [canRuntimeControl, displayedRunBusy, isStarting, runtimeVerificationBlocked, sharedRunOnce, streamNumericId])

  const createdTone =
    (outcome?.errors?.length ?? 0) > 0 ||
    (outcome?.dataProtectionWarnings?.length ?? 0) > 0 ||
    (outcome?.schemaDriftPolicyWarnings?.length ?? 0) > 0
      ? 'warning'
      : 'success'

  return (
    <section
      className={cn(
        'rounded-xl border p-4 shadow-sm',
        createdTone === 'success'
          ? 'border-emerald-200/90 bg-white dark:border-emerald-500/25 dark:bg-gdc-card'
          : 'border-amber-200/90 bg-white dark:border-amber-500/25 dark:bg-gdc-card',
      )}
      data-testid="deploy-created-panel"
    >
      <div className="flex items-start gap-3">
        {createdTone === 'success' ? (
          <CheckCircle2 className="h-5 w-5 shrink-0 text-emerald-600 dark:text-emerald-400" aria-hidden />
        ) : (
          <AlertTriangle className="h-5 w-5 shrink-0 text-amber-600 dark:text-amber-400" aria-hidden />
        )}
        <div className="min-w-0 flex-1 space-y-3">
          <div>
            <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-50">
              {existingStreamSchedulerActive !== undefined
                ? existingStreamSchedulerActive ? 'Existing Stream · scheduler active' : 'Existing Stream'
                : createdTone === 'success' ? 'Stream created successfully' : 'Stream created with warnings'}
            </h4>
            <p className="mt-0.5 text-[12px] text-slate-600 dark:text-gdc-muted">
              {state.startMessage?.trim() || 'Your stream is ready. Use the actions below to verify delivery or open runtime.'}
            </p>
          </div>

          {streamNumericId != null ? (
            <div className="flex flex-wrap items-center gap-3 text-[12px]">
              <div>
                <span className="font-medium text-slate-500 dark:text-gdc-muted">Stream ID </span>
                <span className="font-mono font-semibold text-slate-800 dark:text-slate-100">{displayId}</span>
                <button
                  type="button"
                  onClick={() => void handleCopyId()}
                  className="ml-2 inline-flex items-center gap-1 rounded-md border border-slate-200/90 bg-white px-2 py-0.5 text-[11px] font-semibold text-violet-700 hover:bg-slate-50 dark:border-gdc-borderStrong dark:bg-gdc-elevated dark:text-violet-300"
                >
                  <ClipboardCopy className="h-3 w-3" aria-hidden />
                  {copyFlash ? 'Copied' : 'Copy'}
                </button>
              </div>
              <div>
                <span className="font-medium text-slate-500 dark:text-gdc-muted">Created </span>
                <span className="text-slate-800 dark:text-slate-100">{formatIsoDate(outcome?.createdAt ?? null)}</span>
              </div>
            </div>
          ) : null}

          {outcome?.reconciliationNote ? (
            <p
              className="text-[11px] font-medium text-amber-900 dark:text-amber-100"
              data-testid="deploy-reconciliation-note"
            >
              {outcome.reconciliationNote}
            </p>
          ) : null}

          {outcome?.errors?.length ? (
            <ul className="list-disc space-y-1 pl-5 text-[11px] text-amber-900 dark:text-amber-100">
              {outcome.errors.map((error, idx) => (
                <li key={idx} className="break-words">
                  {error}
                </li>
              ))}
            </ul>
          ) : null}

          {outcome?.dataProtectionWarnings?.length ? (
            <ul
              className="list-disc space-y-1 pl-5 text-[11px] text-amber-900 dark:text-amber-100"
              data-testid="deploy-data-protection-warnings"
            >
              {outcome.dataProtectionWarnings.map((warning, idx) => (
                <li key={idx} className="break-words">
                  {warning}
                </li>
              ))}
            </ul>
          ) : null}

          {outcome?.schemaDriftPolicyWarnings?.length ? (
            <ul
              className="list-disc space-y-1 pl-5 text-[11px] text-amber-900 dark:text-amber-100"
              data-testid="deploy-schema-drift-policy-warnings"
            >
              {outcome.schemaDriftPolicyWarnings.map((warning, idx) => (
                <li key={idx} className="break-words">
                  {warning}
                </li>
              ))}
            </ul>
          ) : null}

          <div className="flex flex-wrap gap-2">
            {canRuntimeControl ? (
              <button
                type="button"
                onClick={() => {
                  if (displayedRunBusy || isStarting || runtimeVerificationBlocked || schedulerActive) return
                  onStart()
                }}
                disabled={!wizardCreateIsStartEligible(outcome) || isStarting || displayedRunBusy || runtimeVerificationBlocked || schedulerActive}
                className={buttonClassName({ variant: 'secondary' })}
                title={
                  wizardCreateIsConfigurationIncomplete(outcome)
                    ? 'Resolve configuration errors before starting'
                    : undefined
                }
              >
                {isStarting ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden /> : <Zap className="h-3.5 w-3.5" aria-hidden />}
                {isStarting
                  ? 'Starting…'
                  : schedulerActive
                    ? 'Already active'
                    : wizardCreateIsConfigurationIncomplete(outcome)
                      ? 'Start Blocked'
                      : 'Start Stream'}
              </button>
            ) : null}
            {canRuntimeControl && !pushSource ? (
              <button
                type="button"
                onClick={() => void handleRunOnce()}
                disabled={streamNumericId == null || displayedRunBusy || isStarting || runtimeVerificationBlocked}
                className="inline-flex h-9 items-center gap-1.5 rounded-md border border-slate-200/90 bg-white px-3 text-[12px] font-semibold text-slate-800 shadow-sm hover:bg-slate-50 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-100"
              >
                {displayedRunBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden /> : <Play className="h-3.5 w-3.5" aria-hidden />}
                {displayedRunBusy ? 'Running…' : 'Run Once'}
              </button>
            ) : null}
            {streamNumericId != null ? (
              <>
                <Link
                  to={streamRuntimePath(streamSlug)}
                  className="inline-flex h-9 items-center rounded-md border border-slate-200/90 bg-white px-3 text-[12px] font-semibold text-violet-700 hover:bg-slate-50 dark:border-gdc-border dark:bg-gdc-card dark:text-violet-300"
                >
                  Open runtime
                </Link>
                <Link
                  to={streamEditPath(streamSlug)}
                  className="inline-flex h-9 items-center rounded-md border border-slate-200/90 bg-white px-3 text-[12px] font-semibold text-slate-700 hover:bg-slate-50 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-200"
                >
                  Edit stream
                </Link>
                <Link
                  to={logsExplorerPath({ stream_id: streamNumericId })}
                  className="inline-flex h-9 items-center rounded-md border border-slate-200/90 bg-white px-3 text-[12px] font-semibold text-slate-700 hover:bg-slate-50 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-200"
                >
                  View logs
                </Link>
                {state.connector.connectorId != null ? (
                  <Link
                    to={connectorDetailPath(String(state.connector.connectorId))}
                    className="inline-flex h-9 items-center rounded-md border border-slate-200/90 bg-white px-3 text-[12px] font-semibold text-slate-700 hover:bg-slate-50 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-200"
                  >
                    Source connection
                  </Link>
                ) : null}
                <Link
                  to={NAV_PATH.routes}
                  className="inline-flex h-9 items-center rounded-md border border-slate-200/90 bg-white px-3 text-[12px] font-semibold text-slate-700 hover:bg-slate-50 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-200"
                >
                  Inspect Data Flows
                </Link>
              </>
            ) : null}
            <button
              type="button"
              onClick={() => onNavigateToLegacySubstep('mapping')}
              className="inline-flex h-9 items-center rounded-md border border-transparent px-1 text-[12px] font-semibold text-slate-600 hover:text-slate-900 dark:text-gdc-muted dark:hover:text-slate-100"
            >
              Back to Route Processing
            </button>
          </div>
          {streamNumericId != null ? (
            <p className="text-[11px] leading-5 text-slate-600 dark:text-gdc-mutedStrong" data-testid="deploy-data-flows-guidance">
              Inspect Data Flows for the saved Stream → Route → Destination topology.
              Gateway status does not confirm receiver ingestion; check Runtime and delivery logs for evidence.
            </p>
          ) : null}
          {canRuntimeControl && pushSource ? (
            <p className="text-[11px] leading-5 text-slate-600 dark:text-gdc-mutedStrong" data-testid="deploy-push-source-note">
              {PUSH_SOURCE_RUN_NOTE}
            </p>
          ) : null}
          {displayedRunError ? (
            <p className="text-[11px] font-medium text-red-700 dark:text-red-300">{displayedRunError}</p>
          ) : null}
          {displayedProof ? (
            <div
              className="space-y-1 rounded-md border border-slate-200/80 p-2 text-[11px] text-slate-700 dark:border-gdc-border dark:text-slate-200"
              data-testid="deploy-delivery-proof"
              data-status={displayedProof.status}
            >
              <p className="font-semibold">{deliveryProofStatusLabel(displayedProof.status)}</p>
              <p data-testid="deploy-delivery-proof-scope">
                Delivery check for stream {streamNumericId}
                {state.stream.name.trim() ? ` (${state.stream.name.trim()})` : ''}.
                {(outcome?.materializedStreamIds?.length ?? 0) > 1
                  ? ' This result does not prove the other materialized streams.'
                  : ''}
              </p>
              <p>{displayedProof.reason}</p>
              <p>Run id: {displayedProof.runtimeRunId ?? '—'}</p>
              {displayedProof.status === 'held' || displayedProof.status === 'no_events' ? null : (
                <p>Evidence: {displayedProof.evidenceAt ?? 'none'}</p>
              )}
              {displayedProof.routes.map((route) => (
                <p
                  key={`${route.routeId ?? 'none'}-${route.destinationId ?? 'none'}`}
                  data-testid={`deploy-delivery-route-${route.routeId ?? 'none'}`}
                >
                  {route.scope === 'dynamic' ? 'Dynamic target' : `Route ${route.routeId ?? '—'}`} · {route.destinationLabel} · {route.status}
                  {route.evidenceAt ? ` · ${route.evidenceAt}` : ''}
                </p>
              ))}
              {streamNumericId != null && displayedProof.runtimeRunId ? (
                <Link
                  to={logsExplorerPath({ stream_id: streamNumericId, run_id: displayedProof.runtimeRunId })}
                  data-testid="deploy-delivery-proof-logs"
                >
                  View this run
                </Link>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    </section>
  )
}

export function StepDeploy({
  state,
  busy = false,
  isStarting = false,
  canRuntimeControl = true,
  onStart,
  onNavigateToLegacySubstep,
  runtimeVerificationBlocked = false,
  sharedRunOnce = null,
  existingStreamSchedulerActive,
  createdStreamActive = false,
}: StepDeployProps) {
  const created = state.outcome?.streamId != null
  const [destinations, setDestinations] = useState<DestinationListItem[]>([])
  /** True when fetchDestinationsList returned null (failure), not a valid empty catalog. */
  const [catalogLoadFailed, setCatalogLoadFailed] = useState(false)

  useEffect(() => {
    let cancelled = false
    void (async () => {
      const rows = await fetchDestinationsList()
      if (cancelled) return
      if (rows === null) {
        // Failure != empty: do not invent "Destination not found" from a load error.
        setCatalogLoadFailed(true)
        return
      }
      setCatalogLoadFailed(false)
      setDestinations(rows)
    })()
    return () => {
      cancelled = true
    }
  }, [])

  const connectivityForRoutes = useMemo(() => {
    const routeDrafts = state.destinations.routeDrafts
    if (routeDrafts.length === 0) return { ok: true, failed: false, unknown: false }
    if (catalogLoadFailed) return { ok: false, failed: false, unknown: true }
    const destById = new Map(destinations.map((d) => [d.id, d]))
    let failed = false
    let unknown = false
    let udpReceiptUnconfirmed = false
    for (const route of routeDrafts) {
      const meta = destById.get(route.destinationId)
      if (!meta) {
        unknown = true
        continue
      }
      if (meta.last_connectivity_test_success === false) failed = true
      else if (!isDestinationConnectivityVerified(meta)) {
        unknown = true
        if (meta.destination_type === 'SYSLOG_UDP' && meta.last_connectivity_test_success === true) udpReceiptUnconfirmed = true
      }
    }
    return { ok: !failed && !unknown, failed, unknown, udpReceiptUnconfirmed }
  }, [catalogLoadFailed, destinations, state.destinations.routeDrafts])

  const readiness = useMemo(
    () => computeDeployReadiness(state, connectivityForRoutes),
    [connectivityForRoutes, state],
  )

  const routeProcessingSummary = useMemo(() => buildRouteProcessingSummary(state), [state])

  const routeDeployReadiness = useMemo(
    () => (catalogLoadFailed ? null : computeRouteDeployReadiness(state, destinations)),
    [catalogLoadFailed, destinations, state],
  )

  return (
    <div className="space-y-5" data-testid="wizard-step-deploy">
      <header className="space-y-1">
        <h3 className="text-lg font-semibold tracking-tight text-slate-900 dark:text-slate-50">Deploy</h3>
        <p className="max-w-3xl text-sm leading-relaxed text-slate-600 dark:text-gdc-muted">
          Deployment Decision Center — confirm readiness, then create and start delivery from the action bar.
        </p>
      </header>

      {catalogLoadFailed ? (
        <p className="rounded-md border border-red-200/80 bg-red-50 px-3 py-2 text-sm font-medium text-red-800 dark:border-red-500/40 dark:bg-red-950/40 dark:text-red-200">
          Failed to load destinations. Check authentication and API connectivity.
        </p>
      ) : null}

      {busy ? (
        <p className="flex items-center gap-2 rounded-md border border-slate-200/80 bg-slate-50 px-3 py-2 text-sm text-slate-800 dark:border-gdc-border dark:bg-gdc-section dark:text-slate-100">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
          Creating stream{isStarting ? ' and starting delivery' : ''}…
        </p>
      ) : null}

      {!created ? <DeployStatusBanner readiness={readiness} /> : null}

      <div className="grid gap-4 lg:grid-cols-[minmax(0,1.55fr)_minmax(0,0.9fr)]">
        <div className="space-y-4">
          {!created ? (
            <DeployChecklist categories={readiness.categories} onNavigateToLegacySubstep={onNavigateToLegacySubstep} />
          ) : (
            <DeployCreatedPanel
              state={state}
              isStarting={isStarting}
              canRuntimeControl={canRuntimeControl}
              onStart={onStart}
              onNavigateToLegacySubstep={onNavigateToLegacySubstep}
              runtimeVerificationBlocked={runtimeVerificationBlocked}
              sharedRunOnce={sharedRunOnce}
              existingStreamSchedulerActive={existingStreamSchedulerActive}
              createdStreamActive={createdStreamActive}
            />
          )}

          {!created ? (
            <DeployRouteDetailsDisclosure
              routeProcessingSummary={routeProcessingSummary}
              routeDeployReadiness={routeDeployReadiness}
              defaultExpanded={catalogLoadFailed}
            >
              <section
                className="rounded-xl border border-slate-200/80 bg-white p-4 dark:border-gdc-border dark:bg-gdc-card"
                data-testid="deploy-route-processing-summary"
              >
                <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-100">Route Processing</h4>
                <div className="mt-3 space-y-3">
                  <DeployRouteIntentNotice />
                </div>
                <ul className="mt-3 space-y-3 text-sm text-slate-700 dark:text-gdc-mutedStrong">
                  <SummaryLine label="Routes" value={`${routeProcessingSummary.totalRoutes} Configured`} />
                  {routeDeployReadiness ? (
                    <>
                      <li>
                        <DeployRouteReadinessSummary snapshot={routeDeployReadiness} />
                      </li>
                      <li className="pt-1">
                        <DeployRouteOverrideList summary={routeProcessingSummary} routeReadiness={routeDeployReadiness} />
                      </li>
                      <li className="border-t border-slate-100 pt-3 dark:border-gdc-border">
                        <DeploySharedProcessingSummary snapshot={routeDeployReadiness} />
                      </li>
                    </>
                  ) : (
                    <li className="text-amber-800 dark:text-amber-200">
                      Destination catalog unavailable — route readiness cannot be evaluated until destinations load.
                    </li>
                  )}
                  <SummaryLine
                    label="Enabled routes"
                    value={`${routeProcessingSummary.enabledRoutes} / ${routeProcessingSummary.totalRoutes}`}
                  />
                </ul>
              </section>
              {routeDeployReadiness ? <DeployRouteHealthCards snapshot={routeDeployReadiness} /> : null}
            </DeployRouteDetailsDisclosure>
          ) : null}

          <DeployConfigurationSummary
            state={state}
            destinations={destinations}
            onNavigateToLegacySubstep={onNavigateToLegacySubstep}
          />
        </div>

        <aside className="space-y-4">
          <section className="rounded-xl border border-slate-200/80 bg-white p-4 shadow-sm dark:border-gdc-border dark:bg-gdc-card">
            <h4 className="text-sm font-semibold text-slate-900 dark:text-slate-100">Quick summary</h4>
            <ul className="mt-3 space-y-2 text-sm text-slate-700 dark:text-gdc-mutedStrong">
              <SummaryLine label="Stream name" value={state.stream.name.trim() || '—'} />
              <SummaryLine label={WIZARD_LABEL.deliveryPaths} value={String(state.destinations.routeDrafts.length)} />
              <SummaryLine
                label={`Enabled ${WIZARD_LABEL.deliveryPaths.toLowerCase()}`}
                value={String(state.destinations.routeDrafts.filter((r) => r.enabled).length)}
              />
              <SummaryLine
                label="Output fields"
                value={
                  wizardEffectiveMappedFieldCount(state) === 0 && wizardTransformReady(state)
                    ? 'All source fields'
                    : String(wizardEffectiveMappedFieldCount(state))
                }
              />
            </ul>
          </section>

          <p className="text-xs text-slate-500 dark:text-gdc-muted">
            Manage destinations under{' '}
            <Link to={NAV_PATH.destinations} className="font-semibold text-slate-800 hover:underline dark:text-slate-200">
              Destinations
            </Link>
            .
          </p>
        </aside>
      </div>
    </div>
  )
}

function SummaryLine({
  label,
  value,
  'data-testid': testId,
}: {
  label: string
  value: string
  'data-testid'?: string
}) {
  return (
    <li className="flex justify-between gap-3" data-testid={testId}>
      <span className="text-slate-600 dark:text-gdc-muted">{label}</span>
      <span className="font-semibold text-slate-900 dark:text-slate-100">{value}</span>
    </li>
  )
}

function SummaryChip({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-lg border border-slate-200/80 bg-slate-50/80 px-3 py-2 dark:border-gdc-border dark:bg-gdc-elevated">
      <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-gdc-muted">{label}</p>
      <p className="mt-1 text-[12px] font-semibold text-slate-900 dark:text-slate-100">{value}</p>
    </div>
  )
}

function ConfigBlock({
  title,
  edit,
  children,
}: {
  title: string
  edit: ReactNode
  children: ReactNode
}) {
  return (
    <div className="rounded-lg border border-slate-200/80 p-3 dark:border-gdc-border">
      <div className="flex items-center justify-between gap-2">
        <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-500 dark:text-gdc-muted">{title}</p>
        {edit}
      </div>
      <dl className="mt-2 space-y-1.5">{children}</dl>
    </div>
  )
}

function ConfigRow({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="grid gap-0.5">
      <dt className="text-[10px] font-medium text-slate-500 dark:text-gdc-muted">{label}</dt>
      <dd className={cn('text-[11px] text-slate-800 dark:text-slate-200', mono && 'break-all font-mono')}>{value}</dd>
    </div>
  )
}
