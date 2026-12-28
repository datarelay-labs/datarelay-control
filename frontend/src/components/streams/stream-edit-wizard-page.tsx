import { ChevronLeft, ChevronRight, Loader2, Trash2 } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { cn } from '../../lib/utils'
import { NAV_PATH, streamRuntimePath, type StreamWizardStepKey } from '../../config/nav-paths'
import { deleteStream, fetchStreamById, fetchStreamByIdFresh, fetchStreamDeleteImpact } from '../../api/gdcStreams'
import {
  fetchStreamRuntimeStatsHealth,
  startRuntimeStream,
  stopRuntimeStream,
} from '../../api/gdcRuntime'
import { mapBackendStreamStatus } from '../../api/streamRows'
import type { StreamRuntimeStatus } from '../../api/streamRows'
import { StatusBadge } from '../shell/status-badge'
import { StreamOperationalBadges } from './stream-operational-badges'
import { isStreamSchedulerActive, StreamRunControlSwitch } from './stream-run-control-switch'
import {
  buildOperationalStreamBadges,
  operationalRunControlTooltipSupplement,
} from '../../utils/streamOperationalBadges'
import { formatRunOnceErrorLines } from '../../utils/formatRunOnceSummary'
import { resolveSourceTypePresentation, wizardStepsWithSourcePresentation } from '../../utils/sourceTypePresentation'
import { StepConnect } from './wizard/step-connect'
import { StepSample } from './wizard/step-sample'
import { StepDelivery } from './wizard/step-delivery'
import { StreamEditDeliveryPanel } from './stream-edit-delivery-panel'
import { StreamConfigurationRevisions } from './stream-configuration-revisions'
import { StepRouteProcessing } from './wizard/step-route-processing'
import { StepDeploy } from './wizard/step-deploy'
import { WizardStepper } from './wizard/wizard-stepper'
import { wizardStagePurpose } from './wizard/wizard-stage-guidance'
import { hydrateWizardStateFromStream, refreshWizardDestinationsFromStream } from './wizard/wizard-stream-hydrate'
import { reconcileWizardAfterPartialPersist } from './wizard/wizard-partial-save-reconcile'
import { proveStreamRunOnce } from './wizard/prove-stream-run-once'
import { deliveryProofLines, nextDeliveryProofPrior, type ExactRunDeliveryProof, type PriorDeliveryProof } from './wizard/deploy-delivery-proof'
import { StreamDeduplicationCard } from './stream-deduplication-card'
import { confirmDeliveryPanelServerFields, editRuntimeBlockReason, editRuntimeVerificationBlocked, mergeDeliveryPanelRouteDrafts, persistedWizardConfigSnapshot, replacePersistedConcernSnapshot, withoutRemovedRouteRows } from './wizard/wizard-edit-runtime-gate'
import { applyCreatedRouteIdentity, applyPersistedRevisions, persistWizardStreamEdits } from './wizard/wizard-stream-persist'
import {
  WIZARD_STEPS,
  computeStepCompletion,
  legacySubstepToWizardStep,
  type WizardLegacySubstepKey,
  type WizardConfigState,
  type WizardState,
  type WizardStepKey,
} from './wizard/wizard-state'
import {
  applySampleConfirmationToWizardState,
  mergeStreamSampleConfirmations,
  wizardRateLimitBlockReason,
} from './wizard/wizard-step-gates'
import { wizardExtractEvents } from './wizard/wizard-json-extract'
import { apiTestWithSavedRecordPath, buildApiTestExtractedEventsPatch, buildApiTestSuccessPatch } from '../../utils/wizardUnionSchema'
import {
  buildAnalysisForSample,
  getOperationalSample,
  type OperationalSampleId,
} from './wizard/wizard-operational-samples'
import {
  checkpointPathFromClick,
  eventRootPathFromClick,
  normalizeEventArrayPath,
  normalizeEventRootPath,
} from '../../utils/eventExtractionPaths'
import { normalizeCheckpointRelativePath } from '../../utils/recordSelectionPaths'
import { StreamDeleteConfirmDialog, type StreamDeleteImpactState } from './stream-delete-confirm-dialog'
import { WizardRouteLeaveGuard, type WizardBlockedNavigation } from './wizard/wizard-route-leave-guard'
import {
  clearStreamEditDraft,
  loadStreamEditDraft,
  restoreStreamEditDraft,
  saveStreamEditDraft,
} from './wizard/wizard-edit-draft'
import { useSessionCapabilities } from '../../lib/rbac'
import { formatApiErrorMessage } from '../../lib/api-error-message'
import { formatTimestampWithResolvedTimezone } from '../../lib/platform-timestamps'

const EDIT_NEXT_STEP_LABEL: Partial<Record<WizardStepKey, string>> = {
  connect: 'Sample & Record Selection',
  sample: 'Destinations',
  destinations: 'Route Processing',
  route_processing: 'Deploy',
}

function wizardStepIndexForKey(steps: ReadonlyArray<{ key: WizardStepKey }>, key: WizardStepKey): number {
  const idx = steps.findIndex((step) => step.key === key)
  return idx >= 0 ? idx : 0
}

const WIZARD_STEP_QUERY_KEYS = new Set<StreamWizardStepKey>([
  'connect',
  'sample',
  'destinations',
  'route_processing',
  'deploy',
])

function isReadonlyFormControl(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  return (
    target instanceof HTMLInputElement ||
    target instanceof HTMLTextAreaElement ||
    target instanceof HTMLSelectElement ||
    target.isContentEditable
  )
}

/** Block field edits without disabling buttons used for section navigation and preview. */
function blockReadonlyFormEdit(event: {
  target: EventTarget | null
  preventDefault: () => void
  stopPropagation: () => void
}) {
  if (!isReadonlyFormControl(event.target)) return
  event.preventDefault()
  event.stopPropagation()
}

const readonlyFieldClass =
  '[&_input]:pointer-events-none [&_select]:pointer-events-none [&_textarea]:pointer-events-none'

function ReadonlyInspectionFrame({
  readOnly,
  children,
}: {
  readOnly: boolean
  children: ReactNode
}) {
  if (!readOnly) return <>{children}</>
  return (
    <div
      className={readonlyFieldClass}
      onChangeCapture={blockReadonlyFormEdit}
      onInputCapture={blockReadonlyFormEdit}
      onBeforeInputCapture={blockReadonlyFormEdit}
    >
      {children}
    </div>
  )
}

function parseWizardStepQuery(raw: string | null): StreamWizardStepKey | null {
  if (!raw || !WIZARD_STEP_QUERY_KEYS.has(raw as StreamWizardStepKey)) return null
  return raw as StreamWizardStepKey
}

type StreamEditWizardPageProps = {
  streamIdOverride?: number | null
  embedded?: boolean
  onClose?: () => void
  onSaved?: () => void
}

export function StreamEditWizardPage({
  streamIdOverride = null,
  embedded = false,
  onClose,
  onSaved,
}: StreamEditWizardPageProps = {}) {
  const { streamId: streamIdParam = '' } = useParams<{ streamId: string }>()
  const streamId = streamIdOverride != null ? String(streamIdOverride) : streamIdParam
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const backendStreamId = /^\d+$/.test(streamId) ? Number(streamId) : null
  const caps = useSessionCapabilities()
  const canMutateWorkspace = caps.workspace_mutations === true
  const canRuntimeControl = caps.runtime_stream_control === true
  const canMutateWorkspaceRef = useRef(canMutateWorkspace)
  canMutateWorkspaceRef.current = canMutateWorkspace

  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [state, setState] = useState<WizardState | null>(null)
  const [stepIndex, setStepIndex] = useState(0)
  const [isSaving, setIsSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [saveSuccess, setSaveSuccess] = useState<string | null>(null)
  const [localDraftStatus, setLocalDraftStatus] = useState<'clean' | 'saving' | 'saved' | 'restored' | 'stale' | 'failed'>('clean')
  const [exitNavigationBlocked, setExitNavigationBlocked] = useState(false)
  const [discardAsked, setDiscardAsked] = useState(false)
  const [runtimeStatusRaw, setRuntimeStatusRaw] = useState<string>('UNKNOWN')
  const runtimeStatus: StreamRuntimeStatus = mapBackendStreamStatus(runtimeStatusRaw)
  const [controlBusy, setControlBusy] = useState(false)
  const [runOnceBusy, setRunOnceBusy] = useState(false)
  const [controlMessage, setControlMessage] = useState<string | null>(null)
  const [runOnceNotice, setRunOnceNotice] = useState<{ variant: 'success' | 'error'; lines: string[] } | null>(null)
  const [editDeliveryProof, setEditDeliveryProof] = useState<ExactRunDeliveryProof | null>(null)
  const [editRunOnceError, setEditRunOnceError] = useState<string | null>(null)
  const [isStarting, setIsStarting] = useState(false)
  const [operationalSampleId, setOperationalSampleId] = useState<OperationalSampleId | null>(null)
  const [dataProtectionDrawerOpen, setDataProtectionDrawerOpen] = useState(false)
  const [streamDeleteOpen, setStreamDeleteOpen] = useState(false)
  const [streamDeleteImpact, setStreamDeleteImpact] = useState<StreamDeleteImpactState>({ status: 'loading' })
  const [streamDeleteConfirm, setStreamDeleteConfirm] = useState('')
  const [streamDeleteBusy, setStreamDeleteBusy] = useState(false)
  const [streamDeleteError, setStreamDeleteError] = useState<string | null>(null)
  const [deliveryProjectionRevision, setDeliveryProjectionRevision] = useState(0)
  const confirmedSavedSnapshotRef = useRef<string>('')
  const confirmedStateRef = useRef<WizardState | null>(null)
  const failedAttemptSnapshotRef = useRef<string | null>(null)
  const saveTimerRef = useRef<number | null>(null)
  const latestStateRef = useRef<WizardState | null>(null)
  const isSavingRef = useRef(false)
  const saveErrorRef = useRef<string | null>(null)
  const priorDeliveryProofRef = useRef<PriorDeliveryProof | null>(null)
  const allowedNextPathRef = useRef<string | null>(null)
  saveErrorRef.current = saveError
  const appliedQueryStepRef = useRef<StreamWizardStepKey | null>(null)

  useEffect(() => {
    latestStateRef.current = state
  }, [state])

  useEffect(() => {
    if (backendStreamId == null) {
      setLoadError('A numeric stream id is required for API-backed editing.')
      setLoading(false)
      return
    }
    let cancelled = false
    priorDeliveryProofRef.current = null
    setEditDeliveryProof(null)
    setEditRunOnceError(null)
    setLoading(true)
    setLoadError(null)
    void (async () => {
      const hydrated = await hydrateWizardStateFromStream(backendStreamId).catch(() => null)
      if (cancelled) return
      if (!hydrated) {
        setLoadError('Could not load stream configuration.')
        setState(null)
        setLoading(false)
        return
      }
      const next = applySampleConfirmationToWizardState(hydrated)
      confirmedStateRef.current = next
      confirmedSavedSnapshotRef.current = persistedWizardConfigSnapshot(next)
      failedAttemptSnapshotRef.current = null
      priorDeliveryProofRef.current = null

      const localDraft = canMutateWorkspace ? loadStreamEditDraft(backendStreamId) : null
      const restoredDraft = localDraft ? restoreStreamEditDraft(next, localDraft) : null
      if (restoredDraft) {
        setState(restoredDraft)
        setStepIndex(wizardStepIndexForKey(WIZARD_STEPS, localDraft!.stepKey))
        setLocalDraftStatus(
          persistedWizardConfigSnapshot(restoredDraft) === confirmedSavedSnapshotRef.current ? 'clean' : 'restored',
        )
        if (persistedWizardConfigSnapshot(restoredDraft) === confirmedSavedSnapshotRef.current) {
          clearStreamEditDraft(backendStreamId)
        }
      } else {
        setState(next)
        setLocalDraftStatus(localDraft ? 'stale' : 'clean')
      }

      setLoading(false)
      const found = await fetchStreamById(backendStreamId)
      if (!cancelled && found?.status) {
        setRuntimeStatusRaw(found.status)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [backendStreamId, canMutateWorkspace])

  const wizardSteps = useMemo(() => {
    if (!state) return WIZARD_STEPS
    const steps = wizardStepsWithSourcePresentation(WIZARD_STEPS, state.connector.sourceType)
    return steps.map((step) =>
      step.key === 'deploy'
        ? { ...step, title: 'Review', subtitle: 'Save · runtime · monitoring' }
        : step,
    )
  }, [state])

  const currentStepKey = wizardSteps[stepIndex]?.key ?? 'connect'
  const completion = useMemo(() => (state ? computeStepCompletion(state) : null), [state])

  const requestedStepKey = parseWizardStepQuery(searchParams.get('step'))

  useEffect(() => {
    if (!requestedStepKey) return
    if (appliedQueryStepRef.current === requestedStepKey) return
    const idx = wizardStepIndexForKey(wizardSteps, requestedStepKey)
    if (idx < 0) return
    appliedQueryStepRef.current = requestedStepKey
    setStepIndex((prev) => (prev === idx ? prev : idx))
    const nextParams = new URLSearchParams(searchParams)
    if (nextParams.has('step')) {
      nextParams.delete('step')
      setSearchParams(nextParams, { replace: true })
    }
  }, [requestedStepKey, searchParams, setSearchParams, wizardSteps])

  const refreshRuntimeSnapshot = useCallback(async () => {
    if (backendStreamId == null) return
    const bundle = await fetchStreamRuntimeStatsHealth(backendStreamId, 80, '1h')
    const status = bundle?.stats?.stream_status ?? bundle?.health?.stream_status
    if (status) setRuntimeStatusRaw(status)
  }, [backendStreamId])

  useEffect(() => {
    void refreshRuntimeSnapshot()
  }, [refreshRuntimeSnapshot])

  const updateConnector = useCallback((patch: Partial<WizardState['connector']>) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, connector: { ...prev.connector, ...patch } } : prev))
  }, [])
  const updateStreamConfig = useCallback((patch: Partial<WizardState['stream']>) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, stream: { ...prev.stream, ...patch } } : prev))
  }, [])
  // Preview/sample results stay local. Autosave and leave-flush still require workspace_mutations.
  const updateApiTest = useCallback((next: WizardState['apiTest']) => {
    setState((prev) => {
      if (!prev) return prev
      const stream = mergeStreamSampleConfirmations(prev.stream, next)
      return { ...prev, apiTest: apiTestWithSavedRecordPath({ connector: prev.connector, stream }, next), stream }
    })
  }, [])
  const patchStream = useCallback((patch: Partial<WizardState['stream']>) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, stream: { ...prev.stream, ...patch } } : prev))
  }, [])

  const setEventArrayPath = useCallback((path: string) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => {
      if (!prev) return prev
      const raw = prev.apiTest.parsedJson ?? prev.apiTest.rawResponse
      const rawObj = raw !== null && typeof raw === 'object' ? raw : null
      const normalized = normalizeEventArrayPath(path) || (Array.isArray(rawObj) ? '$' : '')
      const useWhole = normalized.length === 0
      const nextStream = {
        ...prev.stream,
        eventArrayPath: normalized,
        useWholeResponseAsEvent: useWhole,
        eventRootPath: '',
        eventRootConfirmedForApiTestAt: null,
        customExtractionValidatedForApiTestAt: null,
        customExtractionValidationOk: false,
      }
      const extracted = wizardExtractEvents(rawObj, normalized, '')
      const mergedStream = mergeStreamSampleConfirmations(nextStream, prev.apiTest)
      return {
        ...prev,
        stream: mergedStream,
        apiTest: {
          ...prev.apiTest,
          ...buildApiTestExtractedEventsPatch(extracted, prev.apiTest.analysis, {
            stream: mergedStream,
            apiTest: prev.apiTest,
          }),
        },
      }
    })
  }, [])

  const setEventRootPath = useCallback((path: string) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => {
      if (!prev) return prev
      const arrayPath = prev.stream.eventArrayPath.trim() || '$'
      const normalizedInput = normalizeEventRootPath(path)
      const normalized =
        normalizedInput && normalizedInput.startsWith('$')
          ? eventRootPathFromClick(normalizedInput, arrayPath) || normalizedInput
          : normalizedInput
      const nextStream = mergeStreamSampleConfirmations(
        {
          ...prev.stream,
          eventRootPath: normalized,
          customExtractionValidatedForApiTestAt: null,
          customExtractionValidationOk: false,
        },
        prev.apiTest,
      )
      return { ...prev, stream: nextStream }
    })
  }, [])

  const setCheckpoint = useCallback(
    (patch: Partial<Pick<WizardConfigState, 'checkpointFieldType' | 'checkpointSourcePath' | 'checkpointMode'>>) => {
      if (!canMutateWorkspaceRef.current) return
      setState((prev) => {
        if (!prev) return prev
        let checkpointSourcePath = patch.checkpointSourcePath ?? prev.stream.checkpointSourcePath
        if (patch.checkpointSourcePath !== undefined && checkpointSourcePath.trim()) {
          const rawPath = checkpointSourcePath.trim()
          const arrayPath = prev.stream.eventArrayPath.trim() || '$'
          if (rawPath.startsWith('$') && /\[\d+\]/.test(rawPath)) {
            checkpointSourcePath = checkpointPathFromClick(rawPath, arrayPath, 0)
          } else {
            checkpointSourcePath = normalizeCheckpointRelativePath(rawPath)
          }
        }
        return {
          ...prev,
          stream: mergeStreamSampleConfirmations(prev.stream, prev.apiTest, {
            ...patch,
            ...(patch.checkpointSourcePath !== undefined ? { checkpointSourcePath } : {}),
            customExtractionValidatedForApiTestAt: null,
            customExtractionValidationOk: false,
          }),
        }
      })
    },
    [],
  )

  const loadOperationalSample = useCallback((id: OperationalSampleId) => {
    if (!canMutateWorkspaceRef.current) return
    const sample = getOperationalSample(id)
    const startedAt = Date.now()
    const analysis = buildAnalysisForSample(sample, '', '')
    const samplePatch = buildApiTestSuccessPatch(sample.payload, analysis)
    setOperationalSampleId(id)
    setState((prev) => {
      if (!prev) return prev
      return {
        ...prev,
        stream: {
          ...prev.stream,
          eventArrayPath: '',
          eventRootPath: '',
          useWholeResponseAsEvent: false,
          checkpointSourcePath: '',
          checkpointFieldType: '',
          recordSelectionMode: 'basic',
          customExtractionValidatedForApiTestAt: null,
          customExtractionValidationOk: false,
          recordPathConfirmedForApiTestAt: null,
          eventRootConfirmedForApiTestAt: null,
          checkpointConfirmedForApiTestAt: null,
        },
        apiTest: {
          ...prev.apiTest,
          status: 'success',
          ok: true,
          requestUrl: `local://operational-sample/${id}`,
          method: prev.stream.httpMethod,
          statusCode: 200,
          responseHeaders: { 'x-operational-sample': id },
          rawBody: JSON.stringify(sample.payload),
          parsedJson: sample.payload,
          rawResponse: sample.payload,
          ...samplePatch,
          analysis,
          startedAt,
          finishedAt: startedAt + 1,
          errorCode: null,
          errorType: null,
          errorMessage: null,
          targetStatusCode: null,
          targetResponseBody: null,
          hint: null,
          apiBacked: false,
          steps: [],
          responseSample: null,
          effectiveHeadersMasked: null,
          actualRequestSent: null,
          s3ConnectivityPassed: false,
          remoteProbe: null,
        },
      }
    })
  }, [])

  const setMapping = useCallback((mapping: WizardState['mapping']) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, mapping } : prev))
  }, [])
  const setMappingMode = useCallback((mappingMode: WizardState['mappingMode']) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, mappingMode } : prev))
  }, [])
  const setFullEventJsonata = useCallback((fullEventJsonataExpression: string) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, fullEventJsonataExpression } : prev))
  }, [])
  const setFullEventRegexConfigJson = useCallback((fullEventRegexConfigJson: string) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, fullEventRegexConfigJson } : prev))
  }, [])
  const setTransformRules = useCallback((transformRules: WizardState['transformRules']) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, transformRules } : prev))
  }, [])
  const setEnrichment = useCallback((enrichment: WizardState['enrichment']) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, enrichment } : prev))
  }, [])
  const enableEnrichment = useCallback(() => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, enrichmentEnabled: true } : prev))
  }, [])
  const setUnmappedFieldsPolicy = useCallback((unmappedFieldsPolicy: WizardState['unmappedFieldsPolicy']) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (prev ? { ...prev, unmappedFieldsPolicy } : prev))
  }, [])
  const setEnrichmentOverridePolicy = useCallback(
    (enrichmentOverridePolicy: NonNullable<WizardState['enrichmentOverridePolicy']>) => {
      if (!canMutateWorkspaceRef.current) return
      setState((prev) => (prev ? { ...prev, enrichmentOverridePolicy } : prev))
    },
    [],
  )
  const setDataProtection = useCallback((patch: Partial<WizardState['dataProtection']>) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => (
      prev ? { ...prev, dataProtection: { ...prev.dataProtection, ...patch } } : prev
    ))
  }, [])
  const setDestinations = useCallback((patch: Partial<WizardState['destinations']>) => {
    if (!canMutateWorkspaceRef.current) return
    setState((prev) => {
      if (!prev) return prev
      return {
        ...prev,
        destinations: {
          ...prev.destinations,
          ...patch,
          routeDrafts: patch.routeDrafts ?? prev.destinations.routeDrafts,
          destinationKindsById: patch.destinationKindsById
            ? { ...prev.destinations.destinationKindsById, ...patch.destinationKindsById }
            : prev.destinations.destinationKindsById,
          messagePrefixEnabledByDestinationId: patch.messagePrefixEnabledByDestinationId
            ? {
                ...prev.destinations.messagePrefixEnabledByDestinationId,
                ...patch.messagePrefixEnabledByDestinationId,
              }
            : prev.destinations.messagePrefixEnabledByDestinationId,
        },
      }
    })
  }, [])

  const navigateToWizardStep = useCallback(
    (key: WizardStepKey) => {
      const idx = wizardStepIndexForKey(wizardSteps, key)
      if (idx >= 0) setStepIndex(idx)
    },
    [wizardSteps],
  )

  const navigateToLegacySubstep = useCallback(
    (legacyKey: WizardLegacySubstepKey) => {
      if (legacyKey === 'data_protection') setDataProtectionDrawerOpen(true)
      navigateToWizardStep(legacySubstepToWizardStep(legacyKey))
    },
    [navigateToWizardStep],
  )

  const refreshDestinationsFromApi = useCallback(async () => {
    if (backendStreamId == null) return
    const refreshed = await refreshWizardDestinationsFromStream(backendStreamId)
    if (!refreshed) return
    setState((prev) => {
      if (!prev) return prev
      const confirmedDrafts = confirmedStateRef.current?.destinations.routeDrafts ?? []
      const mergedDrafts = mergeDeliveryPanelRouteDrafts(
        prev.destinations.routeDrafts,
        refreshed.destinations.routeDrafts,
        confirmedDrafts,
      )
      if (confirmedStateRef.current && confirmedSavedSnapshotRef.current) {
        const nextConfirmed = confirmDeliveryPanelServerFields(
          confirmedStateRef.current,
          refreshed.destinations.routeDrafts,
        )
        confirmedStateRef.current = nextConfirmed
        confirmedSavedSnapshotRef.current = replacePersistedConcernSnapshot(
          confirmedSavedSnapshotRef.current,
          nextConfirmed,
          'destinations',
        )
      }
      return withoutRemovedRouteRows({
        ...prev,
        destinations: {
          ...prev.destinations,
          routeDrafts: mergedDrafts,
        },
        outcome: prev.outcome
          ? {
              ...prev.outcome,
              routeId: refreshed.routeIds[0] ?? prev.outcome.routeId,
              routeIds: refreshed.routeIds,
            }
          : prev.outcome,
      })
    })
  }, [backendStreamId])

  const runtimeAllowsPlatformSave = runtimeStatus === 'STOPPED' || runtimeStatus === 'IDLE'

  const reloadSavedConfiguration = useCallback(async (): Promise<WizardState | null> => {
    if (backendStreamId == null) return null
    const hydrated = await hydrateWizardStateFromStream(backendStreamId)
    if (!hydrated) return null
    const next = applySampleConfirmationToWizardState(hydrated)
    confirmedStateRef.current = next
    confirmedSavedSnapshotRef.current = persistedWizardConfigSnapshot(next)
    failedAttemptSnapshotRef.current = null
    latestStateRef.current = next
    setState(next)
    clearStreamEditDraft(backendStreamId)
    setLocalDraftStatus('clean')
    setDeliveryProjectionRevision((revision) => revision + 1)
    return next
  }, [backendStreamId])

  /** Drop every unsaved local change and reload the saved configuration (BFS F-903). */
  const discardAllLocalChanges = useCallback(async () => {
    if (backendStreamId == null || isSavingRef.current) return
    const next = await reloadSavedConfiguration()
    if (!next) {
      setSaveError('The saved configuration could not be reloaded. Your local draft was kept.')
      return
    }
    setSaveError(null)
    setSaveSuccess('Local changes discarded. The saved configuration was reloaded.')
    await refreshRuntimeSnapshot()
  }, [backendStreamId, refreshRuntimeSnapshot, reloadSavedConfiguration])

  const reloadAfterRevisionRestore = useCallback(async () => {
    if (backendStreamId == null) return
    const hydrated = await hydrateWizardStateFromStream(backendStreamId)
    if (!hydrated) {
      setSaveError('The revision was restored, but the Stream could not be reloaded. Refresh before editing.')
      return
    }
    const next = applySampleConfirmationToWizardState(hydrated)
    confirmedStateRef.current = next
    confirmedSavedSnapshotRef.current = persistedWizardConfigSnapshot(next)
    failedAttemptSnapshotRef.current = null
    latestStateRef.current = next
    setState(next)
    clearStreamEditDraft(backendStreamId)
    setLocalDraftStatus('clean')
    setSaveError(null)
    setSaveSuccess('Saved revision restored. The Stream remains stopped until you start it.')
    setDeliveryProjectionRevision((revision) => revision + 1)
    await refreshRuntimeSnapshot()
  }, [backendStreamId, refreshRuntimeSnapshot])

  const handleSave = useCallback(async (opts?: { manual?: boolean }): Promise<boolean> => {
    const manual = opts?.manual === true
    const stateToSave = latestStateRef.current
    if (!canMutateWorkspace || !stateToSave || backendStreamId == null || isSavingRef.current) return false
    if (!runtimeAllowsPlatformSave) {
      try {
        saveStreamEditDraft(backendStreamId, stateToSave, currentStepKey)
        setLocalDraftStatus('saved')
      } catch {
        setLocalDraftStatus('failed')
      }
      setSaveError(
        'Stop the Stream before saving configuration changes to the platform. Your local draft is preserved; the running configuration was not changed.',
      )
      return false
    }
    if (manual && saveTimerRef.current != null) {
      window.clearTimeout(saveTimerRef.current)
      saveTimerRef.current = null
    }
    const limitError = wizardRateLimitBlockReason(stateToSave)
    if (limitError) {
      setSaveSuccess(null)
      setSaveError(`${limitError} Nothing was saved.`)
      return false
    }
    isSavingRef.current = true
    setIsSaving(true)
    setSaveError(null)
    setSaveSuccess(null)
    let saveConfirmed = false
    const submittedSnapshot = persistedWizardConfigSnapshot(stateToSave)
    const draftStillMatches = () => {
      const current = latestStateRef.current
      return current != null && persistedWizardConfigSnapshot(current) === submittedSnapshot
    }
    try {
      const result = await persistWizardStreamEdits(backendStreamId, stateToSave, {
        confirmedState: confirmedStateRef.current,
      })
      // Route synchronization can persist before a later mapping/governance concern makes
      // the overall save partial. Always reload the server projection after the sync attempt.
      setDeliveryProjectionRevision((revision) => revision + 1)
      const draftMovedDuringSave = !draftStillMatches()
      const routeIdsByDraftKey = result.routeIdsByDraftKey ?? {}
      const withIdentity = (current: WizardState) =>
        applyPersistedRevisions(applyCreatedRouteIdentity(current, routeIdsByDraftKey), {
          streamUpdatedAt: result.streamUpdatedAt,
          routeUpdatedAtByDraftKey: result.routeUpdatedAtByDraftKey,
        })
      if (latestStateRef.current) latestStateRef.current = withIdentity(latestStateRef.current)
      setState((prev) => {
        if (!prev) return prev
        const next = withIdentity(prev)
        latestStateRef.current = next
        return next
      })
      const confirmedIdentity = withIdentity(stateToSave)
      const identitySnapshot = persistedWizardConfigSnapshot(confirmedIdentity)
      const draftStillMatchesIdentity = () => {
        const current = latestStateRef.current
        return current != null && persistedWizardConfigSnapshot(current) === identitySnapshot
      }
      const clearPersistFailure = (current: WizardState, routePatch?: { routeId: number | null; routeIds: number[] }) => {
        if (!current.outcome) return current
        return {
          ...current,
          outcome: {
            ...current.outcome,
            ...(routePatch ?? {}),
            errors: [],
            reconciliationNote: null,
          },
        }
      }
      const confirmSaved = (next: WizardState) => {
        confirmedSavedSnapshotRef.current = persistedWizardConfigSnapshot(next)
        confirmedStateRef.current = next
        failedAttemptSnapshotRef.current = null
        latestStateRef.current = next
      }
      const confirmSubmittedIdentityOnly = () => {
        confirmedSavedSnapshotRef.current = identitySnapshot
        confirmedStateRef.current = confirmedIdentity
        failedAttemptSnapshotRef.current = null
      }
      if (result.dataProtectionPersisted && confirmedSavedSnapshotRef.current && !result.ok) {
        confirmedSavedSnapshotRef.current = replacePersistedConcernSnapshot(
          confirmedSavedSnapshotRef.current,
          confirmedIdentity,
          'dataProtection',
        )
        if (confirmedStateRef.current) {
          confirmedStateRef.current = {
            ...confirmedStateRef.current,
            dataProtection: confirmedIdentity.dataProtection,
          }
        }
      }
      if (result.ok) {
        if (draftMovedDuringSave) {
          confirmSubmittedIdentityOnly()
        } else if (manual) {
          const rehydrated = await hydrateWizardStateFromStream(backendStreamId)
          if (!draftStillMatchesIdentity()) {
            confirmSubmittedIdentityOnly()
          } else {
            const next = rehydrated ? clearPersistFailure(rehydrated) : clearPersistFailure(confirmedIdentity)
            confirmSaved(next)
            setState(next)
          }
        } else {
          const refreshedDestinations = await refreshWizardDestinationsFromStream(backendStreamId)
          if (!draftStillMatchesIdentity()) {
            confirmSubmittedIdentityOnly()
          } else {
            setState((prev) => {
              if (!prev) return prev
              if (persistedWizardConfigSnapshot(prev) !== identitySnapshot) {
                confirmSubmittedIdentityOnly()
                latestStateRef.current = prev
                return prev
              }
              const next = clearPersistFailure(
                refreshedDestinations
                  ? { ...prev, destinations: refreshedDestinations.destinations }
                  : prev,
                refreshedDestinations
                  ? {
                      routeId: refreshedDestinations.routeIds[0] ?? prev.outcome?.routeId ?? null,
                      routeIds: refreshedDestinations.routeIds,
                    }
                  : undefined,
              )
              confirmSaved(next)
              return next
            })
          }
        }
        saveConfirmed = true
        const latestAfterSave = latestStateRef.current
        if (
          latestAfterSave &&
          persistedWizardConfigSnapshot(latestAfterSave) === confirmedSavedSnapshotRef.current
        ) {
          clearStreamEditDraft(backendStreamId)
          setLocalDraftStatus('clean')
        } else if (latestAfterSave) {
          try {
            saveStreamEditDraft(backendStreamId, latestAfterSave, currentStepKey)
            setLocalDraftStatus('saved')
          } catch {
            setLocalDraftStatus('failed')
          }
        }
        await refreshRuntimeSnapshot()
        onSaved?.()
        setSaveSuccess('Saved to the platform. The Stream remains stopped until you start it.')
        window.setTimeout(() => setSaveSuccess(null), 3000)
      } else if (draftMovedDuringSave) {
        failedAttemptSnapshotRef.current = identitySnapshot
        setSaveError(result.errors.join(' · ') || 'Save failed.')
      } else {
        let message = result.errors.join(' · ') || 'Save failed.'
        try {
          const reconciled = await reconcileWizardAfterPartialPersist(backendStreamId, stateToSave, result.errors, {
            persistedObjects: result.persistedObjects,
            notPersistedObjects: result.notPersistedObjects,
          })
          if (reconciled.note) message = `${message} ${reconciled.note}`
          if (!draftStillMatchesIdentity()) {
            failedAttemptSnapshotRef.current = identitySnapshot
          } else setState((prev) => {
            if (!prev) return prev
            if (persistedWizardConfigSnapshot(prev) !== identitySnapshot) {
              failedAttemptSnapshotRef.current = identitySnapshot
              latestStateRef.current = prev
              return prev
            }
            const next: WizardState = {
              ...prev,
              ...(reconciled.appliedDestinations ? { destinations: reconciled.state.destinations } : {}),
              ...(reconciled.appliedStream ? { stream: reconciled.state.stream } : {}),
              ...(reconciled.appliedMapping
                ? {
                    mapping: reconciled.state.mapping,
                    mappingMode: reconciled.state.mappingMode,
                    fullEventJsonataExpression: reconciled.state.fullEventJsonataExpression,
                    fullEventRegexConfigJson: reconciled.state.fullEventRegexConfigJson,
                    unmappedFieldsPolicy: reconciled.state.unmappedFieldsPolicy,
                    transformRules: reconciled.state.transformRules,
                    mappingRawPayloadMode: reconciled.state.mappingRawPayloadMode,
                    enrichment: reconciled.state.enrichment,
                    enrichmentEnabled: reconciled.state.enrichmentEnabled,
                    enrichmentOverridePolicy: reconciled.state.enrichmentOverridePolicy,
                    enrichmentPassthrough: reconciled.state.enrichmentPassthrough,
                  }
                : {}),
            }
            if (prev.outcome) {
              next.outcome = {
                ...prev.outcome,
                ...(reconciled.appliedDestinations && reconciled.state.outcome
                  ? {
                      routeId: reconciled.state.outcome.routeId,
                      routeIds: reconciled.state.outcome.routeIds,
                    }
                  : {}),
                errors: result.errors,
                reconciliationNote: reconciled.note,
              }
            }
            failedAttemptSnapshotRef.current = persistedWizardConfigSnapshot(next)
            latestStateRef.current = next
            return next
          })
        } catch {
          message = `${message} Could not read back persisted state after the save error. This draft is not confirmed as saved.`
          failedAttemptSnapshotRef.current = identitySnapshot
        }
        setSaveError(message)
      }
    } finally {
      isSavingRef.current = false
      setIsSaving(false)
    }
    return saveConfirmed
  }, [
    backendStreamId,
    canMutateWorkspace,
    currentStepKey,
    onSaved,
    refreshRuntimeSnapshot,
    runtimeAllowsPlatformSave,
  ])

  useEffect(() => {
    if (!canMutateWorkspace || !state || backendStreamId == null || isSaving) return
    const snapshot = persistedWizardConfigSnapshot(state)
    if (snapshot === confirmedSavedSnapshotRef.current) {
      clearStreamEditDraft(backendStreamId)
      setLocalDraftStatus('clean')
      return
    }
    if (saveTimerRef.current != null) window.clearTimeout(saveTimerRef.current)
    setLocalDraftStatus('saving')
    saveTimerRef.current = window.setTimeout(() => {
      saveTimerRef.current = null
      try {
        saveStreamEditDraft(backendStreamId, state, currentStepKey)
        setLocalDraftStatus('saved')
      } catch {
        setLocalDraftStatus('failed')
      }
    }, 1200)
    return () => {
      if (saveTimerRef.current != null) {
        window.clearTimeout(saveTimerRef.current)
        saveTimerRef.current = null
      }
    }
  }, [backendStreamId, canMutateWorkspace, currentStepKey, isSaving, state])

  // Preserve pending edits locally on leave. Never turn an unmount into a hidden platform apply.
  useEffect(() => {
    return () => {
      if (!canMutateWorkspace) return
      if (saveTimerRef.current != null) {
        window.clearTimeout(saveTimerRef.current)
        saveTimerRef.current = null
      }
      const latest = latestStateRef.current
      if (!latest || backendStreamId == null) return
      if (persistedWizardConfigSnapshot(latest) === confirmedSavedSnapshotRef.current) {
        clearStreamEditDraft(backendStreamId)
        return
      }
      try {
        saveStreamEditDraft(backendStreamId, latest, currentStepKey)
      } catch {
        // beforeunload/route guards still protect the authoritative server configuration.
      }
    }
  }, [backendStreamId, canMutateWorkspace, currentStepKey])

  const runtimeVerificationBlockedNow = useCallback(() => {
    const latest = latestStateRef.current
    if (!latest) return true
    return editRuntimeVerificationBlocked({
      isSaving: isSavingRef.current,
      saveFailed: saveErrorRef.current != null,
      persistErrorCount: latest.outcome?.errors.length ?? 0,
      draftSnapshot: persistedWizardConfigSnapshot(latest),
      confirmedSavedSnapshot: confirmedSavedSnapshotRef.current,
    })
  }, [])

  /**
   * Start and Stop bump the stream row's `updated_at`, which is also the revision token a save is
   * checked against. Without this the documented flow "Stop the Stream, then Save now" always failed
   * with STREAM_STALE_WRITE and the reload advice dropped the local draft (F-148). After this page's
   * own control action, adopt the server's current token in the draft, the confirmed baseline and
   * the stored local draft; no draft content changes.
   */
  const adoptServerStreamRevision = useCallback(
    (serverUpdatedAt: unknown) => {
      const token = typeof serverUpdatedAt === 'string' ? serverUpdatedAt.trim() : ''
      if (!token || backendStreamId == null) return
      const adopt = (current: WizardState): WizardState =>
        (typeof current.streamUpdatedAt === 'string' ? current.streamUpdatedAt.trim() : '') === token
          ? current
          : applyPersistedRevisions(current, { streamUpdatedAt: token })
      if (latestStateRef.current) latestStateRef.current = adopt(latestStateRef.current)
      if (confirmedStateRef.current) confirmedStateRef.current = adopt(confirmedStateRef.current)
      setState((prev) => (prev ? adopt(prev) : prev))
      try {
        const stored = loadStreamEditDraft(backendStreamId)
        if (stored && latestStateRef.current) {
          saveStreamEditDraft(backendStreamId, latestStateRef.current, stored.stepKey)
        }
      } catch {
        // Browser storage is best effort; the in-memory draft already carries the new token.
      }
    },
    [backendStreamId],
  )

  const runStreamControl = useCallback(
    async (action: 'start' | 'stop') => {
      if (!canRuntimeControl || backendStreamId == null || controlBusy) return
      if (action === 'start' && (runOnceBusy || runtimeVerificationBlockedNow())) return
      setControlBusy(true)
      setControlMessage(null)
      try {
        const res =
          action === 'start' ? await startRuntimeStream(backendStreamId) : await stopRuntimeStream(backendStreamId)
        if (res) {
          setControlMessage(res.message)
          await refreshRuntimeSnapshot()
          const found = await fetchStreamByIdFresh(backendStreamId)
          if (found?.status) setRuntimeStatusRaw(found.status)
          adoptServerStreamRevision(found?.updated_at)
        } else {
          setControlMessage('Runtime API unavailable · control action not applied.')
        }
      } catch (error) {
        setControlMessage(
          `Runtime ${action} failed · ${formatApiErrorMessage(error)}`,
        )
      } finally {
        setControlBusy(false)
      }
    },
    [
      adoptServerStreamRevision,
      backendStreamId,
      canRuntimeControl,
      controlBusy,
      refreshRuntimeSnapshot,
      runOnceBusy,
      runtimeVerificationBlockedNow,
    ],
  )

  const pushSource = resolveSourceTypePresentation(state?.connector.sourceType).runtime.usesPushIngest

  const executeRunOnce = useCallback(async () => {
    if (!canRuntimeControl || backendStreamId == null || runOnceBusy || controlBusy || isStarting || runtimeVerificationBlockedNow()) return
    setRunOnceBusy(true)
    setRunOnceNotice(null)
    setEditDeliveryProof(null)
    setEditRunOnceError(null)
    try {
      const proof = await proveStreamRunOnce(backendStreamId, priorDeliveryProofRef.current)
      priorDeliveryProofRef.current = nextDeliveryProofPrior(
        backendStreamId,
        priorDeliveryProofRef.current,
        proof,
      )
      setEditDeliveryProof(proof)
      const proven = proof.status === 'proven' || proof.status === 'recovered' || proof.status === 'no_events'
      setRunOnceNotice({
        variant: proven ? 'success' : 'error',
        lines: deliveryProofLines(proof),
      })
      await refreshRuntimeSnapshot()
    } catch (error) {
      setEditDeliveryProof(null)
      setEditRunOnceError(formatApiErrorMessage(error))
      setRunOnceNotice({ variant: 'error', lines: formatRunOnceErrorLines(error) })
    } finally {
      setRunOnceBusy(false)
    }
  }, [backendStreamId, canRuntimeControl, controlBusy, isStarting, refreshRuntimeSnapshot, runOnceBusy, runtimeVerificationBlockedNow])

  const handleStart = useCallback(async () => {
    if (!canRuntimeControl || backendStreamId == null || isStarting || controlBusy || runOnceBusy || isStreamSchedulerActive(runtimeStatus) || runtimeVerificationBlockedNow()) return
    setIsStarting(true)
    setControlMessage(null)
    try {
      const result = await startRuntimeStream(backendStreamId)
      setControlMessage(result?.message ?? 'Runtime start result could not be verified.')
      await refreshRuntimeSnapshot()
      if (result) {
        const found = await fetchStreamByIdFresh(backendStreamId)
        if (found?.status) setRuntimeStatusRaw(found.status)
        adoptServerStreamRevision(found?.updated_at)
      }
    } catch (error) {
      setControlMessage(
        `Runtime start failed · ${formatApiErrorMessage(error)}`,
      )
    } finally {
      setIsStarting(false)
    }
  }, [adoptServerStreamRevision, backendStreamId, canRuntimeControl, controlBusy, isStarting, refreshRuntimeSnapshot, runOnceBusy, runtimeStatus, runtimeVerificationBlockedNow])

  const handleApplyAndStart = useCallback(async () => {
    if (
      !canRuntimeControl ||
      backendStreamId == null ||
      isStarting ||
      isSavingRef.current ||
      !runtimeAllowsPlatformSave
    ) return

    const latest = latestStateRef.current
    if (!latest) return
    const hasPendingDraft =
      persistedWizardConfigSnapshot(latest) !== confirmedSavedSnapshotRef.current
    if (hasPendingDraft) {
      const saved = await handleSave({ manual: true })
      if (!saved) return
      if (runtimeVerificationBlockedNow()) {
        setControlMessage(
          'Apply & start stopped because the draft changed while saving. Review the latest draft and apply again.',
        )
        return
      }
    }

    setIsStarting(true)
    setControlMessage(null)
    try {
      const result = await startRuntimeStream(backendStreamId)
      setControlMessage(
        result?.message ??
          'Saved configuration is confirmed, but the Stream start failed or could not be verified. Runtime is not shown as running until live state confirms it.',
      )
      await refreshRuntimeSnapshot()
      const found = await fetchStreamById(backendStreamId)
      if (found?.status) setRuntimeStatusRaw(found.status)
    } finally {
      setIsStarting(false)
    }
  }, [
    backendStreamId,
    canRuntimeControl,
    handleSave,
    isStarting,
    refreshRuntimeSnapshot,
    runtimeAllowsPlatformSave,
    runtimeVerificationBlockedNow,
  ])

  // Count held data and history (quarantine, replay, backfill, protection, routes, logs) every time the dialog opens; the delete is
  // blocked until the count is known so held data is never destroyed unseen.
  useEffect(() => {
    if (!streamDeleteOpen || backendStreamId == null) return
    let cancelled = false
    setStreamDeleteImpact({ status: 'loading' })
    void fetchStreamDeleteImpact(backendStreamId)
      .then((impact) => {
        if (cancelled) return
        if (impact.stream_id !== backendStreamId || [
          impact.quarantined_events, impact.pending_replay_jobs,
          impact.resolved_quarantine_events, impact.completed_replay_jobs,
          impact.backfill_jobs, impact.protection_rules, impact.routes, impact.delivery_logs,
        ].some((count) => !Number.isInteger(count) || count < 0)) {
          setStreamDeleteImpact({ status: 'error', message: 'Delete impact does not match the selected stream or is incomplete.' })
          return
        }
        setStreamDeleteImpact({
          status: 'ready',
          quarantinedEvents: impact.quarantined_events,
          pendingReplayJobs: impact.pending_replay_jobs,
          resolvedQuarantineEvents: impact.resolved_quarantine_events,
          completedReplayJobs: impact.completed_replay_jobs,
          backfillJobs: impact.backfill_jobs,
          protectionRules: impact.protection_rules,
          routes: impact.routes,
          deliveryLogs: impact.delivery_logs,
        })
      })
      .catch((e: unknown) => {
        if (cancelled) return
        setStreamDeleteImpact({ status: 'error', message: formatApiErrorMessage(e, 'request failed') })
      })
    return () => {
      cancelled = true
    }
  }, [backendStreamId, streamDeleteOpen])

  // The display normalization maps STOPPING and STOP_FAILED to STOPPED.
  // A destructive action must instead require a verified stopped raw state.
  const deleteRuntimeState = runtimeStatusRaw.trim().toUpperCase()
  const streamDeleteBlockReason =
    controlBusy || runOnceBusy || isStarting || isSaving
      ? 'Wait for the current operation to finish before deleting.'
      : ['STOPPED', 'PAUSED', 'IDLE'].includes(deleteRuntimeState)
        ? null
        : deleteRuntimeState === 'STOPPING' || deleteRuntimeState === 'STOP_FAILED'
          ? 'Wait until the stream has stopped and runtime ownership is released.'
          : isStreamSchedulerActive(runtimeStatus)
            ? 'Stop the stream before deleting.'
            : 'Runtime state is not verified. Refresh and confirm the stream is stopped before deleting.'
  const persistedStreamName = confirmedStateRef.current?.stream.name ?? ''

  const executeStreamDelete = useCallback(async () => {
    if (!canMutateWorkspace || backendStreamId == null || streamDeleteBlockReason || streamDeleteBusy) return
    if (!persistedStreamName.trim() || streamDeleteConfirm.trim() !== persistedStreamName.trim()) return
    if (streamDeleteImpact.status !== 'ready') return
    setStreamDeleteBusy(true)
    setStreamDeleteError(null)
    try {
      await deleteStream(backendStreamId)
      // The operator explicitly confirmed deletion; do not block its completed exit.
      allowedNextPathRef.current = NAV_PATH.streams
      navigate(NAV_PATH.streams, { state: { operationNotice: 'Stream deleted.' } })
    } catch (e) {
      setStreamDeleteError(formatApiErrorMessage(e, 'Delete failed.'))
    } finally {
      setStreamDeleteBusy(false)
    }
  }, [backendStreamId, canMutateWorkspace, navigate, persistedStreamName, streamDeleteBlockReason, streamDeleteBusy, streamDeleteConfirm, streamDeleteImpact.status])

  const headerStatus = runtimeStatus
  const headerStatusTone =
    headerStatus === 'ERROR'
      ? 'error'
      : headerStatus === 'DEGRADED'
        ? 'warning'
        : headerStatus === 'RUNNING'
          ? 'success'
          : 'neutral'

  const operationalBadges = useMemo(
    () => buildOperationalStreamBadges(state?.stream.name ?? streamId, state?.connector.sourceType),
    [state?.connector.sourceType, state?.stream.name, streamId],
  )
  const runControlTooltipExtra = operationalRunControlTooltipSupplement(state?.stream.name ?? streamId)

  const runtimeVerificationBlocked = !state
    ? true
    : editRuntimeVerificationBlocked({
        isSaving,
        saveFailed: saveError != null,
        persistErrorCount: state.outcome?.errors.length ?? 0,
        draftSnapshot: persistedWizardConfigSnapshot(state),
        confirmedSavedSnapshot: confirmedSavedSnapshotRef.current,
      })

  const startBlockedReason = !state
    ? null
    : editRuntimeBlockReason({
        isSaving,
        saveFailed: saveError != null,
        persistErrorCount: state.outcome?.errors.length ?? 0,
        draftSnapshot: persistedWizardConfigSnapshot(state),
        confirmedSavedSnapshot: confirmedSavedSnapshotRef.current,
      })
  const dataProtectionHasDraftChanges =
    state != null &&
    confirmedStateRef.current != null &&
    JSON.stringify(state.dataProtection.intents) !== JSON.stringify(confirmedStateRef.current.dataProtection.intents)
  const dataProtectionFailureShown =
    /data-protection|protection-rules|policy-rules|classification-rules/i.test(
      `${saveError ?? ''} ${(state?.outcome?.errors ?? []).join(' ')}`,
    )

  /** Escape from a failed Data Protection save: drop only the Data Protection part of the draft. */
  const discardDataProtectionChanges = useCallback(() => {
    const confirmed = confirmedStateRef.current
    if (!confirmed) return
    setSaveError(null)
    setState((prev) => {
      if (!prev) return prev
      const next: WizardState = {
        ...prev,
        dataProtection: confirmed.dataProtection,
        outcome: prev.outcome ? { ...prev.outcome, errors: [], reconciliationNote: null } : prev.outcome,
      }
      latestStateRef.current = next
      return next
    })
  }, [])

  const handleBlockedEditNavigation = useCallback((pending: WizardBlockedNavigation) => {
    // An asynchronous unmount flush is not a verified save. Remain in the editor.
    pending.reset()
    setExitNavigationBlocked(true)
  }, [])

  useEffect(() => {
    if (loading || state == null || !canMutateWorkspace || !runtimeVerificationBlocked) return
    const guard = (event: BeforeUnloadEvent) => {
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', guard)
    return () => window.removeEventListener('beforeunload', guard)
  }, [loading, state, canMutateWorkspace, runtimeVerificationBlocked])

  const confirmEditNavigation = () => {
    // A fire-and-forget unmount save is not authoritative persistence evidence.
    // Guard in-editor exit actions until the existing save contract is fulfilled.
    if (canMutateWorkspace && runtimeVerificationBlocked) {
      setExitNavigationBlocked(true)
      return false
    }
    setExitNavigationBlocked(false)
    return true
  }

  const saveStateLabel = !canMutateWorkspace
    ? 'Read-only'
    : isSaving
      ? 'Saving to platform…'
      : saveError
        ? 'Platform save blocked or failed'
        : saveSuccess
          ? 'Changes saved'
          : localDraftStatus === 'saving'
            ? 'Saving local draft…'
            : localDraftStatus === 'saved' || localDraftStatus === 'restored'
              ? 'Local draft saved'
              : localDraftStatus === 'stale'
                ? 'Stale local draft not restored'
                : localDraftStatus === 'failed'
                  ? 'Local draft save failed'
                  : 'Saved configuration'

  const savedRevisionToken =
    typeof state?.streamUpdatedAt === 'string' ? state.streamUpdatedAt.trim() : ''
  const draftLifecycleLabel = !canMutateWorkspace
    ? 'Read-only inspection'
    : isSaving
      ? 'Saving explicit platform configuration…'
      : localDraftStatus === 'saving'
        ? 'Saving local draft…'
        : localDraftStatus === 'saved' || localDraftStatus === 'restored'
          ? 'Local draft saved · not applied'
          : localDraftStatus === 'stale'
            ? 'Local draft from an older saved revision was not restored'
            : localDraftStatus === 'failed'
              ? 'Local draft save failed'
              : runtimeVerificationBlocked
                ? 'Pending local changes · not applied'
                : 'No pending draft changes'
  const savedLifecycleLabel = savedRevisionToken
    ? `Saved configuration · ${formatTimestampWithResolvedTimezone(savedRevisionToken, { precision: 'second' })}`
    : confirmedSavedSnapshotRef.current
      ? 'Saved configuration confirmed · revision token unavailable'
      : 'Saved configuration not verified'
  const runtimeLifecycleLabel =
    runtimeStatus === 'RUNNING'
      ? 'Running · exact running revision is not reported by the runtime API'
      : runtimeStatus === 'STOPPED'
        ? 'Stopped · no running revision is active'
        : `${runtimeStatus} · exact running revision is not reported`

  if (loading) {
    return (
      <div className="flex min-h-[40vh] items-center justify-center">
        <Loader2 className="h-6 w-6 animate-spin text-violet-600" aria-hidden />
      </div>
    )
  }

  if (loadError || !state || !completion) {
    return (
      <div className="rounded-lg border border-red-200/80 bg-red-500/[0.06] p-4 text-[13px] text-red-800 dark:border-red-500/35 dark:bg-red-500/10 dark:text-red-200">
        {loadError ?? 'Unable to open stream editor.'}
      </div>
    )
  }

  const nextLabel = EDIT_NEXT_STEP_LABEL[currentStepKey]
  const stagePurpose = wizardStagePurpose(currentStepKey)

  return (
    <div className="flex w-full min-w-0 flex-col gap-5 pb-8" data-testid="edit-stream-wizard">
      <WizardRouteLeaveGuard
        active={canMutateWorkspace && runtimeVerificationBlocked}
        allowedNextPathRef={allowedNextPathRef}
        allowSamePathname
        onBlocked={handleBlockedEditNavigation}
      />
      {!canMutateWorkspace || !canRuntimeControl ? (
        <p
          role="status"
          data-testid="stream-edit-readonly-banner"
          className="rounded-lg border border-amber-200/80 bg-amber-500/[0.06] px-3 py-2 text-sm text-amber-950 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-100/95"
        >
          {!canMutateWorkspace
            ? 'Read-only session: stream configuration, route changes, save, and delete are unavailable. Navigation and inspection remain available.'
            : null}
          {!canRuntimeControl ? ' Start, stop, and Run Now are unavailable.' : null}
        </p>
      ) : null}
      {/* Toolbar only — App Shell owns the page title */}
      <div className="space-y-3 border-b border-slate-200/80 pb-4 dark:border-gdc-divider">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <StatusBadge tone={headerStatusTone} className="font-bold uppercase tracking-wide">
              {headerStatus}
            </StatusBadge>
            <StreamOperationalBadges badges={operationalBadges} />
            <span
              className="inline-flex h-7 items-center rounded-md border border-slate-200/90 bg-slate-50 px-2.5 text-xs font-semibold text-slate-700 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-200"
              aria-live="polite"
            >
              {saveStateLabel}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {canRuntimeControl ? (
              <StreamRunControlSwitch
                status={runtimeStatus}
                busy={controlBusy}
                disabled={!isStreamSchedulerActive(runtimeStatus) && (runOnceBusy || runtimeVerificationBlocked)}
                disabledReason={!isStreamSchedulerActive(runtimeStatus) ? (startBlockedReason ?? undefined) : undefined}
                tooltipExtra={runControlTooltipExtra ?? undefined}
                onToggle={(nextActive) => void runStreamControl(nextActive ? 'start' : 'stop')}
              />
            ) : null}
            {canRuntimeControl && !pushSource ? (
              <button
                type="button"
                disabled={controlBusy || runOnceBusy || isStarting || runtimeVerificationBlocked}
                onClick={() => void executeRunOnce()}
                className="inline-flex h-9 items-center rounded-lg bg-gdc-primary px-3 text-sm font-semibold text-white hover:bg-violet-700 disabled:cursor-not-allowed disabled:opacity-60"
              >
                {runOnceBusy ? 'Running…' : 'Run Now'}
              </button>
            ) : null}
            <button
              type="button"
              onClick={() => {
                if (!confirmEditNavigation()) return
                if (embedded) onClose?.()
                else navigate(streamRuntimePath(streamId))
              }}
              className="inline-flex h-9 items-center rounded-lg border border-slate-200/90 bg-white px-3 text-sm font-semibold text-slate-700 shadow-sm hover:bg-slate-50 dark:border-gdc-border dark:bg-gdc-section dark:text-slate-200"
            >
              {embedded ? 'Close Stream configuration' : 'Back to monitoring'}
            </button>
            {canMutateWorkspace && backendStreamId != null && !embedded ? (
              <button
                type="button"
                disabled={Boolean(streamDeleteBlockReason) || !persistedStreamName.trim()}
                aria-describedby={streamDeleteBlockReason ? 'stream-delete-runtime-hint' : undefined}
                onClick={() => {
                  setStreamDeleteImpact({ status: 'loading' })
                  setStreamDeleteOpen(true)
                  setStreamDeleteConfirm('')
                  setStreamDeleteError(null)
                }}
                className="inline-flex h-9 items-center gap-1.5 rounded-lg border border-red-300/90 bg-white px-3 text-sm font-semibold text-red-800 shadow-sm hover:bg-red-50 disabled:cursor-not-allowed disabled:opacity-50 dark:border-red-500/40 dark:bg-gdc-section dark:text-red-200 dark:hover:bg-red-950/40"
                title={streamDeleteBlockReason ?? 'Delete this stream'}
              >
                <Trash2 className="h-3.5 w-3.5" aria-hidden />
                Delete
              </button>
            ) : null}
            {canMutateWorkspace && backendStreamId != null && !embedded && streamDeleteBlockReason ? (
              <span id="stream-delete-runtime-hint" className="text-xs text-slate-600 dark:text-gdc-muted" data-testid="stream-delete-running-hint">
                {streamDeleteBlockReason}
              </span>
            ) : null}
          </div>
        </div>
        <div className="min-w-0 space-y-2">
          <div
            data-testid="stream-configuration-lifecycle"
            className="grid gap-2 rounded-lg border border-slate-200/80 bg-slate-50/70 p-2.5 text-[11px] text-slate-600 dark:border-gdc-border dark:bg-gdc-card dark:text-gdc-mutedStrong sm:grid-cols-3"
          >
            <div data-testid="stream-lifecycle-draft">
              <span className="font-semibold text-slate-800 dark:text-slate-200">Draft</span>
              <span className="mt-0.5 block">{draftLifecycleLabel}</span>
              {canMutateWorkspace && !isSaving && !saveError && runtimeVerificationBlocked ? (
                // Also while the Stream runs: a draft that is not wanted must not need a Save (BFS F-1903).
                discardAsked ? (
                  <span className="mt-1 flex flex-wrap items-center gap-2" data-testid="edit-discard-draft-confirm">
                    <span>Drop every unsaved change of this draft?</span>
                    <button
                      type="button"
                      onClick={() => {
                        setDiscardAsked(false)
                        void discardAllLocalChanges()
                      }}
                      className="font-semibold text-red-700 hover:underline dark:text-red-300"
                    >
                      Discard draft
                    </button>
                    <button type="button" onClick={() => setDiscardAsked(false)} className="font-semibold hover:underline">
                      Keep editing
                    </button>
                  </span>
                ) : (
                  <button
                    type="button"
                    data-testid="edit-discard-draft"
                    onClick={() => setDiscardAsked(true)}
                    className="mt-1 font-semibold text-violet-700 hover:underline dark:text-violet-300"
                  >
                    Discard local changes
                  </button>
                )
              ) : null}
            </div>
            <p data-testid="stream-lifecycle-saved">
              <span className="font-semibold text-slate-800 dark:text-slate-200">Saved</span>
              <span className="mt-0.5 block break-words" title={savedRevisionToken ? `Revision ${savedRevisionToken}` : undefined}>
                {savedLifecycleLabel}
              </span>
            </p>
            <p data-testid="stream-lifecycle-runtime">
              <span className="font-semibold text-slate-800 dark:text-slate-200">Runtime</span>
              <span className="mt-0.5 block">{runtimeLifecycleLabel}</span>
            </p>
          </div>
          <p className="max-w-2xl text-sm text-slate-600 dark:text-gdc-muted" data-testid="wizard-stage-purpose">
            {stagePurpose}
          </p>
          <p className="text-xs text-slate-500 dark:text-gdc-muted">
            {canMutateWorkspace
              ? `Editing ${state.stream.name} · changes auto-save only to this browser; Save now writes platform configuration only while the Stream is stopped; saving does not start or restart the Stream`
              : `Viewing ${state.stream.name} · read-only`}
          </p>
        </div>
      </div>

      {canRuntimeControl && !isStreamSchedulerActive(runtimeStatus) && startBlockedReason ? (
        <div
          role="status"
          data-testid="edit-start-blocked-notice"
          className="flex flex-wrap items-center gap-3 rounded-lg border border-amber-300/80 bg-amber-50 px-3 py-2 text-sm text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-100"
        >
          <span className="min-w-0 flex-1">{startBlockedReason}</span>
          {canMutateWorkspace && !isSaving ? (
            <button
              type="button"
              data-testid="edit-start-blocked-save"
              onClick={() => void handleSave({ manual: true })}
              className="inline-flex h-8 items-center rounded-md border border-amber-400/80 bg-white px-3 text-[12px] font-semibold text-amber-900 hover:bg-amber-100 dark:border-amber-500/50 dark:bg-transparent dark:text-amber-100"
            >
              Save now
            </button>
          ) : null}
          {canMutateWorkspace && !isSaving && dataProtectionFailureShown && dataProtectionHasDraftChanges ? (
            <button
              type="button"
              data-testid="edit-discard-data-protection"
              onClick={discardDataProtectionChanges}
              className="inline-flex h-8 items-center rounded-md border border-amber-400/80 bg-white px-3 text-[12px] font-semibold text-amber-900 hover:bg-amber-100 dark:border-amber-500/50 dark:bg-transparent dark:text-amber-100"
            >
              Discard Data Protection changes
            </button>
          ) : null}
          {canMutateWorkspace && !isSaving && saveError ? (
            <button
              type="button"
              data-testid="edit-discard-local-changes"
              onClick={() => void discardAllLocalChanges()}
              className="inline-flex h-8 items-center rounded-md border border-amber-400/80 bg-white px-3 text-[12px] font-semibold text-amber-900 hover:bg-amber-100 dark:border-amber-500/50 dark:bg-transparent dark:text-amber-100"
            >
              Discard local changes
            </button>
          ) : null}
        </div>
      ) : null}

      {backendStreamId != null ? (
        <StreamConfigurationRevisions
          streamId={backendStreamId}
          runtimeStatus={runtimeStatus}
          canRestore={caps.admin_config_snapshot_apply === true}
          restoreBlocked={runtimeVerificationBlocked}
          onRestored={reloadAfterRevisionRestore}
        />
      ) : null}

      {saveError ? (
        <p className="rounded-md border border-red-200/80 bg-red-500/[0.06] p-3 text-[12px] font-medium text-red-700 dark:border-red-500/40 dark:text-red-300">
          {saveError}
        </p>
      ) : null}
      {exitNavigationBlocked && runtimeVerificationBlocked ? (
        <p
          role="status"
          data-testid="edit-navigation-notice"
          className="rounded-lg border border-amber-300/80 bg-amber-50 px-3 py-2 text-sm text-amber-900 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-100"
        >
          {saveError
            ? 'The last save failed. Correct the error and choose Save now before leaving this Stream.'
            : isSaving
              ? 'Your changes are still saving. Leave after Changes saved appears.'
              : 'This Stream has unsaved changes. Choose Save now below, then leave after Changes saved appears.'}
        </p>
      ) : null}
      {controlMessage ? <p className="text-[11px] font-medium text-slate-600 dark:text-gdc-mutedStrong">{controlMessage}</p> : null}
      {runOnceNotice ? (
        <div
          className={cn(
            'rounded-md border px-3 py-2 text-[11px]',
            runOnceNotice.variant === 'success'
              ? 'border-emerald-300/70 bg-emerald-500/[0.06] text-emerald-950 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-100'
              : 'border-red-300/70 bg-red-500/[0.06] text-red-950 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-100',
          )}
        >
          {runOnceNotice.lines.map((line) => (
            <p key={line}>{line}</p>
          ))}
        </div>
      ) : null}

      <WizardStepper
        wizardSteps={wizardSteps}
        stepIndex={stepIndex}
        setStepIndex={setStepIndex}
        completion={completion}
        state={state}
        reachability={{ editMode: true }}
      />

      <div>
        <ReadonlyInspectionFrame readOnly={!canMutateWorkspace}>
        {currentStepKey === 'connect' ? (
          <>
            <StepConnect
              state={state}
              connectorReadonly
              onConnectorChange={updateConnector}
              onStreamChange={updateStreamConfig}
            />
            {Number.isSafeInteger(Number(streamId)) && Number(streamId) > 0 ? (
              <StreamDeduplicationCard
                streamId={Number(streamId)}
                running={runtimeStatus === 'RUNNING'}
                readOnly={!canMutateWorkspace}
                pushIngest={pushSource}
                onSaved={async () => {
                  // The save bumped the stream revision; keep this draft saveable (BFS F-201).
                  // Read past the catalog cache, or a second save within its TTL adopts a stale
                  // token (BFS F-301).
                  const found = await fetchStreamByIdFresh(Number(streamId))
                  adoptServerStreamRevision(found?.updated_at)
                }}
              />
            ) : null}
          </>
        ) : null}
        {currentStepKey === 'sample' ? (
          <StepSample
            state={state}
            onApiTestChange={updateApiTest}
            onStreamPatch={patchStream}
            onSetEventArrayPath={setEventArrayPath}
            onSetEventRootPath={setEventRootPath}
            onSetCheckpoint={setCheckpoint}
            onLoadOperationalSample={loadOperationalSample}
            activeOperationalSampleId={operationalSampleId}
          />
        ) : null}
        {currentStepKey === 'route_processing' ? (
          <StepRouteProcessing
            state={state}
            onChangeMapping={setMapping}
            onChangeMappingMode={setMappingMode}
            onChangeFullEventJsonata={setFullEventJsonata}
            onChangeFullEventRegexConfigJson={setFullEventRegexConfigJson}
            onChangeTransformRules={setTransformRules}
            onChangeEnrichment={setEnrichment}
            onEnableEnrichment={enableEnrichment}
            onChangeEnrichmentOverridePolicy={setEnrichmentOverridePolicy}
            onChangeUnmappedFieldsPolicy={setUnmappedFieldsPolicy}
            onChangeDataProtection={setDataProtection}
            onChangeDestinations={setDestinations}
            dataProtectionDrawerOpen={dataProtectionDrawerOpen}
            onDataProtectionDrawerOpenChange={setDataProtectionDrawerOpen}
          />
        ) : null}
        </ReadonlyInspectionFrame>
        {currentStepKey === 'destinations' ? (
          <div className="space-y-6" data-testid="edit-stream-destinations">
            <ReadonlyInspectionFrame readOnly={!canMutateWorkspace}>
              <StepDelivery
                state={state}
                onChange={setDestinations}
                onOpenDestinationPrerequisite={confirmEditNavigation}
              />
            </ReadonlyInspectionFrame>
            {backendStreamId != null ? (
              <StreamEditDeliveryPanel
                streamId={backendStreamId}
                readOnly={!canMutateWorkspace}
                refreshVersion={deliveryProjectionRevision}
                onSaved={() => void refreshDestinationsFromApi()}
              />
            ) : null}
          </div>
        ) : null}
        {currentStepKey === 'deploy' ? (
          <StepDeploy
            state={state}
            isStarting={isStarting}
            canRuntimeControl={canRuntimeControl}
            onStart={() => void handleStart()}
            onNavigateToLegacySubstep={navigateToLegacySubstep}
            runtimeVerificationBlocked={runtimeVerificationBlocked}
            existingStreamSchedulerActive={isStreamSchedulerActive(runtimeStatus)}
            sharedRunOnce={{
              busy: runOnceBusy,
              proof: editDeliveryProof,
              error: editRunOnceError,
              onRunOnce: () => void executeRunOnce(),
            }}
          />
        ) : null}
      </div>

      <nav
        className="sticky bottom-0 z-20 mt-2 flex flex-wrap items-center justify-between gap-2 border-t border-slate-200/80 bg-white/95 py-3 backdrop-blur-sm dark:border-gdc-border dark:bg-gdc-section"
        aria-label="Edit stream navigation"
        data-testid="wizard-action-bar"
      >
        <button
          type="button"
          onClick={() => setStepIndex((idx) => Math.max(0, idx - 1))}
          disabled={stepIndex === 0}
          className="inline-flex h-9 items-center gap-1 rounded-lg border border-slate-200/90 bg-white px-3 text-sm font-semibold text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-200"
        >
          <ChevronLeft className="h-3.5 w-3.5" aria-hidden />
          Back
        </button>
        <div className="flex flex-wrap items-center justify-end gap-2">
          {canMutateWorkspace ? (
            <button
              type="button"
              onClick={() => void handleSave({ manual: true })}
              disabled={isSaving || !runtimeAllowsPlatformSave}
              title={
                runtimeAllowsPlatformSave
                  ? 'Save the current local draft to platform configuration without starting the Stream.'
                  : 'Stop the Stream before saving platform configuration. Local draft changes stay in this browser.'
              }
              className="inline-flex h-9 items-center rounded-lg border border-slate-200/90 bg-white px-3 text-sm font-semibold text-slate-700 shadow-sm hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-200"
              data-testid="wizard-save-now"
            >
              {isSaving ? 'Saving…' : 'Save now'}
            </button>
          ) : null}
          {canMutateWorkspace && canRuntimeControl ? (
            <button
              type="button"
              onClick={() => void handleApplyAndStart()}
              disabled={isSaving || isStarting || !runtimeAllowsPlatformSave}
              title={
                runtimeAllowsPlatformSave
                  ? 'Save pending configuration, then start the Stream with the saved configuration.'
                  : 'Stop the Stream before applying a new saved configuration.'
              }
              className="inline-flex h-9 items-center rounded-lg bg-gdc-primary px-3 text-sm font-semibold text-white hover:bg-violet-700 disabled:cursor-not-allowed disabled:opacity-60"
              data-testid="wizard-apply-and-start"
            >
              {isStarting ? 'Starting…' : 'Apply & start'}
            </button>
          ) : null}
          {stepIndex < wizardSteps.length - 1 ? (
            <button
              type="button"
              onClick={() => setStepIndex((idx) => Math.min(wizardSteps.length - 1, idx + 1))}
              className="inline-flex h-9 items-center gap-1 rounded-lg bg-gdc-primary px-4 text-sm font-semibold text-white hover:bg-violet-700"
              data-testid="wizard-next"
            >
              {nextLabel ?? 'Next'}
              <ChevronRight className="h-3.5 w-3.5" aria-hidden />
            </button>
          ) : embedded ? (
            <button
              type="button"
              onClick={() => {
                if (confirmEditNavigation()) onClose?.()
              }}
              className="inline-flex h-9 items-center gap-1 rounded-lg bg-gdc-primary px-4 text-sm font-semibold text-white hover:bg-violet-700"
              data-testid="wizard-close-embedded"
            >
              Done
              <ChevronRight className="h-3.5 w-3.5" aria-hidden />
            </button>
          ) : (
            <Link
              to={streamRuntimePath(streamId)}
              onClick={(event) => {
                if (!confirmEditNavigation()) event.preventDefault()
              }}
              className="inline-flex h-9 items-center gap-1 rounded-lg bg-gdc-primary px-4 text-sm font-semibold text-white hover:bg-violet-700"
              data-testid="wizard-open-monitoring"
            >
              Open monitoring
              <ChevronRight className="h-3.5 w-3.5" aria-hidden />
            </Link>
          )}
        </div>
      </nav>
      {streamDeleteOpen && state ? (
        <StreamDeleteConfirmDialog
          streamId={streamId}
          connectorName={state.connector.connectorName}
          streamName={persistedStreamName}
          confirmValue={streamDeleteConfirm}
          onConfirmValueChange={setStreamDeleteConfirm}
          busy={streamDeleteBusy}
          error={streamDeleteError}
          running={isStreamSchedulerActive(runtimeStatus)}
          runtimeBlockReason={streamDeleteBlockReason}
          impact={streamDeleteImpact}
          onOpenChange={(open) => {
            if (!open && !streamDeleteBusy) {
              setStreamDeleteOpen(false)
              setStreamDeleteConfirm('')
              setStreamDeleteError(null)
            }
          }}
          onConfirm={() => void executeStreamDelete()}
        />
      ) : null}
    </div>
  )
}
