import { databaseCheckpointIssue } from './wizard-database-sample'
import { incrementalRequestTestWarning } from './wizard-incremental-request'
import { countDuplicateEnrichmentKeys } from './wizard-review-preview'
import {
  buildDataProtectionPersistPreview,
  protectionActionNeedsFieldRule,
} from './wizard-data-protection-persist'
import {
  evaluateSyncPositionBinding,
  wizardApiTestReady,
  wizardCheckpointConfirmed,
  wizardDestinationGateReady,
  wizardRateLimitBlockReason,
  wizardRecordPathConfirmed,
  wizardSourceRequiresHttpRecordSelection,
} from './wizard-step-gates'
import {
  computeLegacySubstepCompletion,
  computeReviewGateTerms,
  wizardDataProtectionIntentReady,
  wizardMappingContentReady,
  type RouteProcessingStatus,
  type WizardLegacySubstepKey,
  type WizardRouteDraft,
  type WizardState,
} from './wizard-state'
import {
  accumulateRouteProcessingProjectedCounts,
  formatProjectedCountLine,
  projectRouteProcessingStatusFromDeployIntent,
  type DeployIntentPersistKind,
  type RouteProcessingConcernProjection,
  type RouteProcessingProjectedCounts,
} from './wizard-deploy-projection'
import { WIZARD_LABEL } from '../../../lib/operator-vocabulary'
import { isDestinationConnectivityVerified } from '../../../utils/destination-connectivity-health'
import {
  ROUTE_PROCESSING_CONCERN_LABEL,
  type RouteProcessingConcernKey,
  type RouteProcessingDeployMode,
} from '../route-processing/route-processing-labels'
import {
  getUnionSchemaSampleStatus,
  resolveUnionSchemaSampleCount,
} from '../../../utils/unionSchemaSamplePolicy'

export type { RouteProcessingDeployMode }
export type RouteProcessingConcern = RouteProcessingConcernKey
export { ROUTE_PROCESSING_CONCERN_LABEL }

export type DeployChecklistTone = 'ok' | 'warn' | 'err'

export type DeployReadinessStatus = 'ready' | 'ready_with_warnings' | 'needs_attention'

export type DeployChecklistCategoryKey =
  | 'connection'
  | 'data'
  | 'records'
  | 'transform'
  | 'protection'
  | 'route_processing'
  | 'delivery'

export type DeployChecklistCategory = {
  key: DeployChecklistCategoryKey
  label: string
  tone: DeployChecklistTone
  summary: string
  detail?: string
  stepKey: WizardLegacySubstepKey
}

export type DeployConnectivityInfo = {
  ok: boolean
  failed: boolean
  unknown: boolean
  udpReceiptUnconfirmed?: boolean
}

export type DeployReadinessSnapshot = {
  status: DeployReadinessStatus
  statusLabel: 'READY' | 'READY WITH WARNINGS' | 'NEEDS ATTENTION'
  canCreate: boolean
  categories: DeployChecklistCategory[]
}

type DeployGateBlocker = {
  category: DeployChecklistCategoryKey
  message: string
}

/**
 * The wizard gate (`computeReviewGateTerms`) is stricter than any single checklist row. Name each failed
 * gate term and the checklist row it belongs to, so Create & Start Stream is never disabled without a
 * red item that says why (F-009).
 */
function reviewGateBlockers(state: WizardState): DeployGateBlocker[] {
  const terms = computeReviewGateTerms(state)
  const blockers: DeployGateBlocker[] = []
  if (!terms.connectorReady) {
    blockers.push({ category: 'connection', message: 'Save the Connector and its Source before creating the stream.' })
  }
  if (!terms.streamReady) {
    blockers.push({ category: 'connection', message: 'Stream name and request settings are incomplete.' })
  }
  if (!terms.apiTestRan) {
    blockers.push({ category: 'data', message: 'Run a successful sample test for the current settings.' })
  }
  if (!terms.recordsGateReady || !terms.previewReady) {
    const binding = evaluateSyncPositionBinding(state)
    blockers.push({
      category: 'records',
      message:
        binding.status === 'unbound' || binding.status === 'unsupported'
          ? binding.reason
          : 'Confirm the record path and sync position against the latest sample (re-select them if the sample was refreshed).',
    })
  }
  if (!terms.mappingReady) {
    blockers.push({ category: 'transform', message: 'Add at least one output field or transform expression.' })
  }
  if (!terms.destinationsReady) {
    blockers.push({
      category: 'delivery',
      message:
        wizardRateLimitBlockReason(state) ??
        'Every enabled delivery path needs a valid destination, and at least one must be enabled.',
    })
  }
  if (!terms.dataProtectionReady) {
    blockers.push({
      category: 'protection',
      message: 'A protection row has a field path that does not start with "$.". Fix or remove it.',
    })
  }
  return blockers
}

export const DEPLOY_STATUS_LABEL: Record<DeployReadinessStatus, DeployReadinessSnapshot['statusLabel']> = {
  ready: 'READY',
  ready_with_warnings: 'READY WITH WARNINGS',
  needs_attention: 'NEEDS ATTENTION',
}

export type RouteProcessingSummary = {
  enabledRoutes: number
  totalRoutes: number
  transformLabel: string
  protectionLabel: string
  overrideRouteCount: number
  /** @deprecated Use projectedCounts — kept for checklist compatibility */
  overrideCounts: {
    transform: number
    protection: number
    classification: number
    policy: number
  }
  projectedCounts: RouteProcessingProjectedCounts
}

export function computeRouteProcessingProjectedCounts(
  state: Pick<WizardState, 'destinations' | 'dataProtection'>,
): RouteProcessingProjectedCounts {
  return accumulateRouteProcessingProjectedCounts(state.destinations.routeDrafts, state.dataProtection)
}

/** @deprecated Use computeRouteProcessingProjectedCounts — counts Overridden + Mixed together */
export function computeRouteProcessingOverrideCounts(
  state: Pick<WizardState, 'destinations' | 'dataProtection'>,
): RouteProcessingSummary['overrideCounts'] {
  const projected = computeRouteProcessingProjectedCounts(state)
  return {
    transform: projected.transform.override + projected.transform.mixed,
    protection: projected.protection.override + projected.protection.mixed,
    classification: projected.classification.override + projected.classification.mixed,
    policy: projected.policy.override + projected.policy.mixed,
  }
}

export function buildRouteProcessingSummary(
  state: Pick<WizardState, 'destinations' | 'dataProtection'>,
): RouteProcessingSummary {
  const routeDrafts = state.destinations.routeDrafts
  const projectedCounts = computeRouteProcessingProjectedCounts(state)
  const overrideCounts = computeRouteProcessingOverrideCounts(state)
  let overrideRouteCount = 0
  for (const draft of routeDrafts) {
    const projection = projectRouteProcessingStatusFromDeployIntent(draft, state.dataProtection)
    const hasOverride = Object.values(projection.statuses).some((s) => s !== 'Inherited')
    if (hasOverride) overrideRouteCount += 1
  }
  const sharedDefault = 'Shared default'
  return {
    enabledRoutes: routeDrafts.filter((r) => r.enabled).length,
    totalRoutes: routeDrafts.length,
    transformLabel:
      projectedCounts.transform.override + projectedCounts.transform.mixed > 0
        ? formatProjectedCountLine(projectedCounts.transform)
        : sharedDefault,
    protectionLabel:
      projectedCounts.protection.override + projectedCounts.protection.mixed > 0
        ? formatProjectedCountLine(projectedCounts.protection)
        : sharedDefault,
    overrideRouteCount,
    overrideCounts,
    projectedCounts,
  }
}

export function formatRouteProcessingSummaryLine(summary: RouteProcessingSummary): string {
  return `${summary.enabledRoutes} enabled / ${summary.totalRoutes} total`
}

export type RouteDeployReadinessStatus = 'ready' | 'warning' | 'error'

export type RouteDeployHealth = {
  routeKey: string
  label: string
  enabled: boolean
  status: RouteDeployReadinessStatus
  statusLabel: 'Ready' | 'Warning' | 'Needs Attention'
  processing: Record<RouteProcessingConcern, RouteProcessingStatus>
  projectedConcerns: Record<RouteProcessingConcern, RouteProcessingConcernProjection>
  overrideConcerns: RouteProcessingConcern[]
  intentOnlyConcerns: RouteProcessingConcern[]
  warningReasons: string[]
  errorReasons: string[]
}

export type RouteProjectedConcernSummary = {
  concern: RouteProcessingConcern
  status: RouteProcessingStatus
  persistKind: DeployIntentPersistKind
}

export type RouteOverrideDeploySummary = {
  routeKey: string
  label: string
  concerns: RouteProjectedConcernSummary[]
}

export type SharedProcessingDeploySummary = {
  concerns: RouteProcessingConcern[]
  appliedToRouteCount: number
}

export type RouteDeployReadinessSnapshot = {
  totalRoutes: number
  routes: RouteDeployHealth[]
  readyCount: number
  warningCount: number
  errorCount: number
  overrideRoutes: RouteOverrideDeploySummary[]
  sharedProcessing: SharedProcessingDeploySummary
}

export type RouteDeployDestinationMeta = {
  id: number
  name?: string | null
  destination_type?: string | null
  last_connectivity_test_success?: boolean | null
  last_connectivity_test_at?: string | null
}

const ROUTE_DEPLOY_STATUS_LABEL: Record<RouteDeployReadinessStatus, RouteDeployHealth['statusLabel']> = {
  ready: 'Ready',
  warning: 'Warning',
  error: 'Needs Attention',
}

/** @deprecated Deploy Health Cards use full RouteProcessingStatus — Mixed is no longer collapsed. */
export function routeProcessingStatusToDeployMode(status: RouteProcessingStatus): RouteProcessingDeployMode {
  return status === 'Inherited' ? 'shared' : 'override'
}

export function routeOverrideConcernsFromProjection(
  projection: ReturnType<typeof projectRouteProcessingStatusFromDeployIntent>,
): RouteProcessingConcern[] {
  const concerns: RouteProcessingConcern[] = []
  if (projection.statuses.transform !== 'Inherited') concerns.push('transform')
  if (projection.statuses.protection !== 'Inherited') concerns.push('protection')
  if (projection.statuses.classification !== 'Inherited') concerns.push('classification')
  if (projection.statuses.policy !== 'Inherited') concerns.push('policy')
  return concerns
}

export function routeIntentOnlyConcernsFromProjection(
  projection: ReturnType<typeof projectRouteProcessingStatusFromDeployIntent>,
): RouteProcessingConcern[] {
  return (['transform', 'protection', 'classification', 'policy'] as const).filter(
    (key) => projection.concerns[key].persistKind === 'intent_only',
  )
}

function evaluateRouteDeployHealth(
  route: WizardRouteDraft,
  label: string,
  destination: RouteDeployDestinationMeta | undefined,
  dataProtection: WizardState['dataProtection'],
): RouteDeployHealth {
  const projection = projectRouteProcessingStatusFromDeployIntent(route, dataProtection)
  const intentOnlyConcerns = routeIntentOnlyConcernsFromProjection(projection)
  const errorReasons: string[] = []
  const warningReasons: string[] = []

  const missingDestination = !route.destinationId || route.destinationId <= 0
  if (route.enabled && missingDestination) {
    errorReasons.push('No destination configured')
  } else if (missingDestination) {
    warningReasons.push('No destination configured')
  } else if (!destination) {
    if (route.enabled) errorReasons.push('Destination not found')
    else warningReasons.push('Destination not found')
  }

  if (route.enabled && errorReasons.length === 0 && destination) {
    if (destination.last_connectivity_test_success === false) {
      errorReasons.push('Connectivity test failed')
    } else if (!isDestinationConnectivityVerified(destination)) {
      warningReasons.push(destination.destination_type === 'SYSLOG_UDP' && destination.last_connectivity_test_success === true
        ? 'UDP sent — receipt unconfirmed' : 'Connectivity not verified')
    }
  }

  let status: RouteDeployReadinessStatus
  if (errorReasons.length > 0) {
    status = 'error'
  } else if (warningReasons.length > 0) {
    status = 'warning'
  } else {
    status = 'ready'
  }

  return {
    routeKey: route.key,
    label,
    enabled: route.enabled,
    status,
    statusLabel: ROUTE_DEPLOY_STATUS_LABEL[status],
    processing: { ...projection.statuses },
    projectedConcerns: { ...projection.concerns },
    overrideConcerns: routeOverrideConcernsFromProjection(projection),
    intentOnlyConcerns,
    warningReasons,
    errorReasons,
  }
}

export function buildSharedProcessingDeploySummary(
  _state: Pick<WizardState, 'mapping' | 'transformRules' | 'mappingMode' | 'fullEventJsonataExpression' | 'fullEventRegexConfigJson' | 'dataProtection'>,
  totalRoutes: number,
): SharedProcessingDeploySummary {
  const concerns: RouteProcessingConcern[] = ['transform', 'protection', 'classification', 'policy']
  return {
    concerns,
    appliedToRouteCount: totalRoutes,
  }
}

export function computeRouteDeployReadiness(
  state: WizardState,
  destinations: RouteDeployDestinationMeta[] = [],
): RouteDeployReadinessSnapshot {
  const routeDrafts = state.destinations.routeDrafts
  const destById = new Map(destinations.map((d) => [d.id, d]))

  const routes = routeDrafts.map((route) => {
    const destination = destById.get(route.destinationId)
    const label = destination?.name?.trim() || `Destination #${route.destinationId}`
    return evaluateRouteDeployHealth(route, label, destination, state.dataProtection)
  })

  const overrideRoutes: RouteOverrideDeploySummary[] = routes
    .filter((route) => route.overrideConcerns.length > 0)
    .map((route) => ({
      routeKey: route.routeKey,
      label: route.label,
      concerns: route.overrideConcerns.map((concern) => ({
        concern,
        status: route.processing[concern],
        persistKind: route.projectedConcerns[concern].persistKind,
      })),
    }))

  return {
    totalRoutes: routeDrafts.length,
    routes,
    readyCount: routes.filter((route) => route.status === 'ready').length,
    warningCount: routes.filter((route) => route.status === 'warning').length,
    errorCount: routes.filter((route) => route.status === 'error').length,
    overrideRoutes,
    sharedProcessing: buildSharedProcessingDeploySummary(state, routeDrafts.length),
  }
}

/**
 * Routes that carry their own protection rules: a Route Protection override with at least one
 * ready intent, saved Route rules kept as passthrough on edit, or an enabled per-Route
 * governance protection override.
 */
export function countRoutesWithProtectionRules(state: Pick<WizardState, 'destinations' | 'dataProtection'>): number {
  return state.destinations.routeDrafts.filter((route) => {
    if (route.governanceLoad?.protection === 'passthrough') return true
    const routeIntents =
      route.inherit?.protection === false ? route.overrides?.protection?.intents ?? [] : []
    if (routeIntents.some(wizardDataProtectionIntentReady)) return true
    return state.dataProtection.routeOverrides.some(
      (override) => override.enabled && override.routeDraftKey === route.key,
    )
  }).length
}

function formatRouteProtectionCount(count: number): string {
  return `Route protection rules on ${count} route${count === 1 ? '' : 's'}`
}

function categoryTone(ok: boolean, warn: boolean): DeployChecklistTone {
  if (ok) return 'ok'
  if (warn) return 'warn'
  return 'err'
}

export function computeDeployReadiness(
  state: WizardState,
  connectivity: DeployConnectivityInfo = { ok: true, failed: false, unknown: false },
): DeployReadinessSnapshot {
  const completion = computeLegacySubstepCompletion(state)
  const reviewReady = completion.review === 'in_progress'

  const previewErr = state.apiTest.analysis?.previewError
  const httpRecordSelection = wizardSourceRequiresHttpRecordSelection(state)
  const isDatabase = state.connector.sourceType === 'DATABASE_QUERY'
  const dbIssue = isDatabase ? databaseCheckpointIssue(state) : null
  const eventPathOk = isDatabase ? wizardApiTestReady(state) && !previewErr : !httpRecordSelection || (wizardRecordPathConfirmed(state) && !previewErr)
  const syncPositionOk = isDatabase ? dbIssue == null : !httpRecordSelection || wizardCheckpointConfirmed(state)

  const mappedCount = state.mapping.filter((m) => m.outputField.trim() && m.sourceJsonPath.trim()).length
  const mappingReady =
    wizardMappingContentReady(state) ||
    state.transformRules.some((r) => r.outputField.trim()) ||
    (!httpRecordSelection && !isDatabase && state.unmappedFieldsPolicy === 'pass_through')
  const enrichmentDupes = countDuplicateEnrichmentKeys(state.enrichment)
  const enrichmentValid =
    state.enrichment.length === 0 || state.enrichment.every((e) => e.fieldName.trim().length > 0)
  const enrichmentOk = enrichmentValid && enrichmentDupes === 0

  const checkpointOk = syncPositionOk

  const incrementalTestWarn = incrementalRequestTestWarning({
    pattern: state.stream.incrementalRequestPattern,
    draft: state.stream.incrementalRequestDraft,
    checkpointSourcePath: state.stream.checkpointSourcePath,
    eventArrayPath: state.stream.eventArrayPath,
    lastSuccessSignature: state.stream.incrementalRequestTestSignature,
    lastSuccessAt: state.stream.incrementalRequestTestedAt,
  })

  const routeDrafts = state.destinations.routeDrafts
  const enabledRoutes = routeDrafts.filter((r) => r.enabled).length

  const connectionOk =
    completion.connector === 'complete' && completion.stream === 'complete' && completion.api_test === 'complete'
  const connectionWarn =
    !connectionOk &&
    completion.connector !== 'incomplete' &&
    completion.stream !== 'incomplete' &&
    completion.api_test !== 'complete'
  const dataOk = wizardApiTestReady(state)
  const sampleCount = resolveUnionSchemaSampleCount(state.apiTest)
  const samplePolicy = getUnionSchemaSampleStatus(sampleCount)
  const samplePolicyWarn = dataOk && state.apiTest.unionSchema != null && samplePolicy.status !== 'ready'
  const dataWarn = (state.apiTest.status === 'success' && !state.apiTest.ok) || samplePolicyWarn

  const recordsBlocked = !eventPathOk || !checkpointOk
  const recordsOk = !recordsBlocked && incrementalTestWarn.level !== 'warning'
  const recordsWarn =
    !recordsBlocked &&
    (incrementalTestWarn.level === 'warning' ||
      Boolean(previewErr && previewErr.length > 0 && eventPathOk))

  const transformOk = mappingReady && enrichmentOk
  const transformSampleWarn = dataOk && samplePolicy.status !== 'ready'
  const transformWarn = (mappingReady && (!enrichmentOk || enrichmentDupes > 0)) || transformSampleWarn

  const deliveryOk = wizardDestinationGateReady(state) && connectivity.ok
  const deliveryWarn =
    wizardDestinationGateReady(state) && connectivity.unknown && !connectivity.failed

  const validProtectionIntents = state.dataProtection.intents.filter(wizardDataProtectionIntentReady)
  const incompleteProtectionRows = state.dataProtection.intents.some(
    (intent) => intent.detectedField.trim().length > 0 && !wizardDataProtectionIntentReady(intent),
  )
  const protectionPreview = buildDataProtectionPersistPreview(state.dataProtection)
  const routeProtectionRouteCount = countRoutesWithProtectionRules(state)
  // A half-filled row (text that is not a "$." path) is red even when it is the only row; blank rows
  // are ignored (see wizardDataProtectionStepComplete).
  const protectionOk =
    !incompleteProtectionRows &&
    (validProtectionIntents.length === 0 || !protectionPreview.enforcementIncomplete)
  const protectionWarn =
    !protectionOk &&
    !incompleteProtectionRows &&
    (protectionPreview.enforcementIncomplete || protectionPreview.warnings.length > 0)

  const routeProcessingSummary = buildRouteProcessingSummary(state)
  const routeProcessingOk = wizardDestinationGateReady(state) && transformOk && protectionOk
  const routeProcessingWarn =
    wizardDestinationGateReady(state) &&
    !routeProcessingOk &&
    (transformWarn || protectionWarn || routeProcessingSummary.totalRoutes === 0)
  const routeProcessingTone = categoryTone(routeProcessingOk, routeProcessingWarn)

  const connectionTone = categoryTone(
    connectionOk,
    connectionWarn,
  )

  // Webhook Receiver is a push source: nothing is connected or fetched during setup, so the checklist
  // must not claim a tested connection or a fetched sample (F-123).
  const isWebhookSource = state.connector.sourceType === 'WEBHOOK_RECEIVER'
  const webhookNoSample = isWebhookSource && dataOk && state.apiTest.eventCount === 0
  const dataTone = !dataOk ? categoryTone(dataOk, dataWarn) : samplePolicyWarn || webhookNoSample ? 'warn' : 'ok'

  const recordsTone = categoryTone(recordsOk, recordsWarn)

  const transformTone = categoryTone(transformOk && !transformSampleWarn, transformWarn)

  const protectionTone = categoryTone(protectionOk, protectionWarn)

  const deliveryTone = categoryTone(deliveryOk, deliveryWarn)

  const categories: DeployChecklistCategory[] = [
    {
      key: 'connection',
      label: 'Connection',
      tone: connectionTone,
      summary: connectionOk
        ? isWebhookSource
          ? 'Receiver saved \u2014 a push source has no connection to test until a producer sends events'
          : WIZARD_LABEL.connectorConfigured
        : connectionWarn
          ? 'Source connection configured — run Test Connection'
          : 'Complete source connection, request, and connection test',
      stepKey: 'connector',
    },
    {
      key: 'data',
      label: 'Data',
      tone: dataTone,
      summary: dataOk
        ? isWebhookSource
          ? webhookNoSample
            ? 'No sample payload \u2014 nothing was fetched or tested; the receiver waits for a producer'
            : `Sample payload validated locally (${state.apiTest.eventCount} record${state.apiTest.eventCount === 1 ? '' : 's'}) \u2014 no live event received yet`
          : samplePolicy.status === 'needs_attention'
          ? 'Sample fetched — Union Schema needs attention'
          : samplePolicy.status === 'warning'
            ? 'Sample fetched — more events recommended'
            : 'Sample data fetched successfully'
        : dataWarn
          ? 'Sample returned — review response status'
          : 'Run a successful sample fetch',
      detail: webhookNoSample
        ? 'Paste a sample payload on Run Test to check the Event array path, Event root and mapping before live traffic.'
        : samplePolicyWarn
        ? samplePolicy.message ?? undefined
        : dataWarn && !dataOk
          ? state.apiTest.errorMessage ?? undefined
          : undefined,
      stepKey: 'api_test',
    },
    {
      key: 'records',
      label: 'Records',
      tone: recordsTone,
      summary: recordsOk
        ? isDatabase ? 'SQL rows and runtime checkpoint configuration confirmed' : 'Record path and sync position confirmed'
        : recordsWarn
          ? 'Record selection needs review'
          : isDatabase ? 'Review SQL rows and checkpoint configuration' : 'Confirm record path and sync position',
      detail:
        dbIssue ?? (incrementalTestWarn.level === 'warning'
          ? incrementalTestWarn.message
          : previewErr && previewErr.length > 0
            ? previewErr
            : undefined),
      stepKey: 'preview',
    },
    {
      key: 'transform',
      label: 'Transform',
      tone: transformTone,
      summary: transformOk
        ? `${mappedCount > 0 ? mappedCount : 'Full-event'} output field${mappedCount === 1 ? '' : 's'} ready`
        : transformWarn
          ? 'Transform rules need attention'
          : 'Add at least one output field or transform expression',
      detail:
        transformSampleWarn && samplePolicy.message
          ? samplePolicy.message
          : enrichmentDupes > 0
            ? 'Duplicate output field names in transform rules'
            : undefined,
      stepKey: 'mapping',
    },
    {
      key: 'protection',
      label: 'Data Protection',
      tone: protectionTone,
      summary: incompleteProtectionRows
        ? 'Complete detected field paths for all protection rows'
        : validProtectionIntents.length === 0
          ? routeProtectionRouteCount > 0
            ? `No shared intent · ${formatRouteProtectionCount(routeProtectionRouteCount)}`
            : 'No data protection intent configured'
          : `${validProtectionIntents.length} field intent${validProtectionIntents.length === 1 ? '' : 's'} — policy, classification, and protection rules deploy together${
              routeProtectionRouteCount > 0 ? ` · ${formatRouteProtectionCount(routeProtectionRouteCount)}` : ''
            }`,
      detail:
        incompleteProtectionRows
          ? 'Each protection row needs a JSONPath starting with $.'
          : protectionPreview.warnings[0] ??
            (validProtectionIntents.some((intent) => protectionActionNeedsFieldRule(intent.protectionAction))
              ? 'Field paths resolve against the final runtime event at deploy.'
              : undefined),
      stepKey: 'data_protection',
    },
    {
      key: 'route_processing',
      label: 'Route Processing',
      tone: routeProcessingTone,
      summary: routeProcessingOk
        ? `${routeProcessingSummary.enabledRoutes} enabled route${routeProcessingSummary.enabledRoutes === 1 ? '' : 's'} · ${routeProcessingSummary.totalRoutes} total · Transform: ${routeProcessingSummary.transformLabel} · Protection: ${routeProcessingSummary.protectionLabel}`
        : routeProcessingWarn
          ? 'Route processing needs attention — review transform, protection, or enabled routes'
          : 'Add at least one enabled delivery path and configure stream transform',
      detail:
        routeProcessingSummary.enabledRoutes === 0 && routeProcessingSummary.totalRoutes > 0
          ? 'Enable at least one route before deploying.'
          : undefined,
      stepKey: 'mapping',
    },
    {
      key: 'delivery',
      label: 'Delivery',
      tone: deliveryTone,
      summary: deliveryOk
        ? `${enabledRoutes} enabled delivery path${enabledRoutes === 1 ? '' : 's'} · connectivity verified`
        : deliveryWarn
          ? `${WIZARD_LABEL.deliveryPaths} configured — verify connectivity or enable paths`
          : `Add at least one enabled ${WIZARD_LABEL.deliveryPath.toLowerCase()}`,
      detail: connectivity.failed
        ? 'One or more destinations reported a failed connectivity test.'
        : connectivity.unknown && routeDrafts.length > 0
          ? (connectivity.udpReceiptUnconfirmed
            ? 'UDP send does not confirm receiver receipt. Verify events at the receiver; test any other unverified destinations.'
            : 'Run Test from Destinations to verify connectivity.')
          : enabledRoutes === 0 && routeDrafts.length > 0
            ? `Enable at least one ${WIZARD_LABEL.deliveryPath.toLowerCase()} before deploying.`
            : undefined,
      stepKey: 'destinations',
    },
  ]

  // Turn every failed gate term into a red row. The row that already reports it keeps its own text.
  const gateBlockers = reviewReady ? [] : reviewGateBlockers(state)
  for (const blocker of gateBlockers) {
    const row = categories.find((c) => c.key === blocker.category)
    if (row && row.tone !== 'err') {
      row.tone = 'err'
      row.summary = blocker.message
      row.detail = undefined
    }
  }

  const hasError = categories.some((c) => c.tone === 'err')
  const hasWarn = categories.some((c) => c.tone === 'warn')
  const canCreate = reviewReady && !hasError

  let status: DeployReadinessStatus
  if (!canCreate) {
    status = 'needs_attention'
  } else if (hasWarn) {
    status = 'ready_with_warnings'
  } else {
    status = 'ready'
  }

  return {
    status,
    statusLabel: DEPLOY_STATUS_LABEL[status],
    canCreate,
    categories,
  }
}
