import { DangerousActionDialog, type DangerousActionDependency } from '../ui/dangerous-action-dialog'
import { STREAM_DELETE_IMPACT_BULLETS, STREAM_DELETE_REVERSIBILITY } from './destructive-lifecycle-copy'

/** Held data and history the delete destroys. `loading`/`error` keep the confirm button disabled (fail closed). */
export type StreamDeleteImpactState =
  | { status: 'loading' }
  | { status: 'error'; message: string }
  | {
      status: 'ready'
      quarantinedEvents: number
      pendingReplayJobs: number
      /** Released or discarded quarantine events (decision history). */
      resolvedQuarantineEvents: number
      /** Replay jobs already replayed or discarded. */
      completedReplayJobs: number
      backfillJobs: number
      protectionRules: number
      routes: number
      deliveryLogs: number
    }

type StreamDeleteConfirmDialogProps = {
  streamId: string
  streamName: string
  /** Two Streams can have the same name: the number and the Connector say which one it is. */
  connectorName?: string | null
  confirmValue: string
  onConfirmValueChange: (value: string) => void
  busy: boolean
  error: string | null
  running: boolean
  runtimeBlockReason?: string | null
  /** Omit only where held data is known to be irrelevant; the edit page always passes it. */
  impact?: StreamDeleteImpactState
  onOpenChange: (open: boolean) => void
  onConfirm: () => void
}

function plural(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? '' : 's'}`
}

function streamDeleteHeldDataBullets(impact: StreamDeleteImpactState | undefined): string[] {
  if (impact?.status !== 'ready') return []
  const bullets: string[] = []
  if (impact.quarantinedEvents > 0) {
    bullets.push(
      `Permanently destroys ${plural(impact.quarantinedEvents, 'quarantined event')} that ${
        impact.quarantinedEvents === 1 ? 'has' : 'have'
      } not been released or discarded. They can no longer be reviewed, released or replayed.`,
    )
  }
  if (impact.pendingReplayJobs > 0) {
    bullets.push(
      `Permanently discards ${plural(impact.pendingReplayJobs, 'pending replay job')} that ${
        impact.pendingReplayJobs === 1 ? 'has' : 'have'
      } not been delivered. They will never be sent.`,
    )
  }
  if (impact.resolvedQuarantineEvents > 0) {
    bullets.push(
      `Permanently destroys ${plural(impact.resolvedQuarantineEvents, 'released or discarded quarantine event')} (decision history). Release and discard decisions remain only in Settings > Audit Logs.`,
    )
  }
  if (impact.completedReplayJobs > 0) {
    bullets.push(
      `Permanently deletes ${plural(impact.completedReplayJobs, 'replayed or discarded replay job')} (replay history).`,
    )
  }
  if (impact.backfillJobs > 0) {
    bullets.push(`Permanently deletes ${plural(impact.backfillJobs, 'backfill job')} and their progress history.`)
  }
  if (impact.protectionRules > 0) {
    bullets.push(`Permanently deletes ${plural(impact.protectionRules, 'field protection rule')} configured on this stream.`)
  }
  return bullets
}

function heldDataDependencies(impact: StreamDeleteImpactState | undefined): DangerousActionDependency[] {
  if (impact?.status !== 'ready') return []
  const deps: DangerousActionDependency[] = []
  if (impact.quarantinedEvents > 0) {
    deps.push({
      label: plural(impact.quarantinedEvents, 'quarantined event'),
      detail: 'still held for review; deleted with the stream',
    })
  }
  if (impact.pendingReplayJobs > 0) {
    deps.push({
      label: plural(impact.pendingReplayJobs, 'pending replay job'),
      detail: 'not yet delivered; deleted with the stream',
    })
  }
  if (impact.routes > 0) {
    deps.push({ label: plural(impact.routes, 'route'), detail: 'deleted with the stream' })
  }
  if (impact.deliveryLogs > 0) {
    deps.push({ label: plural(impact.deliveryLogs, 'delivery log'), detail: 'deleted with the stream' })
  }
  return deps
}

function impactBlockReason(impact: StreamDeleteImpactState | undefined): string | null {
  if (impact?.status === 'loading') return 'Checking quarantined events and pending replay jobs before delete\u2026'
  if (impact?.status === 'error') {
    return `Could not check quarantined events and pending replay jobs (${impact.message}). Close this dialog and try again.`
  }
  return null
}

export function StreamDeleteConfirmDialog({
  streamId,
  connectorName,
  streamName,
  confirmValue,
  onConfirmValueChange,
  busy,
  error,
  running,
  runtimeBlockReason,
  impact,
  onOpenChange,
  onConfirm,
}: StreamDeleteConfirmDialogProps) {
  return (
    <DangerousActionDialog
      open
      onOpenChange={onOpenChange}
      title="Delete stream permanently?"
      targetName={`${streamName} (Stream #${streamId}${connectorName ? `, Connector ${connectorName}` : ''})`}
      impactBullets={[...STREAM_DELETE_IMPACT_BULLETS, ...streamDeleteHeldDataBullets(impact)]}
      dependencies={heldDataDependencies(impact)}
      reversibility={STREAM_DELETE_REVERSIBILITY}
      confirmMode="type-name"
      expectedTypeName={streamName}
      typeNameValue={confirmValue}
      onTypeNameChange={onConfirmValueChange}
      primaryLabel="Delete stream"
      busy={busy}
      error={error}
      blockReason={runtimeBlockReason ?? (running ? 'Stop the stream before deleting.' : impactBlockReason(impact))}
      onConfirm={onConfirm}
      dataTestId="stream-delete-dialog"
    />
  )
}
