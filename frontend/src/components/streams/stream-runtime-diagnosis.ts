import type { StreamRuntimeStatus } from '../../api/streamRows'
import {
  connectorDetailPath,
  destinationDetailPath,
  logsPath,
  routeEditPath,
  streamEditPath,
  streamMappingPath,
  streamRuntimePath,
} from '../../config/nav-paths'
import type { OperationalIssue, StreamGovernanceSnapshot } from '../../lib/stream-governance-snapshot'

/**
 * `inactive` is the neutral tone for a stopped or paused stream: nothing is failing, nothing is running.
 * `unknown` means the area has not been observed or evaluated; it is never presented as Clear.
 */
export type DiagnosisTone = 'clear' | 'attention' | 'critical' | 'unknown' | 'not_applicable' | 'inactive'

export type DiagnosisCauseKey =
  | 'source'
  | 'mapping'
  | 'schema-drift'
  | 'protection'
  | 'destination'
  | 'checkpoint'

export type DiagnosisCause = {
  key: DiagnosisCauseKey
  label: string
  tone: DiagnosisTone
  detail: string
  /** Short chip text that replaces the generic tone label (for example "Not observed yet"). */
  statusLabel?: string
}

export type DiagnosisNextStep =
  | { id: string; label: string; kind: 'link'; href: string }
  | { id: string; label: string; kind: 'start' | 'run-once' | 'backfill' }

export type StreamDiagnosis = {
  whatHappened: string
  causes: DiagnosisCause[]
  nextSteps: DiagnosisNextStep[]
}

export type BuildStreamDiagnosisInput = {
  streamId: string
  displayStatus: StreamRuntimeStatus
  hasRuntimeEvidence: boolean
  governance: StreamGovernanceSnapshot | null
  issues: readonly OperationalIssue[]
  showCheckpointObservability: boolean
  checkpointLabel: string | null
  deliveryPctKnown: boolean
  deliveryPct: number
  /** Events processed in the metrics window; any positive value is mapping evidence. */
  events1h?: number | null
  /** True only when a successful run, fetch or events were observed in the metrics window. */
  sourceObserved?: boolean
  /** True when the checkpoint is behind successful delivery (mirrors backend should_flag_checkpoint_stale). */
  checkpointBehindDelivery?: boolean
  recentErrorMessage: string | null
  /** Exact current Run Now source failure. Overrides stale healthy-window projections until a newer run starts. */
  currentRunFailureMessage?: string | null
  /** Set when the newest run failed while it read or transformed the events (BFS F-2727). */
  transformFailureMessage?: string | null
  canMutateWorkspace: boolean
  canRuntimeControl: boolean
  canBackfill: boolean
  logsHref?: string | null
  /** Routes of this stream whose latest delivery evidence is a failure (F-146). */
  failingRoutes?: readonly FailingRoute[]
  /** Set when a failure policy paused the Stream (BFS F-1807). */
  pausedByFailurePolicy?: PausedByFailurePolicy | null
  /** Routes that their own failure policy turned off (BFS F-1806). */
  autoDisabledRoutes?: readonly FailingRoute[]
  /** Deliveries that failed in the last hour, also when later ones succeeded (BFS F-1801). */
  failedDeliveriesLastHour?: number | null
  /** The Connector holds the source address and sign-in, so a source failure is fixed there (BFS F-2746). */
  connector?: { id: number; name: string | null } | null
  /** Webhook posts refused in the last hour because of a wrong or missing secret (BFS F-2749). */
  rejectedPosts?: { count: number; since: string; latest: string } | null
  /** Source files of the last hour that could not be read completely (F-2820). */
  skippedSourceFiles?: { count: number; latest: string; message: string } | null
  /** Routes whose newest delivery succeeded after a failure of the last hour (F-2819). */
  recoveredRoutes?: readonly FailingRoute[]
  /** Policy decisions in the last hour that dropped events with "Block delivery" (BFS F-1804). */
  blockedLastHour?: number | null
}

export type PausedByFailurePolicy = { route: FailingRoute | null }

export type FailingRoute = {
  routeId: number
  destinationId?: number | null
  destinationName: string
  message: string | null
  /** True when no delivery of this Route succeeded after its latest failure. */
  allFailing: boolean
}

/** Raw client-library text is never an operator-facing reason. */
export function humanizeRouteFailureMessage(message: string | null | undefined): string | null {
  const text = (message ?? '').trim()
  if (!text) return null
  if (/client has been closed/i.test(text)) {
    return 'the destination connection was closed before the request could be sent'
  }
  return text.replace(/\.$/, '')
}

/** Browser dates stop at milliseconds; a retry can succeed within the same one (BFS F-2718). */
export function isAtOrAfter(value: string, other: string): boolean {
  const byMs = Date.parse(value) - Date.parse(other)
  if (byMs !== 0) return byMs > 0
  const micros = (iso: string) => (/\.(\d+)/.exec(iso)?.[1] ?? '').padEnd(6, '0')
  return micros(value) >= micros(other)
}

/**
 * Routes whose newest delivery evidence is a failure. Derived from the same Route Metrics rows the
 * Routes panel uses, so the diagnosis names the Route and Destination at fault.
 */
export function deriveFailingRoutes(
  rows: ReadonlyArray<{
    route_id: number
    destination_id?: number | null
    destination_name: string
    enabled: boolean
    failed_last_hour: number
    last_success_at: string | null
    last_failure_at: string | null
    last_error_message: string | null
  }>,
): FailingRoute[] {
  const out: FailingRoute[] = []
  for (const row of rows) {
    if (!row.enabled || !(row.failed_last_hour > 0) || !row.last_failure_at) continue
    const okMs = row.last_success_at ? Date.parse(row.last_success_at) : Number.NaN
    // A success after the newest failure means the Route recovered.
    if (row.last_success_at && isAtOrAfter(row.last_success_at, row.last_failure_at)) continue
    out.push({
      routeId: row.route_id,
      destinationId: row.destination_id,
      destinationName: row.destination_name,
      message: humanizeRouteFailureMessage(row.last_error_message),
      allFailing: !Number.isFinite(okMs),
    })
  }
  return out
}

/** Routes that failed in the last hour and delivered again since. */
export function deriveRecoveredRoutes(rows: Parameters<typeof deriveFailingRoutes>[0]): FailingRoute[] {
  return rows
    .filter(
      (row) =>
        row.enabled &&
        row.failed_last_hour > 0 &&
        row.last_failure_at != null &&
        row.last_success_at != null &&
        isAtOrAfter(row.last_success_at, row.last_failure_at),
    )
    .map((row) => ({
      routeId: row.route_id,
      destinationId: row.destination_id,
      destinationName: row.destination_name,
      message: null,
      allFailing: false,
    }))
}

type FailurePolicyRow = {
  route_id: number
  destination_id?: number | null
  destination_name: string
  enabled: boolean
  failure_policy: string
  disable_reason: string | null
  last_failure_at: string | null
  last_error_message: string | null
}

/** The Route whose Pause Stream policy most recently saw a failure, or null when none is known. */
export function derivePausedByFailurePolicy(
  streamStatus: string | null | undefined,
  rows: readonly FailurePolicyRow[],
): PausedByFailurePolicy | null {
  if ((streamStatus ?? '').trim().toUpperCase() !== 'PAUSED') return null
  const newest = rows
    .filter((row) => row.failure_policy === 'PAUSE_STREAM_ON_FAILURE' && row.last_failure_at)
    .sort((a, b) => Date.parse(b.last_failure_at as string) - Date.parse(a.last_failure_at as string))[0]
  if (!newest) return { route: null }
  return {
    route: {
      routeId: newest.route_id,
      destinationName: newest.destination_name,
      message: humanizeRouteFailureMessage(newest.last_error_message),
      allFailing: true,
    },
  }
}

/** Mirrors AUTO_DISABLE_REASON_PREFIX in app/routes/repository.py. */
export const AUTO_DISABLE_REASON_PREFIX = 'Turned off by its failure policy'

export function isAutoDisabledRoute(row: { enabled: boolean; disable_reason?: string | null }): boolean {
  return !row.enabled && (row.disable_reason ?? '').startsWith(AUTO_DISABLE_REASON_PREFIX)
}

export function deriveAutoDisabledRoutes(rows: readonly FailurePolicyRow[]): FailingRoute[] {
  return rows.filter(isAutoDisabledRoute).map((row) => ({
    routeId: row.route_id,
    destinationId: row.destination_id,
    destinationName: row.destination_name,
    message: humanizeRouteFailureMessage(row.last_error_message),
    allFailing: true,
  }))
}

function nameRoute(route: FailingRoute): string {
  return `Route #${route.routeId} \u2192 ${route.destinationName || 'unknown destination'}${route.message ? `: ${route.message}` : ''}`
}

/** Later deliveries only count as a recovery on the very Route that had failed. */
function describeRecovery(routes: readonly FailingRoute[] | undefined): string {
  if (!routes?.length) return ''
  const named = routes.slice(0, 2).map((route) => `Route #${route.routeId} \u2192 ${route.destinationName || 'unknown destination'}`)
  const more = routes.length > 2 ? ` and ${routes.length - 2} more` : ''
  return ` Later deliveries succeeded on ${named.join('; ')}${more}.`
}

function describeFailingRoutes(routes: readonly FailingRoute[]): string {
  const named = routes.slice(0, 2).map((route) => {
    const reason = route.message ? `: ${route.message}` : ''
    return `Route #${route.routeId} \u2192 ${route.destinationName || 'unknown destination'}${reason}`
  })
  const more = routes.length > 2 ? ` and ${routes.length - 2} more` : ''
  return `${routes.length === 1 ? '1 route is' : `${routes.length} routes are`} failing (${named.join('; ')}${more}).`
}

const CAUSE_LABEL: Record<DiagnosisCauseKey, string> = {
  source: 'Source',
  mapping: 'Mapping',
  'schema-drift': 'Schema Drift',
  protection: 'Protection',
  destination: 'Destination',
  checkpoint: 'Checkpoint',
}

function cause(key: DiagnosisCauseKey, tone: DiagnosisTone, detail: string, statusLabel?: string): DiagnosisCause {
  return statusLabel
    ? { key, label: CAUSE_LABEL[key], tone, detail, statusLabel }
    : { key, label: CAUSE_LABEL[key], tone, detail }
}

/** Same threshold as backend CHECKPOINT_STALE_SECONDS and the streamRows.ts mirror. */
export const CHECKPOINT_BEHIND_DELIVERY_SECONDS = 3600

/**
 * Existing backend rule (should_flag_checkpoint_stale), evaluated from runtime metrics:
 * actively delivering, checkpoint last updated at least an hour ago, and older than the latest successful delivery.
 * Without any checkpoint timestamp nothing can be judged behind.
 */
export function isCheckpointBehindDelivery(input: {
  delivering: boolean
  lastSuccessAt: string | null | undefined
  checkpointUpdatedAts: readonly (string | null | undefined)[]
  nowMs: number
}): boolean {
  if (!input.delivering || !input.lastSuccessAt) return false
  const lastSuccessMs = Date.parse(input.lastSuccessAt)
  if (!Number.isFinite(lastSuccessMs)) return false
  const stamps = input.checkpointUpdatedAts
    .map((value) => (value ? Date.parse(value) : Number.NaN))
    .filter((ms) => Number.isFinite(ms))
  if (stamps.length === 0) return false
  const newest = Math.max(...stamps)
  return (input.nowMs - newest) / 1000 >= CHECKPOINT_BEHIND_DELIVERY_SECONDS && newest < lastSuccessMs
}

/** A successful run or fetch (including an empty one) or any processed events in the metrics window. */
export function deriveSourceObserved(input: {
  eventsLastHour?: number | null
  recentRunStatuses?: readonly string[] | null
  runCompleteCount?: number | null
  processedEvents?: number | null
}): boolean {
  if ((input.eventsLastHour ?? 0) > 0) return true
  if ((input.processedEvents ?? 0) > 0) return true
  if ((input.runCompleteCount ?? 0) > 0) return true
  return (input.recentRunStatuses ?? []).some((status) => status !== 'FAILED')
}

function issueByKey(issues: readonly OperationalIssue[], key: string): OperationalIssue | undefined {
  return issues.find((issue) => issue.key === key)
}

function runtimeTab(streamId: string, tab: string): string {
  return `${streamRuntimePath(streamId)}?tab=${tab}`
}

function buildSourceCause(input: BuildStreamDiagnosisInput): DiagnosisCause {
  if (input.currentRunFailureMessage) {
    return cause(
      'source',
      'critical',
      `The latest run failed at the source: ${input.currentRunFailureMessage.replace(/\.$/, '')}.`,
    )
  }
  if (!input.hasRuntimeEvidence) {
    return cause('source', 'unknown', 'Runtime status has not loaded, so the source cannot be confirmed.')
  }
  if (input.pausedByFailurePolicy) {
    const by = input.pausedByFailurePolicy.route
    return cause(
      'source',
      'critical',
      `A failure policy paused this Stream${by ? ` (${nameRoute(by)})` : ''}. No events are accepted or processed until you start the Stream.`,
      'Paused',
    )
  }
  if (input.displayStatus === 'STOPPED') {
    return cause('source', 'inactive', 'Stream is stopped or paused. Scheduled collection is not running.', 'Stopped')
  }
  if (input.displayStatus === 'UNKNOWN') {
    return cause('source', 'unknown', 'Source status is not confirmed by the current runtime snapshot.')
  }
  if (input.rejectedPosts) {
    const { count, since, latest } = input.rejectedPosts
    return cause(
      'source',
      'attention',
      `${count} ${count === 1 ? 'post' : 'posts'} from the sender ${count === 1 ? 'was' : 'were'} rejected in the last hour because of a wrong or missing secret (HTTP 401)${count === 1 ? `, at ${latest}` : `, first at ${since}, latest at ${latest}`}. Rejected posts are not stored.`,
      'Posts rejected',
    )
  }
  const destinationIssue = input.issues.some((issue) =>
    issue.key === 'destination' || issue.key === 'destination-degraded' || issue.key === 'low-success',
  )
  if (input.displayStatus === 'ERROR' && !destinationIssue) {
    return cause('source', 'critical', 'Runtime status is ERROR and no destination failure explains it.')
  }
  if (input.displayStatus === 'DEGRADED' && !destinationIssue) {
    return cause('source', 'attention', 'Runtime status is degraded and no destination failure explains it.')
  }
  if (input.skippedSourceFiles) {
    const { count, latest, message } = input.skippedSourceFiles
    return cause(
      'source',
      'attention',
      `${count} source ${count === 1 ? 'file' : 'files'} could not be read completely in the last hour, latest at ${latest}. ${message}. Repair ${count === 1 ? 'the file' : 'the files'} and upload ${count === 1 ? 'it' : 'them'} again.`,
      'Files not read',
    )
  }
  if (input.displayStatus === 'RUNNING' || input.displayStatus === 'IDLE') {
    // IDLE is "no health verdict", not evidence. Clear needs an observed run, fetch or events.
    if (input.sourceObserved) {
      return cause('source', 'clear', 'No source failure is indicated by the current runtime status.')
    }
    return cause(
      'source',
      'unknown',
      'The source has not been observed yet: no successful run, fetch or events in the current window.',
      'Not observed yet',
    )
  }
  if (destinationIssue) {
    return cause('source', 'clear', 'Current evidence points to delivery rather than the source.')
  }
  return cause('source', 'unknown', `Source status is ${input.displayStatus}.`)
}

function buildMappingCause(input: BuildStreamDiagnosisInput): DiagnosisCause {
  if (input.transformFailureMessage) {
    return cause(
      'mapping',
      'critical',
      `The latest run failed in the Transform and delivered nothing: ${input.transformFailureMessage.replace(/\.$/, '')}.`,
    )
  }
  if (!input.hasRuntimeEvidence) {
    return cause('mapping', 'unknown', 'Mapping evidence has not loaded.')
  }
  if (input.deliveryPctKnown || (input.events1h ?? 0) > 0) {
    return cause('mapping', 'clear', 'No mapping failure is present in the current runtime evidence.')
  }
  return cause(
    'mapping',
    'unknown',
    'Mapping has not been evaluated yet: no events or delivery attempts in the current window.',
    'Not evaluated yet',
  )
}

function buildSchemaCause(input: BuildStreamDiagnosisInput): DiagnosisCause {
  const drift = input.governance?.schemaDrift
  if (!input.governance || drift == null) {
    return cause('schema-drift', 'unknown', 'Schema drift summary is not available.')
  }
  const open = drift.open_count ?? 0
  if (open > 0) {
    const issue = issueByKey(input.issues, 'schema-drift')
    return cause('schema-drift', 'attention', issue?.detail ?? `${open} open schema drift finding${open === 1 ? '' : 's'}.`)
  }
  return cause('schema-drift', 'clear', 'No open schema drift findings.')
}

function buildProtectionCause(input: BuildStreamDiagnosisInput): DiagnosisCause {
  const gov = input.governance
  if (!gov || (gov.protection == null && gov.sensitive == null && gov.quarantine == null)) {
    return cause('protection', 'unknown', 'Protection summary is not available.')
  }
  // Dropped events are gone, so they are named next to whatever else is open (BFS F-1902).
  const blocked = input.blockedLastHour ?? 0
  const dropped =
    blocked > 0
      ? `Block delivery dropped events ${blocked === 1 ? 'once' : `${blocked} times`} in the last hour. Dropped events cannot be released or replayed.`
      : null
  const withDropped = (detail: string) => (dropped ? `${detail.replace(/\.?$/, '.')} ${dropped}` : detail)
  const quarantined = gov.quarantine?.quarantined_count ?? 0
  if (quarantined > 0) {
    const issue = issueByKey(input.issues, 'quarantine')
    return cause(
      'protection',
      'critical',
      withDropped(issue?.detail ?? `${quarantined} event${quarantined === 1 ? '' : 's'} in quarantine.`),
    )
  }
  const sensitive = gov.sensitive?.open_count ?? 0
  if (sensitive > 0) {
    const issue = issueByKey(input.issues, 'sensitive')
    return cause(
      'protection',
      'attention',
      withDropped(issue?.detail ?? `${sensitive} open sensitive finding${sensitive === 1 ? '' : 's'}.`),
    )
  }
  if (dropped) return cause('protection', 'attention', dropped)
  return cause('protection', 'clear', 'No quarantine or open sensitive findings in the current summary.')
}

function buildDestinationCause(input: BuildStreamDiagnosisInput): DiagnosisCause {
  if (!input.hasRuntimeEvidence) {
    return cause('destination', 'unknown', 'Destination outcome has not loaded.')
  }
  const destination = issueByKey(input.issues, 'destination')
  const degraded = issueByKey(input.issues, 'destination-degraded')
  const lowSuccess = issueByKey(input.issues, 'low-success')
  if (destination) {
    return cause('destination', 'critical', destination.detail ?? input.recentErrorMessage ?? 'A delivery path reported a failure.')
  }
  const failing = input.failingRoutes ?? []
  if (failing.length > 0) {
    return cause('destination', failing.some((route) => route.allFailing) ? 'critical' : 'attention', describeFailingRoutes(failing))
  }
  const autoDisabled = input.autoDisabledRoutes ?? []
  if (autoDisabled.length > 0) {
    const more = autoDisabled.length > 2 ? ` and ${autoDisabled.length - 2} more` : ''
    return cause(
      'destination',
      'critical',
      `${autoDisabled.length === 1 ? 'A failure policy turned off 1 route' : `Failure policies turned off ${autoDisabled.length} routes`} (${autoDisabled.slice(0, 2).map(nameRoute).join('; ')}${more}). New events are not delivered there until you turn ${autoDisabled.length === 1 ? 'it' : 'them'} on again.`,
    )
  }
  if (degraded || lowSuccess) {
    const issue = degraded ?? lowSuccess
    // No Route is failing now, so say that the failures ended (BFS F-2748).
    const ended = (input.failedDeliveriesLastHour ?? 0) > 0
      ? ' The failures have ended: the latest delivery on every active Route succeeded.'
      : ''
    return cause('destination', 'attention', `${issue?.detail ?? 'Delivery is below the healthy threshold.'}${ended}`)
  }
  const failedDeliveries = input.failedDeliveriesLastHour ?? 0
  if (input.deliveryPctKnown && failedDeliveries > 0) {
    const waiting = input.governance?.replay?.pending_count ?? 0
    return cause(
      'destination',
      'attention',
      `${failedDeliveries} ${failedDeliveries === 1 ? 'delivery' : 'deliveries'} failed in the last hour (success ${input.deliveryPct.toFixed(1)}%).${describeRecovery(input.recoveredRoutes)}${waiting > 0 ? ` ${waiting} event${waiting === 1 ? ' waits' : 's wait'} in Replay.` : ''}`,
    )
  }
  if (input.deliveryPctKnown) {
    return cause('destination', 'clear', `Delivery success is ${input.deliveryPct.toFixed(1)}% with no destination failure.`)
  }
  return cause(
    'destination',
    'unknown',
    'No deliveries observed in this window, so destination success is not available.',
    'No deliveries observed',
  )
}

function buildCheckpointCause(input: BuildStreamDiagnosisInput): DiagnosisCause {
  if (!input.showCheckpointObservability) {
    return cause('checkpoint', 'not_applicable', 'Push ingest does not use a checkpoint.')
  }
  if (!input.hasRuntimeEvidence) {
    return cause('checkpoint', 'unknown', 'Checkpoint evidence has not loaded.')
  }
  if (input.checkpointLabel) {
    const inline = input.checkpointLabel
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean)
      .join(' · ')
    if (input.checkpointBehindDelivery) {
      return cause('checkpoint', 'attention', `Latest checkpoint is ${inline}, but it is behind successful delivery.`)
    }
    return cause('checkpoint', 'clear', `Latest checkpoint is ${inline}.`)
  }
  return cause('checkpoint', 'unknown', 'No checkpoint has been observed yet.', 'Not observed yet')
}

function buildWhatHappened(causes: readonly DiagnosisCause[]): string {
  const urgent = causes
    .filter((item) => item.tone === 'critical' || item.tone === 'attention')
    .slice()
    .sort((a, b) => (a.tone === b.tone ? 0 : a.tone === 'critical' ? -1 : 1))
  if (urgent.length > 0) {
    return urgent
      .slice(0, 2)
      .map((item) => item.detail.replace(/\.$/, ''))
      .join('. ') + '.'
  }
  if (causes.some((item) => item.key === 'source' && item.tone === 'inactive')) {
    return 'Stream is stopped or paused. No failure is indicated, and no new data is being collected.'
  }
  const unknown = causes.filter((item) => item.tone === 'unknown')
  if (unknown.length > 0) {
    return 'No confirmed failure is present, but some diagnostic areas are still unknown.'
  }
  return 'No source, mapping, schema drift, protection, destination, or checkpoint issue is indicated.'
}

function buildNextSteps(input: BuildStreamDiagnosisInput, causes: readonly DiagnosisCause[]): DiagnosisNextStep[] {
  const byKey = new Map(causes.map((item) => [item.key, item]))
  const steps: DiagnosisNextStep[] = []
  const source = byKey.get('source')
  const destination = byKey.get('destination')
  const schema = byKey.get('schema-drift')
  const protection = byKey.get('protection')
  const checkpoint = byKey.get('checkpoint')

  if (input.displayStatus === 'STOPPED' && input.canRuntimeControl) {
    steps.push({ id: 'start', label: 'Start stream', kind: 'start' })
  }
  if (input.connector && (input.rejectedPosts || (source?.tone === 'critical' && input.currentRunFailureMessage))) {
    steps.push({
      id: 'connector',
      label: input.connector.name ? `Check Connector ${input.connector.name}` : 'Check the Connector',
      kind: 'link',
      href: connectorDetailPath(String(input.connector.id)),
    })
  }
  if (destination && (destination.tone === 'critical' || destination.tone === 'attention')) {
    for (const route of (input.autoDisabledRoutes ?? []).slice(0, 2)) {
      steps.push({
        id: `route-${route.routeId}`,
        label: `Open Route #${route.routeId} to turn it on`,
        kind: 'link',
        href: routeEditPath(String(route.routeId)),
      })
    }
    const checked = new Set<number>()
    for (const route of [...(input.failingRoutes ?? []), ...(input.autoDisabledRoutes ?? [])]) {
      if (route.destinationId == null || checked.has(route.destinationId) || checked.size === 2) continue
      checked.add(route.destinationId)
      steps.push({
        id: `destination-${route.destinationId}`,
        label: `Check Destination ${route.destinationName || `#${route.destinationId}`}`,
        kind: 'link',
        href: destinationDetailPath(String(route.destinationId)),
      })
    }
    steps.push({ id: 'events', label: 'Review recent events', kind: 'link', href: runtimeTab(input.streamId, 'events') })
    steps.push({
      id: 'logs',
      label: 'Open delivery logs',
      kind: 'link',
      href: input.logsHref ?? logsPath(input.streamId),
    })
    if (input.canBackfill) steps.push({ id: 'backfill', label: 'Run Backfill', kind: 'backfill' })
  }
  if (schema?.tone === 'attention') {
    steps.push({ id: 'schema', label: 'Review schema drift', kind: 'link', href: runtimeTab(input.streamId, 'schema') })
  }
  if (protection && (protection.tone === 'critical' || protection.tone === 'attention')) {
    steps.push({
      id: 'violations',
      label: 'Review protection findings',
      kind: 'link',
      href: runtimeTab(input.streamId, 'violations'),
    })
  }
  if ((checkpoint?.tone === 'unknown' || checkpoint?.tone === 'attention') && input.showCheckpointObservability) {
    steps.push({ id: 'audit', label: 'Open checkpoint history', kind: 'link', href: runtimeTab(input.streamId, 'audit') })
  }
  if (steps.length > 0 && input.canMutateWorkspace) {
    steps.push({ id: 'edit-mapping', label: 'Edit mapping', kind: 'link', href: streamMappingPath(input.streamId) })
    steps.push({ id: 'edit-stream', label: 'Edit stream', kind: 'link', href: streamEditPath(input.streamId) })
  }
  if (source?.tone === 'critical') {
    if (input.canMutateWorkspace && !steps.some((step) => step.id === 'edit-stream')) {
      steps.push({ id: 'edit-stream', label: 'Edit stream', kind: 'link', href: streamEditPath(input.streamId) })
    }
    if (input.canRuntimeControl) {
      steps.push({ id: 'run-once', label: 'Run Now', kind: 'run-once' })
    }
  }
  return steps
}

export function buildStreamDiagnosis(input: BuildStreamDiagnosisInput): StreamDiagnosis {
  const causes = [
    buildSourceCause(input),
    buildMappingCause(input),
    buildSchemaCause(input),
    buildProtectionCause(input),
    buildDestinationCause(input),
    buildCheckpointCause(input),
  ]
  return {
    whatHappened: buildWhatHappened(causes),
    causes,
    nextSteps: buildNextSteps(input, causes),
  }
}
