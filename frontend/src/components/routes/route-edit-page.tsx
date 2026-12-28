import { ArrowRight, HelpCircle, Loader2, Play, Save, ShieldCheck } from 'lucide-react'
import type { ReactNode } from 'react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom'
import { cn } from '../../lib/utils'
import { StatusBadge } from '../shell/status-badge'
import { PanelChrome } from '../streams/mapping-json-tree'
import { createRoute, fetchRouteById, fetchRouteByIdFresh, isRouteStaleWriteError, updateRoute } from '../../api/gdcRoutes'
import { fetchStreamById, fetchStreamsListResult } from '../../api/gdcStreams'
import { fetchConnectorById } from '../../api/gdcConnectors'
import { fetchRouteTransformEffective, type RouteTransformEffective } from '../../api/gdcRouteTransform'
import { fetchRouteProtectionEffective, type RouteProtectionEffective } from '../../api/gdcRouteProtection'
import { fetchRouteClassificationEffective, type RouteClassificationEffective } from '../../api/gdcRouteClassification'
import { fetchRoutePolicyEffective, type RoutePolicyEffective } from '../../api/gdcRoutePolicy'
import {
  ROUTE_DELIVERY_PREVIEW_SAMPLE_EVENT,
  runRouteDeliveryPreview,
} from '../../api/gdcRuntimePreview'
import { ROUTE_EDIT_DEFAULTS, ROUTE_RUNTIME_DEFAULT_MAX_RETRY, routeFailurePolicyToApi, type RouteDeliveryMode, type RouteFailurePolicy, type RouteRetryBackoff } from './route-edit-defaults'
import {
  defaultsRouteDeliveryFormState,
  isRouteDeliveryDirty,
  type RouteDeliveryFormState,
} from './route-delivery-dirty'
import { governanceWorkspacePath, streamRuntimePath } from '../../config/nav-paths'
import { RouteDetailHealthPanel } from './route-detail-health-panel'
import { useGovernanceCapabilities } from '../../lib/governance-rbac'
import { useSessionCapabilities } from '../../lib/rbac'
import { routeRateLimitError } from '../../lib/route-rate-limit'
import { RouteEditTransformPanel } from './route-edit-transform-panel'
import { ProtectionPanel } from '../streams/protection-panel'
import { ClassificationPanel } from '../streams/classification-panel'
import { PolicyPanel } from '../streams/policy-panel'
import { fetchDestinationsList } from '../../api/gdcDestinations'
import { listAuditLogs } from '../../api/gdcAudit'
import { HelpTooltip } from '../ui/help-tooltip'
import { HELP_COPY } from '../ui/help-tooltip-copy'
import { DangerousActionDialog } from '../ui/dangerous-action-dialog'
import { WizardRouteLeaveGuard, type WizardBlockedNavigation } from '../streams/wizard/wizard-route-leave-guard'
import { formatTimestampWithResolvedTimezone } from '../../lib/platform-timestamps'
import { formatApiErrorMessage } from '../../lib/api-error-message'

type DeliveryPreviewStatus = 'idle' | 'pending' | 'success' | 'failure'

type SafeFormattedPreview = {
  routeId: number
  destinationId: number
  messageCount: number
  messageKinds: string[]
}

const MAX_FORMATTED_PREVIEW_ROWS = 3

function previewBodyKind(value: unknown): string {
  const body = value && typeof value === 'object' && !Array.isArray(value) && 'body' in value
    ? value.body
    : value
  if (typeof body === 'string') return 'Text body'
  if (Array.isArray(body)) return 'Array body'
  if (body != null && typeof body === 'object') return 'Structured body'
  if (body == null) return 'No body'
  return 'Scalar body'
}

type RouteEditTab = 'delivery' | 'transform' | 'protection' | 'classification' | 'policy'

function failurePolicyFromApi(raw: string): RouteFailurePolicy {
  const normalized = raw.trim().toLowerCase()
  if (normalized === 'retry' || normalized === 'retry_and_backoff') return 'Retry'
  if (normalized === 'pause_stream' || normalized === 'pause_stream_on_failure') return 'Pause Stream'
  if (normalized === 'disable_route' || normalized === 'disable_route_on_failure') return 'Disable Route'
  return 'Log and Continue'
}

function applyRouteDeliveryFields(found: {
  failure_policy?: string | null
  formatter_config_json?: Record<string, unknown> | null
  rate_limit_json?: Record<string, unknown> | null
}): {
  failurePolicy: RouteFailurePolicy
  deliveryMode: RouteDeliveryMode
  syslogWireMode: 'legacy' | 'rfc5425'
  rateLimitEnabled: boolean
  perSecond: number
  burstSize: number
  maxRetry: number
  retryBackoff: RouteRetryBackoff
  initialBackoffSec: number
  maxBackoffSec: number
  maxDeliveryTimeSec: number
  batchSize: number
} {
  const d = ROUTE_EDIT_DEFAULTS
  const formatter = found.formatter_config_json ?? {}
  const rate = found.rate_limit_json ?? {}
  const deliveryModeRaw = String(formatter.delivery_mode ?? d.deliveryMode)
  const deliveryMode: RouteDeliveryMode =
    deliveryModeRaw === 'Best Effort' || deliveryModeRaw === 'BEST_EFFORT' ? 'Best Effort' : 'Reliable'
  const rateEnabled = rate.enabled === true || (rate.enabled !== false && typeof rate.per_second === 'number')
  const retryBackoffRaw = String(rate.retry_backoff ?? d.retryBackoff)
  return {
    failurePolicy:
      typeof found.failure_policy === 'string' && found.failure_policy.trim()
        ? failurePolicyFromApi(found.failure_policy)
        : d.failurePolicy,
    deliveryMode,
    syslogWireMode: formatter.syslog_wire_mode === 'rfc5425' ? 'rfc5425' : 'legacy',
    rateLimitEnabled: rateEnabled,
    perSecond: typeof rate.per_second === 'number' ? rate.per_second : d.perSecond,
    burstSize: typeof rate.burst_size === 'number' ? rate.burst_size : d.burstSize,
    maxRetry: typeof rate.max_retry === 'number' ? rate.max_retry : ROUTE_RUNTIME_DEFAULT_MAX_RETRY,
    retryBackoff: retryBackoffRaw.toLowerCase() === 'linear' ? 'Linear' : 'Exponential',
    initialBackoffSec: typeof rate.initial_backoff_sec === 'number' ? rate.initial_backoff_sec : d.initialBackoffSec,
    maxBackoffSec: typeof rate.max_backoff_sec === 'number' ? rate.max_backoff_sec : d.maxBackoffSec,
    maxDeliveryTimeSec: typeof rate.max_delivery_time_sec === 'number' ? rate.max_delivery_time_sec : d.maxDeliveryTimeSec,
    batchSize: typeof rate.batch_size === 'number' ? rate.batch_size : d.batchSize,
  }
}

function Field({
  label,
  children,
  hint,
  help,
}: {
  label: string
  children: ReactNode
  hint?: string
  help?: { content: ReactNode; example?: string; ariaLabel?: string }
}) {
  return (
    <label className="flex min-w-0 flex-col gap-1 text-[11px] text-slate-600 dark:text-gdc-muted">
      <span className="flex items-center gap-1 font-semibold text-slate-700 dark:text-gdc-mutedStrong">
        {label}
        {help ? (
          <HelpTooltip
            content={help.content}
            example={help.example}
            ariaLabel={help.ariaLabel ?? `${label} help`}
          />
        ) : null}
      </span>
      {children}
      {hint ? <span className="text-[10px] text-slate-500 dark:text-gdc-muted">{hint}</span> : null}
    </label>
  )
}

const inputCls =
  'h-8 w-full rounded-md border border-slate-200 bg-white px-2 text-[12px] text-slate-900 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-100'

type RouteEditPageProps = {
  routeIdOverride?: number | null
  embedded?: boolean
  onClose?: () => void
  onSaved?: () => void
}

export function RouteEditPage({ routeIdOverride = null, embedded = false, onClose, onSaved }: RouteEditPageProps = {}) {
  const { routeId: routeIdParam = '' } = useParams<{ routeId: string }>()
  const routeId = routeIdOverride != null ? String(routeIdOverride) : routeIdParam
  const backendRouteId = /^\d+$/.test(routeId) ? Number(routeId) : null
  const isCreateMode = backendRouteId == null
  const caps = useSessionCapabilities()
  const canMutateWorkspace = caps.workspace_mutations === true
  const canOpenGovernanceWorkspace = useGovernanceCapabilities().governance_read === true
  const navigate = useNavigate()
  const location = useLocation()
  const requestedStreamId = useMemo(() => {
    const raw = new URLSearchParams(location.search).get('stream_id')
    if (!raw || !/^[1-9]\d*$/.test(raw)) return null
    const parsed = Number(raw)
    return Number.isSafeInteger(parsed) ? parsed : null
  }, [location.search])
  const d = ROUTE_EDIT_DEFAULTS

  const [routeName, setRouteName] = useState(d.routeName)
  const [description, setDescription] = useState(d.description)
  const [enabled, setEnabled] = useState(d.status === 'ENABLED')
  const [deliveryMode, setDeliveryMode] = useState<RouteDeliveryMode>(d.deliveryMode)
  const [syslogWireMode, setSyslogWireMode] = useState<'legacy' | 'rfc5425'>('legacy')
  const [savedFormatterConfig, setSavedFormatterConfig] = useState<Record<string, unknown>>({})
  const [failurePolicy, setFailurePolicy] = useState<RouteFailurePolicy>(d.failurePolicy)
  const [maxRetry, setMaxRetry] = useState(d.maxRetry)
  const [retryBackoff, setRetryBackoff] = useState<RouteRetryBackoff>(d.retryBackoff)
  const [initialBackoffSec, setInitialBackoffSec] = useState(d.initialBackoffSec)
  const [maxBackoffSec, setMaxBackoffSec] = useState(d.maxBackoffSec)
  const [maxDeliveryTimeSec, setMaxDeliveryTimeSec] = useState(d.maxDeliveryTimeSec)
  const [batchSize, setBatchSize] = useState(d.batchSize)
  const [rateLimitEnabled, setRateLimitEnabled] = useState(d.rateLimitEnabled)
  const [perSecond, setPerSecond] = useState(d.perSecond)
  const [burstSize, setBurstSize] = useState(d.burstSize)
  const [activeTab, setActiveTab] = useState<RouteEditTab>('delivery')
  const [visitedTabs, setVisitedTabs] = useState<Set<RouteEditTab>>(() => new Set<RouteEditTab>(['delivery']))
  const [transformEffective, setTransformEffective] = useState<RouteTransformEffective | null>(null)
  const [protectionEffective, setProtectionEffective] = useState<RouteProtectionEffective | null>(null)
  const [classificationEffective, setClassificationEffective] = useState<RouteClassificationEffective | null>(null)
  const [policyEffective, setPolicyEffective] = useState<RoutePolicyEffective | null>(null)
  const transformStatus = transformEffective?.processing_status ?? null
  const protectionStatus = protectionEffective?.processing_status ?? null
  const classificationStatus = classificationEffective?.processing_status ?? null
  const policyStatus = policyEffective?.processing_status ?? null
  const [backendStreamId, setBackendStreamId] = useState<number | null>(null)
  const [streamOptions, setStreamOptions] = useState<Array<{ id: number; label: string }>>([])
  const [streamCatalogLoading, setStreamCatalogLoading] = useState(isCreateMode)
  const [streamCatalogEmpty, setStreamCatalogEmpty] = useState(false)
  const [streamCatalogError, setStreamCatalogError] = useState<string | null>(null)
  const [backendDestinationId, setBackendDestinationId] = useState<number | null>(null)
  const [destinationOptions, setDestinationOptions] = useState<Array<{
    id: number
    label: string
    destinationType: string
  }>>([])
  const [destinationSource, setDestinationSource] = useState<'api' | 'empty' | 'unavailable'>('empty')
  const [isSaving, setIsSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [saveSuccess, setSaveSuccess] = useState<string | null>(null)
  const [staleConflict, setStaleConflict] = useState(false)
  const [routeUpdatedAt, setRouteUpdatedAt] = useState<string | null>(null)
  const [disableReason, setDisableReason] = useState<string | null>(null)
  const [streamLastStartedAt, setStreamLastStartedAt] = useState<string | null>(null)
  const [discardOpen, setDiscardOpen] = useState(false)
  const [refreshConfirmOpen, setRefreshConfirmOpen] = useState(false)
  const [deliveryBaseline, setDeliveryBaseline] = useState<RouteDeliveryFormState | null>(
    isCreateMode ? defaultsRouteDeliveryFormState() : null,
  )
  const [transformDirty, setTransformDirty] = useState(false)
  const [connectorLabel, setConnectorLabel] = useState('—')
  const [streamLabel, setStreamLabel] = useState('—')
  const [deliveryPreviewStatus, setDeliveryPreviewStatus] = useState<DeliveryPreviewStatus>('idle')
  const [deliveryPreviewMessage, setDeliveryPreviewMessage] = useState<string | null>(null)
  const [safeFormattedPreview, setSafeFormattedPreview] = useState<SafeFormattedPreview | null>(null)
  const previewRequestToken = useRef(0)
  const pendingNavigationRef = useRef<WizardBlockedNavigation | null>(null)
  const allowedNextPathRef = useRef<string | null>(null)
  const [exitSaveBusyNotice, setExitSaveBusyNotice] = useState(false)
  const destinationLabel = useMemo(() => {
    const found = destinationOptions.find((o) => o.id === backendDestinationId)
    return found?.label ?? '—'
  }, [destinationOptions, backendDestinationId])
  const selectedDestinationType = destinationOptions.find((option) => option.id === backendDestinationId)?.destinationType ?? ''

  const currentDeliveryForm = useMemo<RouteDeliveryFormState>(
    () => ({
      routeName,
      description,
      enabled,
      destinationId: backendDestinationId,
      deliveryMode,
      syslogWireMode,
      failurePolicy,
      maxRetry,
      retryBackoff,
      initialBackoffSec,
      maxBackoffSec,
      maxDeliveryTimeSec,
      batchSize,
      rateLimitEnabled,
      perSecond,
      burstSize,
    }),
    [
      routeName,
      description,
      enabled,
      backendDestinationId,
      deliveryMode,
      syslogWireMode,
      failurePolicy,
      maxRetry,
      retryBackoff,
      initialBackoffSec,
      maxBackoffSec,
      maxDeliveryTimeSec,
      batchSize,
      rateLimitEnabled,
      perSecond,
      burstSize,
    ],
  )

  const deliveryDirty = isRouteDeliveryDirty(deliveryBaseline, currentDeliveryForm)
  const hasUnsavedChanges = deliveryDirty || transformDirty
  const deliveryPreviewBlockedReason = useMemo(() => {
    if (isCreateMode || backendRouteId == null) {
      return 'Create and save the route before running a delivery preview.'
    }
    if (deliveryBaseline == null || backendDestinationId == null || !Number.isSafeInteger(backendDestinationId) || backendDestinationId <= 0) {
      return 'Wait for the saved Route and Destination to load before preview.'
    }
    if (hasUnsavedChanges) {
      return 'Save or discard unsaved edits before preview. Preview uses the last persisted route configuration only.'
    }
    return null
  }, [backendDestinationId, backendRouteId, deliveryBaseline, hasUnsavedChanges, isCreateMode])
  const deliveryPreviewBusy = deliveryPreviewStatus === 'pending'
  // Reset on a different Route identity, not on delayed destination hydration.
  useEffect(() => {
    previewRequestToken.current += 1
    setSafeFormattedPreview(null)
    setDeliveryPreviewMessage(null)
    setDeliveryPreviewStatus('idle')
  }, [routeId])

  const applyDeliveryForm = useCallback((form: RouteDeliveryFormState) => {
    setRouteName(form.routeName)
    setDescription(form.description)
    setEnabled(form.enabled)
    setBackendDestinationId(form.destinationId)
    setFailurePolicy(form.failurePolicy)
    setDeliveryMode(form.deliveryMode)
    setSyslogWireMode(form.syslogWireMode === 'rfc5425' ? 'rfc5425' : 'legacy')
    setRateLimitEnabled(form.rateLimitEnabled)
    setPerSecond(form.perSecond)
    setBurstSize(form.burstSize)
    setMaxRetry(form.maxRetry)
    setRetryBackoff(form.retryBackoff)
    setInitialBackoffSec(form.initialBackoffSec)
    setMaxBackoffSec(form.maxBackoffSec)
    setMaxDeliveryTimeSec(form.maxDeliveryTimeSec)
    setBatchSize(form.batchSize)
  }, [])

  const navigateAfterConfirmedAction = useCallback((path: string, operationNotice?: string) => {
    // The explicit save/discard must navigate despite the still-dirty render snapshot.
    allowedNextPathRef.current = path
    navigate(path, operationNotice ? { state: { operationNotice } } : undefined)
    // Do not retain an exemption if the destination navigation was cancelled.
    window.setTimeout(() => {
      if (allowedNextPathRef.current === path) allowedNextPathRef.current = null
    }, 0)
  }, [navigate])

  const leaveWithoutSaving = useCallback(() => {
    if (embedded) {
      onClose?.()
      return
    }
    if (backendStreamId != null) navigateAfterConfirmedAction(streamRuntimePath(String(backendStreamId)))
    else navigateAfterConfirmedAction(isCreateMode ? '/routes' : '/streams')
  }, [backendStreamId, embedded, isCreateMode, navigateAfterConfirmedAction, onClose])

  const cancelPendingNavigation = useCallback(() => {
    const pending = pendingNavigationRef.current
    pendingNavigationRef.current = null
    pending?.reset()
  }, [])

  const handleBlockedNavigation = useCallback((pending: WizardBlockedNavigation) => {
    if (isSaving) {
      pending.reset()
      setExitSaveBusyNotice(true)
      return
    }
    pendingNavigationRef.current = pending
    setExitSaveBusyNotice(false)
    setDiscardOpen(true)
  }, [isSaving])

  const requestLeave = useCallback(() => {
    if (isSaving) {
      setExitSaveBusyNotice(true)
      return
    }
    if (hasUnsavedChanges) {
      setDiscardOpen(true)
      return
    }
    leaveWithoutSaving()
  }, [hasUnsavedChanges, isSaving, leaveWithoutSaving])

  useEffect(() => {
    if (!canMutateWorkspace || (!hasUnsavedChanges && !isSaving)) return
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => window.removeEventListener('beforeunload', onBeforeUnload)
  }, [canMutateWorkspace, hasUnsavedChanges, isSaving])

  const processingStatusGenRef = useRef(0)
  const refreshProcessingStatus = useCallback(async (routeId: number) => {
    const gen = ++processingStatusGenRef.current
    const [transformEffective, protectionEffective, classificationEffective, policyEffective] = await Promise.all([
      fetchRouteTransformEffective(routeId),
      fetchRouteProtectionEffective(routeId),
      fetchRouteClassificationEffective(routeId),
      fetchRoutePolicyEffective(routeId),
    ])
    if (gen !== processingStatusGenRef.current) return
    setTransformEffective(transformEffective)
    setProtectionEffective(protectionEffective)
    setClassificationEffective(classificationEffective)
    setPolicyEffective(policyEffective)
  }, [])

  const applyServerRoute = useCallback(
    (found: {
      name?: string | null
      description?: string | null
      enabled?: boolean | null
      destination_id?: number | null
      stream_id?: number | null
      failure_policy?: string | null
      formatter_config_json?: Record<string, unknown> | null
      rate_limit_json?: Record<string, unknown> | null
      updated_at?: string | null
      disable_reason?: string | null
    }) => {
      const delivery = applyRouteDeliveryFields(found)
      const form: RouteDeliveryFormState = {
        // An unnamed Route must not be renamed to the create-form default by an unrelated save.
        routeName: found.name?.trim() || (backendRouteId != null ? `Route #${backendRouteId}` : d.routeName),
        description: typeof found.description === 'string' ? found.description : '',
        enabled: typeof found.enabled === 'boolean' ? found.enabled : d.status === 'ENABLED',
        destinationId: typeof found.destination_id === 'number' ? found.destination_id : null,
        deliveryMode: delivery.deliveryMode,
        syslogWireMode: delivery.syslogWireMode,
        failurePolicy: delivery.failurePolicy,
        maxRetry: delivery.maxRetry,
        retryBackoff: delivery.retryBackoff,
        initialBackoffSec: delivery.initialBackoffSec,
        maxBackoffSec: delivery.maxBackoffSec,
        maxDeliveryTimeSec: delivery.maxDeliveryTimeSec,
        batchSize: delivery.batchSize,
        rateLimitEnabled: delivery.rateLimitEnabled,
        perSecond: delivery.perSecond,
        burstSize: delivery.burstSize,
      }
      if (typeof found.stream_id === 'number') setBackendStreamId(found.stream_id)
      setSavedFormatterConfig({ ...(found.formatter_config_json ?? {}) })
      applyDeliveryForm(form)
      setDeliveryBaseline(form)
      setRouteUpdatedAt(typeof found.updated_at === 'string' ? found.updated_at : null)
      setDisableReason(found.enabled === false ? found.disable_reason?.trim() || null : null)
      setTransformDirty(false)
      setStaleConflict(false)
      setSaveError(null)
      setSaveSuccess(null)
    },
    [applyDeliveryForm, backendRouteId, d.routeName, d.status],
  )

  const reloadLatestFromServer = useCallback(async () => {
    if (backendRouteId == null) return
    const found = await fetchRouteByIdFresh(backendRouteId)
    if (!found) {
      setSaveError('Could not refresh the latest route from the server.')
      return
    }
    applyServerRoute(found)
    void refreshProcessingStatus(backendRouteId)
  }, [applyServerRoute, backendRouteId, refreshProcessingStatus])

  const requestRefreshLatest = useCallback(() => {
    if (hasUnsavedChanges) {
      setRefreshConfirmOpen(true)
      return
    }
    void reloadLatestFromServer()
  }, [hasUnsavedChanges, reloadLatestFromServer])

  useEffect(() => {
    let cancelled = false
    if (backendRouteId == null) {
      setTransformEffective(null)
      setProtectionEffective(null)
      setClassificationEffective(null)
      setPolicyEffective(null)
      setDeliveryBaseline(defaultsRouteDeliveryFormState())
      setSavedFormatterConfig({})
      setRouteUpdatedAt(null)
      setTransformDirty(false)
      setStaleConflict(false)
      return
    }
    const routeId = backendRouteId
    setTransformEffective(null)
    setProtectionEffective(null)
    setClassificationEffective(null)
    setPolicyEffective(null)
    setDeliveryBaseline(null)
    setRouteUpdatedAt(null)
    setTransformDirty(false)
    setStaleConflict(false)
    ;(async () => {
      const found = await fetchRouteById(routeId)
      if (!found || cancelled) return
      // Dirty-safety: never clobber local edits if the operator already changed the form
      // before this in-flight load resolves (e.g. remount race / delayed response).
      applyServerRoute(found)
      void refreshProcessingStatus(routeId)
    })()
    return () => {
      cancelled = true
      processingStatusGenRef.current += 1
    }
  }, [applyServerRoute, backendRouteId, refreshProcessingStatus])

  useEffect(() => {
    if (!isCreateMode) return
    let cancelled = false
    // A reused RouteEditPage must never POST a Stream selected for an older URL context.
    setBackendStreamId(null)
    setStreamCatalogEmpty(false)
    setStreamCatalogLoading(true)
    void (async () => {
      try {
        const result = await fetchStreamsListResult()
        if (cancelled) return
        if (result.ok === false) {
          setStreamOptions([])
          setStreamCatalogEmpty(false)
          setStreamCatalogError(`Unable to load Streams: ${result.message}. Retry after the connection is restored.`)
          return
        }
        const options = result.data
          .filter((stream) => Number.isSafeInteger(stream.id) && stream.id > 0)
          .map((stream) => ({ id: stream.id, label: stream.name?.trim() || `Stream #${stream.id}` }))
        setStreamOptions(options)
        setStreamCatalogEmpty(options.length === 0)
        if (options.length === 0) {
          setStreamCatalogError('No Streams are available. Create a Stream before adding a Route.')
        } else if (requestedStreamId != null) {
          if (options.some((option) => option.id === requestedStreamId)) {
            setBackendStreamId(requestedStreamId)
            setStreamCatalogError(null)
          } else {
            setStreamCatalogError(`Stream #${requestedStreamId} is not available. Choose an existing Stream.`)
          }
        } else {
          setStreamCatalogError(null)
        }
      } catch {
        if (!cancelled) {
          setStreamOptions([])
          setStreamCatalogEmpty(false)
          setStreamCatalogError('Unable to load Streams. Check the connection and reopen Create Route.')
        }
      } finally {
        if (!cancelled) setStreamCatalogLoading(false)
      }
    })()
    return () => { cancelled = true }
  }, [isCreateMode, requestedStreamId])

  useEffect(() => {
    let cancelled = false
    if (backendStreamId == null) {
      setStreamLabel('—')
      setConnectorLabel('—')
      setStreamLastStartedAt(null)
      return
    }
    ;(async () => {
      const [stream, audit] = await Promise.all([
        fetchStreamById(backendStreamId),
        listAuditLogs({ action: 'STREAM_STARTED', entity_type: 'STREAM', limit: 100 }).catch(() => null),
      ])
      if (cancelled || !stream) return
      setStreamLabel(stream.name?.trim() || `Stream #${stream.id}`)
      const latestStart = audit?.items.find((item) => item.entity_id === backendStreamId) ?? null
      setStreamLastStartedAt(latestStart?.created_at ?? null)
      const cid = typeof stream.connector_id === 'number' ? stream.connector_id : null
      if (cid == null) {
        setConnectorLabel('—')
        return
      }
      const connector = await fetchConnectorById(cid)
      if (!cancelled) setConnectorLabel(connector?.name?.trim() || `Connector #${cid}`)
    })()
    return () => {
      cancelled = true
    }
  }, [backendStreamId])

  useEffect(() => {
    let cancelled = false
    ;(async () => {
      const rows = await fetchDestinationsList().catch(() => null)
      if (cancelled) return
      if (rows === null) {
        // An unavailable catalog is not evidence that no Destinations exist.
        setDestinationSource('unavailable')
        return
      }
      if (rows.length) {
        const next = rows.map((row) => ({ id: row.id, label: (row.name ?? '').trim() || `Destination #${row.id}` , destinationType: row.destination_type }))
        setDestinationOptions(next)
        setDestinationSource('api')
        setBackendDestinationId((prev) => {
          if (prev != null) return prev
          const id = next[0]?.id ?? null
          if (id != null && isCreateMode) {
            setDeliveryBaseline((base) => (base ? { ...base, destinationId: base.destinationId ?? id } : base))
          }
          return id
        })
        return
      }
      setDestinationOptions([])
      setDestinationSource('empty')
    })()
    return () => {
      cancelled = true
    }
  }, [isCreateMode])

  async function handlePreviewDelivery() {
    if (deliveryPreviewBusy) return
    if (deliveryPreviewBlockedReason) {
      setDeliveryPreviewStatus('failure')
      setDeliveryPreviewMessage(deliveryPreviewBlockedReason)
      return
    }
    if (backendRouteId == null) return
    const requestToken = ++previewRequestToken.current
    setSafeFormattedPreview(null)
    setDeliveryPreviewStatus('pending')
    setDeliveryPreviewMessage('Running delivery preview (no send)…')
    try {
      const result = await runRouteDeliveryPreview({
        route_id: backendRouteId,
        events: [ROUTE_DELIVERY_PREVIEW_SAMPLE_EVENT],
      })
      if (requestToken !== previewRequestToken.current) return
      if (result.route_id !== backendRouteId || result.destination_id !== backendDestinationId) {
        throw new Error('Preview result did not match the saved Route and Destination.')
      }
      const returned = Array.isArray(result.preview_messages) ? result.preview_messages : []
      setSafeFormattedPreview({
        routeId: backendRouteId,
        destinationId: result.destination_id,
        messageCount: returned.length,
        messageKinds: returned.slice(0, MAX_FORMATTED_PREVIEW_ROWS).map(previewBodyKind),
      })
      setDeliveryPreviewStatus('success')
      setDeliveryPreviewMessage(
        `Delivery preview ready — no events were sent. Formatted ${result.message_count} message(s) for ${result.destination_type} (destination #${result.destination_id}).`,
      )
    } catch (err) {
      if (requestToken !== previewRequestToken.current) return
      setSafeFormattedPreview(null)
      const message = formatApiErrorMessage(err, 'Delivery preview failed.')
      setDeliveryPreviewStatus('failure')
      setDeliveryPreviewMessage(`Delivery preview failed: ${message}`)
    }
  }

  async function handleSaveRoute() {
    if (!canMutateWorkspace || isSaving || (!isCreateMode && !deliveryDirty)) return
    // E-058: Delivery save navigates away on success. Never abandon a separate
    // unsaved Transform draft without an explicit decision by the operator.
    if (transformDirty) {
      setSaveError('Transform has unsaved changes. Save Transform on the Transform tab before saving Route. Nothing was saved.')
      setSaveSuccess(null)
      setActiveTab('transform')
      return
    }
    if (isCreateMode && (backendStreamId == null || !streamOptions.some((option) => option.id === backendStreamId))) {
      setSaveError(streamCatalogError ?? 'Select an existing Stream before creating this Route.')
      setSaveSuccess(null)
      return
    }
    if (isCreateMode && (backendDestinationId == null || !destinationOptions.some((option) => option.id === backendDestinationId))) {
      setSaveError('Select an existing Destination before creating this Route.')
      setSaveSuccess(null)
      return
    }
    if (!routeName.trim()) {
      setSaveError('Route name is required.')
      setSaveSuccess(null)
      return
    }
    // Retry, backoff and batch settings apply whether or not the event rate is limited
    // (BFS F-1306); only the rate itself belongs to the Rate Limit switch.
    const rateLimitJson = {
      enabled: rateLimitEnabled,
      ...(rateLimitEnabled ? { per_second: perSecond, burst_size: burstSize } : {}),
      max_retry: maxRetry,
      retry_backoff: retryBackoff,
      initial_backoff_sec: initialBackoffSec,
      max_backoff_sec: maxBackoffSec,
      max_delivery_time_sec: maxDeliveryTimeSec,
      batch_size: batchSize,
    }
    const limitError = routeRateLimitError(rateLimitJson)
    if (limitError) {
      setSaveError(rateLimitEnabled ? limitError.replace('Leave it empty for no rate limit.', 'Switch Rate Limit off for no limit.') : limitError)
      setSaveSuccess(null)
      return
    }
    if (syslogWireMode === 'rfc5425' && selectedDestinationType !== 'SYSLOG_TLS') {
      setSaveError('RFC 5425 octet-counting is supported only for a Syslog TLS Destination.')
      setSaveSuccess(null)
      return
    }
    if (syslogWireMode === 'rfc5425' &&
      (savedFormatterConfig.message_prefix_enabled === true ||
       (savedFormatterConfig.message_prefix_enabled === undefined &&
        typeof savedFormatterConfig.message_prefix_template === 'string'))) {
      setSaveError(
        'RFC 5425 messages have their own header and cannot carry a Message Prefix. Switch off the Message Prefix of this Route in Edit Stream > Destinations, then change the wire format.',
      )
      setSaveSuccess(null)
      return
    }
    setIsSaving(true)
    setSaveError(null)
    setSaveSuccess(null)
    setStaleConflict(false)
    try {
      const policy = routeFailurePolicyToApi(failurePolicy)
      const routePayload = {
        // The editor shows "Route #6" for a Route without a name; that label is not a name.
        name: !isCreateMode && routeName.trim() === `Route #${backendRouteId}` ? null : routeName,
        description,
        enabled,
        stream_id: backendStreamId,
        destination_id: backendDestinationId,
        failure_policy: policy,
        status: enabled ? 'ENABLED' : 'DISABLED',
        formatter_config_json: {
          ...savedFormatterConfig,
          delivery_mode: deliveryMode,
          syslog_wire_mode: selectedDestinationType === 'SYSLOG_TLS' ? syslogWireMode : 'legacy',
        },
        rate_limit_json: rateLimitJson,
      }
      if (!isCreateMode) {
        if (!routeUpdatedAt) {
          setSaveError('Route concurrency token missing. Refresh the latest route before saving.')
          setStaleConflict(true)
          return
        }
      }
      const saved = isCreateMode
        ? await createRoute(routePayload)
        : await updateRoute(backendRouteId, {
            ...routePayload,
            expected_updated_at: routeUpdatedAt as string,
          })
      const delivery = applyRouteDeliveryFields(saved)
      const nextBaseline: RouteDeliveryFormState = {
        routeName: saved.name?.trim() || routeName,
        description: typeof saved.description === 'string' ? saved.description : description,
        enabled: typeof saved.enabled === 'boolean' ? saved.enabled : enabled,
        destinationId: typeof saved.destination_id === 'number' ? saved.destination_id : backendDestinationId,
        deliveryMode: delivery.deliveryMode,
        syslogWireMode: delivery.syslogWireMode,
        failurePolicy: delivery.failurePolicy,
        maxRetry: delivery.maxRetry,
        retryBackoff: delivery.retryBackoff,
        initialBackoffSec: delivery.initialBackoffSec,
        maxBackoffSec: delivery.maxBackoffSec,
        maxDeliveryTimeSec: delivery.maxDeliveryTimeSec,
        batchSize: delivery.batchSize,
        rateLimitEnabled: delivery.rateLimitEnabled,
        perSecond: delivery.perSecond,
        burstSize: delivery.burstSize,
      }
      setSavedFormatterConfig({ ...(saved.formatter_config_json ?? routePayload.formatter_config_json) })
      applyDeliveryForm(nextBaseline)
      setDeliveryBaseline(nextBaseline)
      setRouteUpdatedAt(typeof saved.updated_at === 'string' ? saved.updated_at : null)
      setStaleConflict(false)
      setSaveSuccess(
        isCreateMode
          ? 'Route created. Moving to stream runtime…'
          : embedded
            ? 'Route saved in this Data Flow.'
            : 'Route saved. Moving to stream runtime…',
      )
      if (embedded) {
        onSaved?.()
        return
      }
      const runtimeStreamId = typeof saved.stream_id === 'number' ? saved.stream_id : backendStreamId
      if (typeof runtimeStreamId === 'number') {
        navigateAfterConfirmedAction(
          streamRuntimePath(String(runtimeStreamId)),
          `Route "${nextBaseline.routeName.trim() || `#${saved.id}`}" ${isCreateMode ? 'created' : 'saved'}.`,
        )
      } else navigateAfterConfirmedAction('/routes')
    } catch (err) {
      if (isRouteStaleWriteError(err)) {
        setStaleConflict(true)
        setSaveError(
          'This route changed since you started editing. Your unsaved changes are still preserved. Refresh/review the latest route before saving again.',
        )
        setSaveSuccess(null)
        return
      }
      const message = formatApiErrorMessage(err, 'Route save failed.')
      setSaveError(`API save failed: ${message}`)
      setSaveSuccess(null)
    } finally {
      setIsSaving(false)
    }
  }

  // Confirmation identifies the persisted Route, not a draft name or the create-form placeholder.
  const persistedRouteLabel = deliveryBaseline?.routeName?.trim() ?? ''
  const confirmationTargetName = isCreateMode
    ? routeName.trim() || 'New Route'
    : `Route #${backendRouteId}${persistedRouteLabel && persistedRouteLabel !== `Route #${backendRouteId}` ? ` — ${persistedRouteLabel}` : ''}`

  const saveStatusLabel = !canMutateWorkspace
    ? 'Read-only'
    : isSaving
    ? 'Saving…'
    : staleConflict
      ? 'Conflict'
      : saveError
        ? 'Save failed'
        : saveSuccess
          ? 'Saved'
          : hasUnsavedChanges
            ? 'Unsaved changes'
            : 'Saved'
  return (
    <div className="w-full min-w-0 space-y-3" data-testid="route-edit-page">
      <WizardRouteLeaveGuard
        active={canMutateWorkspace && (hasUnsavedChanges || isSaving)}
        allowedNextPathRef={allowedNextPathRef}
        onBlocked={handleBlockedNavigation}
      />
      {!canMutateWorkspace ? (
        <p
          role="status"
          data-testid="route-edit-readonly-banner"
          className="rounded-lg border border-amber-200/80 bg-amber-500/[0.06] px-3 py-2 text-sm text-amber-950 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-100/95"
        >
          Read-only session: delivery and transform changes, save, and protection, classification, and policy mutations
          are unavailable. Preview and inspection remain available.
        </p>
      ) : null}
      {!isCreateMode && !enabled && disableReason ? (
        <p
          role="status"
          data-testid="route-disable-reason"
          className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-950 dark:border-amber-900/40 dark:bg-amber-950/30 dark:text-amber-100"
        >
          <span className="font-semibold">This Route is off.</span> {disableReason.replace(/\.$/, '')}. To deliver new
          events again, fix the cause, set Status to Enabled and save.
        </p>
      ) : null}
      <header className="flex flex-wrap items-start justify-between gap-2 rounded-lg border border-slate-200/70 bg-white/80 p-3 dark:border-gdc-border dark:bg-gdc-card">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-xl font-semibold tracking-tight text-slate-900 dark:text-slate-50">{isCreateMode ? 'New Route' : 'Edit Route'}</h2>
            <StatusBadge tone={enabled ? 'success' : 'neutral'}>{enabled ? 'ENABLED' : 'DISABLED'}</StatusBadge>
            {!isCreateMode && (transformStatus || protectionStatus || classificationStatus || policyStatus) ? (
              <span className="flex flex-wrap items-center gap-1.5" data-testid="route-processing-status">
                {transformStatus ? (
                  <StatusBadge
                    tone={transformStatus === 'Overridden' ? 'warning' : transformStatus === 'Mixed' ? 'warning' : 'neutral'}
                    data-testid="route-transform-processing-status"
                  >
                    Transform: {transformStatus}
                  </StatusBadge>
                ) : null}
                {protectionStatus ? (
                  <StatusBadge
                    tone={protectionStatus === 'Overridden' ? 'warning' : protectionStatus === 'Mixed' ? 'warning' : 'neutral'}
                    data-testid="route-protection-processing-status"
                  >
                    Protection: {protectionStatus}
                  </StatusBadge>
                ) : null}
                {classificationStatus ? (
                  <StatusBadge
                    tone={classificationStatus === 'Overridden' ? 'warning' : classificationStatus === 'Mixed' ? 'warning' : 'neutral'}
                    data-testid="route-classification-processing-status"
                  >
                    Classification: {classificationStatus}
                  </StatusBadge>
                ) : null}
                {policyStatus ? (
                  <StatusBadge
                    tone={policyStatus === 'Overridden' ? 'warning' : policyStatus === 'Mixed' ? 'warning' : 'neutral'}
                    data-testid="route-policy-processing-status"
                  >
                    Policy: {policyStatus}
                  </StatusBadge>
                ) : null}
              </span>
            ) : null}
          </div>
          <p className="text-[13px] text-slate-600 dark:text-gdc-muted">
            Configure how data is delivered from the stream to the destination.
          </p>
          {!isCreateMode && backendRouteId != null && canOpenGovernanceWorkspace ? (
            <Link
              to={governanceWorkspacePath({
                route_id: backendRouteId,
                stream_id: backendStreamId,
              })}
              data-testid="route-edit-governance-workspace-link"
              className="inline-flex text-[12px] font-semibold text-violet-700 hover:underline dark:text-violet-300"
            >
              Governance Workspace
            </Link>
          ) : null}
        </div>
        <div
          className="inline-flex h-7 items-center rounded-full border border-slate-200/90 bg-slate-50 px-2.5 text-[11px] font-semibold text-slate-700 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-200"
          aria-live="polite"
          data-testid="route-edit-save-status"
        >
          {saveStatusLabel}
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void handlePreviewDelivery()}
            disabled={deliveryPreviewBusy || deliveryPreviewBlockedReason != null}
            title={
              deliveryPreviewBlockedReason ??
              'Preview sender-ready payloads from the last saved route. Does not send to the destination.'
            }
            data-testid="route-edit-preview-delivery"
            aria-busy={deliveryPreviewBusy}
            className="inline-flex h-8 items-center gap-1 rounded-md border border-slate-200 bg-white px-3 text-[12px] font-medium hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50 dark:border-gdc-border dark:bg-gdc-card"
          >
            {deliveryPreviewBusy ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />
            ) : (
              <Play className="h-3.5 w-3.5" aria-hidden />
            )}
            {deliveryPreviewBusy ? 'Previewing…' : 'Preview Delivery'}
          </button>
          <button
            type="button"
            onClick={requestLeave}
            data-testid="route-edit-cancel"
            className="inline-flex h-8 items-center rounded-md border border-slate-200 bg-white px-3 text-[12px] font-medium hover:bg-slate-50 dark:border-gdc-border dark:bg-gdc-card"
          >
            Cancel
          </button>
          {canMutateWorkspace ? (
            <button
              type="button"
              disabled={isSaving || (!isCreateMode && !deliveryDirty) || (isCreateMode && streamCatalogLoading)}
              onClick={() => void handleSaveRoute()}
              data-testid="route-edit-save"
              className="inline-flex h-8 items-center gap-1 rounded-md bg-violet-600 px-3 text-[12px] font-semibold text-white hover:bg-violet-700 disabled:opacity-50"
            >
              <Save className="h-3.5 w-3.5" />
              {isSaving ? 'Saving…' : isCreateMode ? 'Create Route' : 'Save Route'}
            </button>
          ) : null}
        </div>
      </header>
      {exitSaveBusyNotice && isSaving ? (
        <p role="status" className="text-[11px] text-amber-800 dark:text-amber-200" data-testid="route-edit-navigation-saving-notice">
          Finish saving this Route before leaving the editor.
        </p>
      ) : null}
      {transformDirty && deliveryDirty ? (
        <p role="alert" className="text-[12px] font-medium text-amber-900 dark:text-amber-200" data-testid="route-edit-transform-save-blocked-hint">
          Save Transform before Save Route. Route delivery save cannot discard the unsaved Transform draft;
          this screen will remain open until the Transform is saved or discarded explicitly.
        </p>
      ) : null}
      {hasUnsavedChanges ? (
        <p className="text-[11px] text-amber-800 dark:text-amber-200" data-testid="route-edit-unsaved-hint">
          Unsaved edits are local only. Runtime continues using the last persisted route configuration until Save succeeds.
          Delivery preview is blocked until you save or discard these edits.
        </p>
      ) : null}
      {deliveryPreviewMessage ? (
        <p
          className={cn(
            'text-[12px] font-medium',
            deliveryPreviewStatus === 'failure'
              ? 'text-red-700 dark:text-red-300'
              : deliveryPreviewStatus === 'success'
                ? 'text-emerald-700 dark:text-emerald-300'
                : 'text-slate-700 dark:text-slate-200',
          )}
          data-testid="route-edit-delivery-preview-status"
          role={deliveryPreviewStatus === 'failure' ? 'alert' : 'status'}
          aria-live="polite"
        >
          {deliveryPreviewMessage}
        </p>
      ) : null}
      {deliveryPreviewStatus === 'success' && !hasUnsavedChanges && safeFormattedPreview &&
      safeFormattedPreview.routeId === backendRouteId && safeFormattedPreview.destinationId === backendDestinationId ? (
        <section
          data-testid="route-edit-delivery-preview-output"
          aria-label="Formatted delivery preview metadata"
          className="min-w-0 rounded-lg border border-violet-200 bg-violet-50/40 p-3 dark:border-violet-500/30 dark:bg-violet-500/5"
        >
          <h3 className="text-xs font-semibold text-slate-900 dark:text-slate-100">
            Formatted output metadata — no send
          </h3>
          <p className="mt-1 text-xs text-slate-600 dark:text-gdc-mutedStrong">
            Sample formatting only; not receiver-confirmed. Body values, headers and credentials are intentionally hidden.
          </p>
          {safeFormattedPreview.messageCount > MAX_FORMATTED_PREVIEW_ROWS ? (
            <p className="mt-1 text-xs text-slate-600 dark:text-gdc-mutedStrong">
              Showing {MAX_FORMATTED_PREVIEW_ROWS} of {safeFormattedPreview.messageCount} formatted messages.
            </p>
          ) : null}
          {safeFormattedPreview.messageKinds.length ? (
            <ol className="mt-2 grid gap-1 sm:grid-cols-2">
              {safeFormattedPreview.messageKinds.map((kind, i) => (
                <li key={i} className="min-w-0 rounded-md border border-slate-200 bg-white p-2 text-xs dark:border-gdc-border dark:bg-gdc-card">
                  <span className="font-semibold">Message {i + 1}</span> · {kind}
                </li>
              ))}
            </ol>
          ) : (
            <p className="mt-2 text-xs text-slate-600 dark:text-gdc-mutedStrong">
              No formatted messages returned by the no-send preview.
            </p>
          )}
        </section>
      ) : null}
      {staleConflict ? (
        <div
          className="space-y-2 rounded-md border border-amber-300/80 bg-amber-50/90 p-3 dark:border-amber-700/60 dark:bg-amber-950/40"
          data-testid="route-edit-stale-conflict"
          role="alert"
        >
          <p className="text-[12px] font-medium text-amber-950 dark:text-amber-100">
            This route changed since you started editing. Your unsaved changes are still preserved. Refresh/review the
            latest route before saving again.
          </p>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              className="inline-flex h-8 items-center rounded-md border border-slate-200 bg-white px-3 text-[12px] font-medium hover:bg-slate-50 dark:border-gdc-border dark:bg-gdc-card"
              data-testid="route-edit-stale-keep-editing"
              onClick={() => setStaleConflict(false)}
            >
              Keep editing
            </button>
            <button
              type="button"
              className="inline-flex h-8 items-center rounded-md border border-amber-400 bg-amber-100 px-3 text-[12px] font-semibold text-amber-950 hover:bg-amber-200 dark:border-amber-600 dark:bg-amber-900/50 dark:text-amber-50"
              data-testid="route-edit-stale-refresh"
              onClick={requestRefreshLatest}
            >
              Refresh latest
            </button>
          </div>
        </div>
      ) : null}
      {saveError && !staleConflict ? (
        <p className="text-[12px] font-medium text-red-700 dark:text-red-300" data-testid="route-edit-save-error" role="alert">
          {saveError}
        </p>
      ) : null}
      {saveSuccess ? <p className="text-[12px] font-medium text-emerald-700 dark:text-emerald-300">{saveSuccess}</p> : null}
      {!isCreateMode && backendRouteId != null ? (
        <RouteDetailHealthPanel routeId={backendRouteId} streamId={backendStreamId} />
      ) : null}

      <section className="grid grid-cols-2 gap-2 rounded-lg border border-slate-200/70 bg-white/80 p-3 text-[12px] dark:border-gdc-border dark:bg-gdc-card md:grid-cols-4 xl:grid-cols-8">
        {[
          ['Connector', connectorLabel],
          ['Stream', streamLabel],
          ['Destination', destinationLabel],
          ['Route Status', enabled ? 'Enabled' : 'Disabled'],
          ['Delivery Mode', deliveryMode],
          ['Processing', transformStatus || protectionStatus || classificationStatus || policyStatus ? `Transform: ${transformStatus ?? '—'} · Protection: ${protectionStatus ?? '—'} · Classification: ${classificationStatus ?? '—'} · Policy: ${policyStatus ?? '—'}` : '—'],
          ['Route Updated', routeUpdatedAt ? formatTimestampWithResolvedTimezone(routeUpdatedAt) : '—'],
          ['Last Started', streamLastStartedAt ? formatTimestampWithResolvedTimezone(streamLastStartedAt) : '—'],
        ].map(([label, value]) => (
          <div key={label} className="min-w-0">
            <p className="text-[10px] uppercase tracking-wide text-slate-500 dark:text-gdc-muted">{label}</p>
            <p className="truncate pt-0.5 font-medium text-slate-800 dark:text-slate-100">{value}</p>
          </div>
        ))}
      </section>

      <div className="flex flex-wrap gap-2 border-b border-slate-200/80 pb-2 dark:border-gdc-border">
        {(
          [
            ['delivery', 'Delivery'],
            ['transform', 'Transform'],
            ['protection', 'Protection'],
            ['classification', 'Classification'],
            ['policy', 'Policy'],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            type="button"
            onClick={() => {
              setActiveTab(key)
              setVisitedTabs((prev) => {
                if (prev.has(key)) return prev
                const next = new Set(prev)
                next.add(key)
                return next
              })
            }}
            data-testid={`route-edit-tab-${key}`}
            className={cn(
              'rounded-md px-3 py-1.5 text-[12px] font-semibold',
              activeTab === key
                ? 'bg-violet-600 text-white'
                : 'border border-slate-200/90 bg-white text-slate-700 hover:bg-slate-50 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-200',
            )}
          >
            {label}
          </button>
        ))}
      </div>

      <div className="grid grid-cols-12 gap-3">
        <div className="col-span-12 space-y-3 xl:col-span-9">
          {!isCreateMode && backendRouteId != null && visitedTabs.has('transform') ? (
            <div className={cn(activeTab !== 'transform' && 'hidden')} aria-hidden={activeTab !== 'transform'}>
              <RouteEditTransformPanel
                routeId={backendRouteId}
                streamId={backendStreamId}
                readOnly={!canMutateWorkspace}
                initialEffective={transformEffective}
                onEffectiveChange={setTransformEffective}
                onDirtyChange={setTransformDirty}
              />
            </div>
          ) : null}

          {!isCreateMode && backendRouteId != null && backendStreamId != null && visitedTabs.has('protection') ? (
            <div className={cn(activeTab !== 'protection' && 'hidden')} aria-hidden={activeTab !== 'protection'}>
              <ProtectionPanel
                streamId={backendStreamId}
                routeId={backendRouteId}
                canOperate={canMutateWorkspace}
                initialEffective={protectionEffective}
                onEffectiveChange={setProtectionEffective}
              />
            </div>
          ) : null}

          {!isCreateMode && backendRouteId != null && backendStreamId != null && visitedTabs.has('classification') ? (
            <div className={cn(activeTab !== 'classification' && 'hidden')} aria-hidden={activeTab !== 'classification'}>
              <ClassificationPanel
                streamId={backendStreamId}
                routeId={backendRouteId}
                canOperate={canMutateWorkspace}
                initialEffective={classificationEffective}
                onEffectiveChange={setClassificationEffective}
              />
            </div>
          ) : null}

          {!isCreateMode && backendRouteId != null && backendStreamId != null && visitedTabs.has('policy') ? (
            <div className={cn(activeTab !== 'policy' && 'hidden')} aria-hidden={activeTab !== 'policy'}>
              <PolicyPanel
                streamId={backendStreamId}
                routeId={backendRouteId}
                canOperate={canMutateWorkspace}
                initialEffective={policyEffective}
                onEffectiveChange={setPolicyEffective}
              />
            </div>
          ) : null}

          {activeTab === 'delivery' ? (
            <fieldset
              disabled={!canMutateWorkspace}
              className="m-0 min-w-0 space-y-3 border-0 p-0 disabled:opacity-100"
            >
          <PanelChrome title="Route Information">
            <div className="grid grid-cols-1 gap-3 p-3 md:grid-cols-3">
              <Field label="Route Name *">
                <input value={routeName} onChange={(e) => setRouteName(e.target.value)} className={inputCls} />
              </Field>
              <Field label="Description" >
                <input value={description} onChange={(e) => setDescription(e.target.value)} className={cn(inputCls, 'md:col-span-2')} />
              </Field>
              {isCreateMode ? (
                <div className="space-y-1">
                  <Field label="Stream *" hint="Select the existing Stream this Route delivers from.">
                    <select
                      aria-label="Stream"
                      data-testid="route-edit-stream-select"
                      value={backendStreamId ?? ''}
                      disabled={streamCatalogLoading || streamOptions.length === 0}
                      onChange={(e) => {
                        setBackendStreamId(e.target.value ? Number(e.target.value) : null)
                        setSaveError(null)
                        setStreamCatalogError(null)
                      }}
                      className={inputCls}
                    >
                      <option value="">Select a Stream</option>
                      {streamOptions.map((option) => (
                        <option key={option.id} value={option.id}>{option.label}</option>
                      ))}
                    </select>
                  </Field>
                  {streamCatalogLoading ? <p role="status" className="text-[11px] text-slate-500 dark:text-gdc-muted">Loading Streams…</p> : null}
                  {streamCatalogError ? <p role="alert" className="text-[11px] text-amber-700 dark:text-amber-300">{streamCatalogError}</p> : null}
                  {!streamCatalogLoading && streamCatalogEmpty ? (
                    <Link to="/streams/new" className="text-[11px] font-semibold text-violet-700 hover:underline dark:text-violet-300">
                      Create a Stream first
                    </Link>
                  ) : null}
                </div>
              ) : null}
              <Field label="Status" help={{ content: HELP_COPY.routeEnabled.content }}>
                <button
                  type="button"
                  onClick={() => setEnabled((v) => !v)}
                  className={cn(
                    'inline-flex h-8 w-fit items-center rounded-full px-3 text-[11px] font-semibold',
                    enabled ? 'bg-emerald-500/15 text-emerald-800 dark:text-emerald-300' : 'bg-slate-500/15 text-slate-700 dark:text-gdc-mutedStrong',
                  )}
                >
                  {enabled ? 'Enabled' : 'Disabled'}
                </button>
              </Field>
              <Field
                label="Destination *"
                help={{ content: HELP_COPY.routeVsDestination.content }}
              >
                <select
                  aria-label="Destination"
                  value={backendDestinationId ?? ''}
                  onChange={(e) => {
                    const chosen = Number(e.target.value)
                    setBackendDestinationId(chosen)
                    if (destinationOptions.find((item) => item.id === chosen)?.destinationType !== 'SYSLOG_TLS') {
                      setSyslogWireMode('legacy')
                    }
                  }}
                  className={inputCls}
                >
                  {destinationOptions.map((opt) => (
                    <option key={opt.id} value={opt.id}>
                      {opt.label}
                    </option>
                  ))}
                </select>
                {destinationSource === 'unavailable' ? (
                  <p role="alert" className="text-[11px] text-amber-700 dark:text-amber-300">
                    Destination catalog unavailable. Check API connectivity and reload before selecting a Destination.
                  </p>
                ) : null}
              </Field>
            </div>
          </PanelChrome>

          <PanelChrome title="Delivery Settings">
            <div className="grid grid-cols-1 gap-3 p-3 md:grid-cols-4">
              <Field label="Delivery Mode *" hint="Guarantee at-least-once delivery">
                <select aria-label="Delivery Mode" value={deliveryMode} onChange={(e) => setDeliveryMode(e.target.value as 'Reliable' | 'Best Effort')} className={inputCls}>
                  <option value="Reliable">Reliable</option>
                  <option value="Best Effort">Best Effort</option>
                </select>
              </Field>
              {selectedDestinationType === 'SYSLOG_TLS' ? (
                <Field label="Syslog wire format" hint="Must match the receiver's supported framing">
                  <select
                    aria-label="Syslog wire format"
                    value={syslogWireMode}
                    onChange={(e) => setSyslogWireMode(e.target.value as 'legacy' | 'rfc5425')}
                    className={inputCls}
                  >
                    <option value="legacy">Legacy — newline-delimited JSON</option>
                    <option value="rfc5425">RFC 5424/5425 — TLS octet-counted</option>
                  </select>
                </Field>
              ) : null}
              <Field
                label="Failure Policy *"
                hint="Retry on failure with backoff"
                help={{
                  content: HELP_COPY.routeFailurePolicy.content,
                  example: HELP_COPY.routeFailurePolicy.example,
                }}
              >
                <select aria-label="Failure Policy" value={failurePolicy} onChange={(e) => setFailurePolicy(e.target.value as typeof failurePolicy)} className={inputCls}>
                  <option>Retry</option>
                  <option>Log and Continue</option>
                  <option>Pause Stream</option>
                  <option>Disable Route</option>
                </select>
              </Field>
              {failurePolicy === 'Retry' ? (
                <p className="text-[11px] text-slate-600 dark:text-gdc-muted sm:col-span-full" data-testid="route-retry-order-note">
                  Routes of a Stream deliver one after another. While this Route retries, the Routes behind it wait; Max Delivery
                  Time limits that wait. If the retries fail, the events are kept in Replay, and a Stream that polls its source reads
                  the same events again until this Route delivers. Use Log and Continue when a failing Destination must not hold back
                  the others.
                </p>
              ) : null}
              <Field label="Max Retry" hint="Retries after the first attempt (0 = no retry, maximum 100)">
                <input type="number" value={maxRetry} onChange={(e) => setMaxRetry(Number(e.target.value))} className={inputCls} />
              </Field>
              <Field label="Retry Backoff *" hint="Backoff strategy for retries">
                <select value={retryBackoff} onChange={(e) => setRetryBackoff(e.target.value as 'Exponential' | 'Linear')} className={inputCls}>
                  <option value="Exponential">Exponential</option>
                  <option value="Linear">Linear</option>
                </select>
              </Field>
              <Field label="Initial Backoff" hint="seconds">
                <input type="number" value={initialBackoffSec} onChange={(e) => setInitialBackoffSec(Number(e.target.value))} className={inputCls} />
              </Field>
              <Field label="Max Backoff *" hint="seconds">
                <input type="number" value={maxBackoffSec} onChange={(e) => setMaxBackoffSec(Number(e.target.value))} className={inputCls} />
              </Field>
              <Field label="Max Delivery Time" hint="0 = no limit (seconds)">
                <input type="number" value={maxDeliveryTimeSec} onChange={(e) => setMaxDeliveryTimeSec(Number(e.target.value))} className={inputCls} />
              </Field>
              <Field label="Batch Size" hint="Events per delivery batch">
                <input type="number" value={batchSize} onChange={(e) => setBatchSize(Number(e.target.value))} className={inputCls} />
              </Field>
            </div>
          </PanelChrome>

          <PanelChrome title="Rate Limiting">
            <div className="grid grid-cols-1 gap-3 p-3 md:grid-cols-3">
              <Field label="Rate Limit" help={{ content: HELP_COPY.destinationRateLimit.content }}>
                <button
                  type="button"
                  onClick={() => setRateLimitEnabled((v) => !v)}
                  className={cn(
                    'inline-flex h-8 w-fit items-center rounded-full px-3 text-[11px] font-semibold',
                    rateLimitEnabled ? 'bg-emerald-500/15 text-emerald-800 dark:text-emerald-300' : 'bg-slate-500/15 text-slate-700 dark:text-gdc-mutedStrong',
                  )}
                >
                  {rateLimitEnabled ? 'Enable rate limiting' : 'Disabled'}
                </button>
              </Field>
              <Field label="Per Second" hint="events / sec">
                <input type="number" value={perSecond} onChange={(e) => setPerSecond(Number(e.target.value))} className={inputCls} />
              </Field>
              <Field label="Burst Size" hint="Maximum events in short burst">
                <input type="number" value={burstSize} onChange={(e) => setBurstSize(Number(e.target.value))} className={inputCls} />
              </Field>
            </div>
          </PanelChrome>
            </fieldset>
          ) : null}

          {activeTab === 'transform' && isCreateMode ? (
            <PanelChrome title="Transform">
              <p className="p-3 text-[12px] text-slate-600 dark:text-gdc-muted">
                Create the route first, then configure per-route transform overrides.
              </p>
            </PanelChrome>
          ) : null}

          {activeTab === 'protection' && isCreateMode ? (
            <PanelChrome title="Protection">
              <p className="p-3 text-[12px] text-slate-600 dark:text-gdc-muted">
                Create the route first, then configure per-route protection overrides.
              </p>
            </PanelChrome>
          ) : null}

          {activeTab === 'classification' && isCreateMode ? (
            <PanelChrome title="Classification">
              <p className="p-3 text-[12px] text-slate-600 dark:text-gdc-muted">
                Create the route first, then configure per-route classification overrides.
              </p>
            </PanelChrome>
          ) : null}

          {activeTab === 'policy' && isCreateMode ? (
            <PanelChrome title="Policy">
              <p className="p-3 text-[12px] text-slate-600 dark:text-gdc-muted">
                Create the route first, then configure per-route policy overrides.
              </p>
            </PanelChrome>
          ) : null}
        </div>

        <div className="col-span-12 space-y-3 xl:col-span-3">
          <PanelChrome title="Route Summary">
            <ul className="space-y-1.5 p-2.5 text-[12px]">
              <li className="flex items-center justify-between"><span className="text-slate-500 dark:text-gdc-muted">Status</span><span className="font-semibold text-emerald-700 dark:text-emerald-400">{enabled ? 'Enabled' : 'Disabled'}</span></li>
              <li className="flex items-center justify-between"><span className="text-slate-500 dark:text-gdc-muted">Delivery Mode</span><span className="font-semibold">{deliveryMode}</span></li>
              <li className="flex items-center justify-between"><span className="text-slate-500 dark:text-gdc-muted">Failure Policy</span><span className="font-semibold">{failurePolicy}</span></li>
              <li className="flex items-center justify-between"><span className="text-slate-500 dark:text-gdc-muted">Retry Backoff</span><span className="font-semibold">{retryBackoff}</span></li>
              <li className="flex items-center justify-between"><span className="text-slate-500 dark:text-gdc-muted">Rate Limit</span><span className="font-semibold">{rateLimitEnabled ? `${perSecond} events/sec (Burst ${burstSize})` : 'Disabled'}</span></li>
              <li className="flex items-center justify-between"><span className="text-slate-500 dark:text-gdc-muted">Batch Size</span><span className="font-semibold">{batchSize} events</span></li>
              <li className="flex items-center justify-between"><span className="text-slate-500 dark:text-gdc-muted">Destination</span><span className="font-semibold">{destinationLabel}</span></li>
            </ul>
          </PanelChrome>

          <PanelChrome title="Route Flow">
            <div className="flex items-center justify-between gap-2 p-2.5">
              <div className="rounded-md border border-slate-200/80 bg-slate-50 px-2 py-1 text-[11px] font-medium dark:border-gdc-border dark:bg-gdc-card">
                {streamLabel}
              </div>
              <ArrowRight className="h-3.5 w-3.5 text-slate-400" />
              <div className="rounded-md border border-violet-200 bg-violet-500/[0.08] px-2 py-1 text-[11px] font-medium text-violet-800 dark:border-violet-500/40 dark:text-violet-300">
                {destinationLabel}
              </div>
            </div>
          </PanelChrome>

          <PanelChrome title="Next Steps">
            <ol className="space-y-1.5 p-2.5 text-[11px] text-slate-600 dark:text-gdc-muted">
              <li>1. Save Route (API-backed when available)</li>
              <li>2. Start Stream</li>
              <li>3. Open Runtime and verify delivery</li>
              <li>4. Monitor route failure/retry signals</li>
            </ol>
            <p className="px-2.5 pb-2 text-[10px] text-slate-500 dark:text-gdc-muted">
              Destination source: {destinationSource === 'api' ? 'API-backed list' : destinationSource === 'unavailable' ? 'Unavailable · retry' : 'No destinations loaded'}
            </p>
          </PanelChrome>

          <PanelChrome title="Need help?">
            <div className="space-y-2 p-2.5 text-[11px] text-slate-600 dark:text-gdc-muted" data-testid="route-contextual-help">
              <p>Jump to the part of this Route that answers the question you are working on.</p>
              <div className="grid gap-1.5">
                {([
                  ['delivery', 'Show me delivery', 'Destination, retry, rate limit and no-send preview'],
                  ['transform', 'Show me effective event', 'Inherited/overridden mapping, enrichment and Final Event'],
                  ['protection', 'Show me protection', 'Field protection effective for this Route'],
                  ['classification', 'Show me classification', 'Classification effective for this Route'],
                  ['policy', 'Show me policy', 'Policy effective for this Route'],
                ] as const).map(([tab, label, detail]) => (
                  <button
                    key={tab}
                    type="button"
                    className="rounded-md border border-slate-200 bg-white px-2 py-1.5 text-left hover:border-violet-300 hover:bg-violet-50/50 dark:border-gdc-border dark:bg-gdc-card dark:hover:border-violet-500/40"
                    onClick={() => {
                      setActiveTab(tab)
                      setVisitedTabs((prev) => new Set(prev).add(tab))
                    }}
                    data-testid={`route-help-${tab}`}
                  >
                    <span className="flex items-center gap-1 font-semibold text-violet-700 dark:text-violet-300"><HelpCircle className="h-3 w-3" />{label}</span>
                    <span className="mt-0.5 block text-[10px] text-slate-500 dark:text-gdc-muted">{detail}</span>
                  </button>
                ))}
              </div>
            </div>
          </PanelChrome>
        </div>
      </div>

      <p className="flex items-center gap-1 text-[10px] text-slate-500 dark:text-gdc-muted">
        <ShieldCheck className="h-3 w-3" />
        Delivery settings belong to this Route. Its own mapping and enrichment are used only when you turn them on.
      </p>

      {discardOpen ? (
        <DangerousActionDialog
          open
          onOpenChange={(open) => {
            if (!open) {
              cancelPendingNavigation()
              setDiscardOpen(false)
            }
          }}
          title="Discard unsaved route changes?"
          targetName={confirmationTargetName}
          risk="medium"
          impactBullets={[
            'Local delivery and transform edits that were not saved will be discarded.',
            'Runtime continues using the last successfully persisted route configuration.',
          ]}
          reversibility="Unsaved edits cannot be recovered after discard."
          primaryLabel="Discard changes"
          onConfirm={() => {
            const pending = pendingNavigationRef.current
            pendingNavigationRef.current = null
            setDiscardOpen(false)
            if (deliveryBaseline) applyDeliveryForm(deliveryBaseline)
            setTransformDirty(false)
            if (pending) pending.proceed()
            else leaveWithoutSaving()
          }}
          dataTestId="route-edit-discard-dialog"
        />
      ) : null}
      {refreshConfirmOpen ? (
        <DangerousActionDialog
          open
          onOpenChange={(open) => {
            if (!open) setRefreshConfirmOpen(false)
          }}
          title="Refresh and discard unsaved route changes?"
          targetName={confirmationTargetName}
          risk="medium"
          impactBullets={[
            'Your unsaved local edits will be discarded.',
            'The form will reload the latest server route configuration.',
            'Runtime continues using the last successfully persisted route configuration.',
          ]}
          reversibility="Unsaved edits cannot be recovered after refresh."
          primaryLabel="Refresh latest"
          onConfirm={() => {
            setRefreshConfirmOpen(false)
            void reloadLatestFromServer()
          }}
          dataTestId="route-edit-refresh-discard-dialog"
        />
      ) : null}
    </div>
  )
}
