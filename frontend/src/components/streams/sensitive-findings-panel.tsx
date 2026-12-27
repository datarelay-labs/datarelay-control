import { Eye, Loader2, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import {
  createProtectionRule,
  defaultProtectionModeForClass,
  resolveSensitiveFinding,
  type ProtectionMode,
} from '../../api/gdcProtection'
import {
  acknowledgeSensitiveFinding,
  fetchStreamSensitiveFindings,
  fetchStreamSensitiveFindingsSummary,
  type SensitiveFinding,
  type StreamSensitiveFindingsSummaryResponse,
} from '../../api/gdcSensitiveFindings'
import { notifyStreamGovernanceChanged } from '../../lib/stream-governance-events'
import { compatibleGovernancePreload } from '../../lib/stream-governance-snapshot'
import { cn } from '../../lib/utils'
import { DangerousActionDialog } from '../ui/dangerous-action-dialog'
import { opTable, opTd, opTh, opThRow, opTr } from '../dashboard/widgets/operational-table-styles'
import { formatTimestampWithResolvedTimezone } from '../../lib/platform-timestamps'
import { formatApiErrorMessage } from '../../lib/api-error-message'

function formatTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  try {
    return formatTimestampWithResolvedTimezone(iso)
  } catch {
    return iso
  }
}

function classLabel(sensitivityClass: string): string {
  switch (sensitivityClass) {
    case 'secret':
      return 'Secret'
    case 'pii':
      return 'PII'
    case 'security_metadata':
      return 'Security metadata'
    default:
      return sensitivityClass
  }
}

function classBadgeClass(sensitivityClass: string): string {
  switch (sensitivityClass) {
    case 'secret':
      return 'bg-red-100 text-red-900 dark:bg-red-950/60 dark:text-red-200'
    case 'pii':
      return 'bg-amber-100 text-amber-900 dark:bg-amber-950/60 dark:text-amber-200'
    case 'security_metadata':
      return 'bg-blue-100 text-blue-900 dark:bg-blue-950/60 dark:text-blue-200'
    default:
      return 'bg-slate-100 text-slate-800 dark:bg-gdc-rowHover dark:text-slate-200'
  }
}

const PROTECTION_MODE_LABELS: Record<string, string> = {
  full_mask: 'Mask (full)',
  partial_mask: 'Mask (partial)',
  hash: 'Hash',
  tokenization: 'Tokenize',
  drop_field: 'Drop field',
}

export function SensitiveFindingsPanel({
  streamId,
  canOperate,
  initialSummary,
}: {
  streamId: number
  canOperate: boolean
  initialSummary?: StreamSensitiveFindingsSummaryResponse | null
}) {
  const preload = compatibleGovernancePreload(streamId, initialSummary)
  const preloadRef = useRef(preload)
  preloadRef.current = preload
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [summary, setSummary] = useState<StreamSensitiveFindingsSummaryResponse | null>(preload ?? null)
  const [findings, setFindings] = useState<SensitiveFinding[]>([])
  const [acknowledgedFindings, setAcknowledgedFindings] = useState<SensitiveFinding[]>([])
  const [falsePositives, setFalsePositives] = useState<SensitiveFinding[]>([])
  const [falsePositiveQuestion, setFalsePositiveQuestion] = useState<SensitiveFinding | null>(null)
  const [actionBusy, setActionBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  const [applyFindingId, setApplyFindingId] = useState<number | null>(null)
  const [applyMode, setApplyMode] = useState<ProtectionMode>('full_mask')

  useEffect(() => {
    if (preload != null) setSummary(preload)
  }, [preload])

  const load = useCallback(async (opts?: { skipSummary?: boolean }) => {
    setLoading(true)
    setError(null)
    try {
      const all = await fetchStreamSensitiveFindings(streamId, 'all')
      setFalsePositives(
        (all?.findings ?? []).filter((f) => f.status === 'resolved' && f.resolution === 'false_positive'),
      )
      const skipSummary = opts?.skipSummary === true
      if (skipSummary) {
        const [d, ack] = await Promise.all([
          fetchStreamSensitiveFindings(streamId, 'open'),
          fetchStreamSensitiveFindings(streamId, 'acknowledged'),
        ])
        setFindings(d?.findings ?? [])
        setAcknowledgedFindings(ack?.findings ?? [])
        if (preloadRef.current == null && d == null) {
          setError('Sensitive findings APIs unavailable.')
        }
        return
      }
      const [s, d, ack] = await Promise.all([
        fetchStreamSensitiveFindingsSummary(streamId),
        fetchStreamSensitiveFindings(streamId, 'open'),
        fetchStreamSensitiveFindings(streamId, 'acknowledged'),
      ])
      setSummary(s)
      setFindings(d?.findings ?? [])
      setAcknowledgedFindings(ack?.findings ?? [])
      if (s == null && d == null) {
        setError('Sensitive findings APIs unavailable.')
      }
    } catch (e) {
      setError(formatApiErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }, [streamId])

  useEffect(() => {
    const skipSummary = preloadRef.current != null
    void load({ skipSummary })
  }, [streamId, load])

  async function onAcknowledge(findingId: number) {
    if (!canOperate) return
    setActionBusy(true)
    setMessage(null)
    try {
      await acknowledgeSensitiveFinding(streamId, findingId)
      setMessage('Finding acknowledged.')
      await load()
      notifyStreamGovernanceChanged(streamId)
    } catch (e) {
      setMessage(formatApiErrorMessage(e))
    } finally {
      setActionBusy(false)
    }
  }

  function openApplyModal(finding: SensitiveFinding) {
    setApplyFindingId(finding.id)
    setApplyMode(defaultProtectionModeForClass(finding.sensitivity_class))
  }

  async function onApplyProtection() {
    if (!canOperate || applyFindingId == null) return
    const finding =
      acknowledgedFindings.find((f) => f.id === applyFindingId) ??
      findings.find((f) => f.id === applyFindingId)
    if (!finding) return
    setActionBusy(true)
    setMessage(null)
    try {
      const saved = await createProtectionRule(streamId, {
        field_path: finding.field_path,
        sensitivity_class: finding.sensitivity_class,
        protection_mode: applyMode,
        source_finding_id: finding.id,
      })
      // A Route with its own Protection settings does not use the Stream rules (BFS F-2401).
      const uncovered = (saved?.unprotected_routes ?? []).map((route) => route.name).join(', ')
      const uncoveredNote = uncovered
        ? ` Not protected on: ${uncovered}. These Routes have their own Protection settings without ${finding.field_path} and still deliver it as before. Add the field under Edit Stream > Route Processing.`
        : ''
      if (saved?.already_protected) {
        // The field already had a rule (for example from Data Protection in the Stream
        // editor). The finding is resolved against it; that rule keeps its action (BFS F-401).
        const mode = PROTECTION_MODE_LABELS[saved.rule.protection_mode] ?? saved.rule.protection_mode
        setMessage(
          `${finding.field_path} is already protected (${mode}), so the finding is resolved and no new rule was added. To change the action, edit Data Protection in the Stream editor.${uncoveredNote}`,
        )
      } else {
        setMessage(`Protection rule saved; finding resolved.${uncoveredNote} It applies when the runtime loads the updated configuration. In-flight events may still use the previous rule set.`)
      }
      setApplyFindingId(null)
      await load()
      notifyStreamGovernanceChanged(streamId)
    } catch (e) {
      setMessage(formatApiErrorMessage(e))
    } finally {
      setActionBusy(false)
    }
  }

  async function onFalsePositive(findingId: number) {
    if (!canOperate) return
    setActionBusy(true)
    setMessage(null)
    try {
      await resolveSensitiveFinding(streamId, findingId, 'false_positive')
      setFalsePositiveQuestion(null)
      setMessage('Marked as false positive. The field is no longer protected as sensitive.')
      await load()
      notifyStreamGovernanceChanged(streamId)
    } catch (e) {
      setMessage(formatApiErrorMessage(e))
    } finally {
      setActionBusy(false)
    }
  }

  async function onUndoFalsePositive(finding: SensitiveFinding) {
    if (!canOperate) return
    setActionBusy(true)
    setMessage(null)
    try {
      await acknowledgeSensitiveFinding(streamId, finding.id)
      setMessage(`${finding.field_path} is treated as sensitive again. Apply protection to set how it is delivered.`)
      await load()
      notifyStreamGovernanceChanged(streamId)
    } catch (e) {
      setMessage(formatApiErrorMessage(e))
    } finally {
      setActionBusy(false)
    }
  }

  const detectionEnabled = summary?.detection_enabled ?? true

  return (
    <section
      className="rounded-xl border border-slate-200/90 bg-white p-3 dark:border-gdc-border dark:bg-gdc-card"
      aria-label="Sensitive findings"
      data-testid="sensitive-findings-panel"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="inline-flex items-center gap-1.5 text-[13px] font-semibold text-slate-900 dark:text-slate-100">
          <Eye className="h-4 w-4 text-rose-600 dark:text-rose-400" aria-hidden />
          Sensitive Detection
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

      {!detectionEnabled ? (
        <p className="mt-2 text-[11px] text-slate-500 dark:text-gdc-muted" role="status">
          Sensitive detection disabled
        </p>
      ) : null}

      {error ? (
        <p className="mt-2 text-[11px] text-red-700 dark:text-red-300" role="alert">
          {error}
        </p>
      ) : null}
      {message ? (
        <p className="mt-2 text-[11px] font-medium text-emerald-800 dark:text-emerald-200" role="status">
          {message}
        </p>
      ) : null}

      <div className="mt-3 flex flex-wrap items-center gap-2">
        <span className="rounded-md bg-slate-100 px-2 py-0.5 text-[11px] font-semibold text-slate-800 dark:bg-gdc-rowHover dark:text-slate-100">
          Open {summary?.open_count ?? '—'}
        </span>
        <span className={cn('rounded-md px-2 py-0.5 text-[10px] font-semibold', classBadgeClass('secret'))}>
          Secret {summary?.by_class?.secret ?? 0}
        </span>
        <span className={cn('rounded-md px-2 py-0.5 text-[10px] font-semibold', classBadgeClass('pii'))}>
          PII {summary?.by_class?.pii ?? 0}
        </span>
        <span
          className={cn(
            'rounded-md px-2 py-0.5 text-[10px] font-semibold',
            classBadgeClass('security_metadata'),
          )}
        >
          Security metadata {summary?.by_class?.security_metadata ?? 0}
        </span>
      </div>

      <div className="mt-3 overflow-x-auto">
        <table className={opTable}>
          <thead>
            <tr className={opThRow}>
              <th className={opTh}>Path</th>
              <th className={opTh}>Class</th>
              <th className={opTh}>Method</th>
              <th className={opTh}>Detected</th>
              <th className={opTh}>Drift</th>
              {canOperate ? <th className={opTh}>Actions</th> : null}
            </tr>
          </thead>
          <tbody>
            {findings.length === 0 ? (
              <tr className={opTr}>
                <td
                  className={cn(opTd, 'text-slate-500 dark:text-gdc-muted')}
                  colSpan={canOperate ? 6 : 5}
                >
                  {loading ? 'Loading…' : 'No open sensitive findings.'}
                </td>
              </tr>
            ) : (
              findings.map((f) => (
                <tr key={f.id} className={opTr} data-testid={`sensitive-finding-row-${f.id}`}>
                  <td className={cn(opTd, 'font-mono text-[10px]')}>{f.field_path}</td>
                  <td className={opTd}>
                    <span className={cn('rounded px-1.5 py-0.5 text-[10px] font-semibold', classBadgeClass(f.sensitivity_class))}>
                      {classLabel(f.sensitivity_class)}
                    </span>
                  </td>
                  <td className={opTd}>{f.detection_method}</td>
                  <td className={opTd}>{formatTime(f.first_detected_at)}</td>
                  <td className={opTd}>
                    {f.related_drift_finding_id != null ? (
                      <span className="rounded bg-violet-100 px-1.5 py-0.5 text-[10px] font-semibold text-violet-900 dark:bg-violet-950/50 dark:text-violet-200">
                        New field
                      </span>
                    ) : (
                      '—'
                    )}
                  </td>
                  {canOperate ? (
                    <td className={opTd}>
                      <button
                        type="button"
                        disabled={actionBusy || f.status !== 'open'}
                        onClick={() => void onAcknowledge(f.id)}
                        className="rounded border border-slate-200/90 px-2 py-0.5 text-[10px] font-semibold hover:bg-slate-50 disabled:opacity-50 dark:border-gdc-border dark:hover:bg-gdc-rowHover"
                      >
                        Acknowledge
                      </button>
                    </td>
                  ) : null}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      {acknowledgedFindings.length > 0 ? (
        <div className="mt-4">
          <p className="text-[11px] font-semibold text-slate-800 dark:text-slate-200">Acknowledged — apply protection</p>
          <table className={cn(opTable, 'mt-2')}>
            <thead>
              <tr className={opThRow}>
                <th className={opTh}>Path</th>
                <th className={opTh}>Class</th>
                {canOperate ? <th className={opTh}>Actions</th> : null}
              </tr>
            </thead>
            <tbody>
              {acknowledgedFindings.map((f) => (
                <tr key={`ack-${f.id}`} className={opTr}>
                  <td className={cn(opTd, 'font-mono text-[10px]')}>{f.field_path}</td>
                  <td className={opTd}>{classLabel(f.sensitivity_class)}</td>
                  {canOperate ? (
                    <td className={opTd}>
                      <div className="flex flex-wrap gap-1">
                        <button
                          type="button"
                          disabled={actionBusy}
                          onClick={() => openApplyModal(f)}
                          className="rounded border border-indigo-300/80 px-2 py-0.5 text-[10px] font-semibold text-indigo-900 hover:bg-indigo-50 disabled:opacity-50 dark:border-indigo-500/40 dark:text-indigo-200 dark:hover:bg-indigo-950/40"
                        >
                          Apply protection
                        </button>
                        <button
                          type="button"
                          disabled={actionBusy}
                          onClick={() => setFalsePositiveQuestion(f)}
                          className="rounded border border-slate-200/90 px-2 py-0.5 text-[10px] font-semibold hover:bg-slate-50 disabled:opacity-50 dark:border-gdc-border dark:hover:bg-gdc-rowHover"
                        >
                          False positive
                        </button>
                      </div>
                    </td>
                  ) : null}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      {falsePositives.length > 0 ? (
        <div className="mt-4" data-testid="sensitive-false-positives">
          <p className="text-[11px] font-semibold text-slate-800 dark:text-slate-200">
            Marked as false positive (not protected as sensitive)
          </p>
          <ul className="mt-1 space-y-1">
            {falsePositives.map((f) => (
              <li key={`fp-${f.id}`} className="flex flex-wrap items-center gap-2 text-[11px]">
                <span className="font-mono text-[10px]">{f.field_path}</span>
                <span>{classLabel(f.sensitivity_class)}</span>
                {canOperate ? (
                  <button
                    type="button"
                    disabled={actionBusy}
                    aria-label={`Undo false positive for ${f.field_path}`}
                    onClick={() => void onUndoFalsePositive(f)}
                    className="rounded border border-slate-200/90 px-2 py-0.5 text-[10px] font-semibold hover:bg-slate-50 disabled:opacity-50 dark:border-gdc-border dark:hover:bg-gdc-rowHover"
                  >
                    Undo
                  </button>
                ) : null}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      <DangerousActionDialog
        open={falsePositiveQuestion != null}
        onOpenChange={(open) => {
          if (!open) setFalsePositiveQuestion(null)
        }}
        title="Mark this field as not sensitive?"
        targetName={falsePositiveQuestion?.field_path}
        impactBullets={[
          'The value will be delivered as received to every Destination of this Stream, unless a protection rule covers the field.',
          'A protection rule that was added from this finding is switched off.',
        ]}
        reversibility="You can undo this here later. Events delivered in the meantime cannot be recalled."
        risk="high"
        primaryLabel="Mark as false positive"
        busy={actionBusy}
        onConfirm={() => {
          if (falsePositiveQuestion != null) void onFalsePositive(falsePositiveQuestion.id)
        }}
        dataTestId="false-positive-dialog"
      />

      {applyFindingId != null && canOperate ? (
        <div
          className="mt-3 rounded-lg border border-indigo-200/80 bg-indigo-50/50 p-3 dark:border-indigo-500/30 dark:bg-indigo-950/20"
          role="dialog"
          aria-label="Apply protection"
        >
          <p className="text-[11px] font-semibold text-slate-900 dark:text-slate-100">Protection mode</p>
          <select
            className="mt-2 w-full max-w-xs rounded border border-slate-200/90 bg-white px-2 py-1 text-[11px] dark:border-gdc-border dark:bg-gdc-card"
            aria-label="Protection mode"
            value={applyMode}
            onChange={(e) => setApplyMode(e.target.value as ProtectionMode)}
          >
            <option value="full_mask">Mask (full)</option>
            <option value="partial_mask">Mask (partial)</option>
            <option value="hash">Hash</option>
            <option value="tokenization">Tokenize</option>
          </select>
          <div className="mt-2 flex gap-2">
            <button
              type="button"
              disabled={actionBusy}
              onClick={() => void onApplyProtection()}
              className="rounded bg-indigo-600 px-2 py-1 text-[10px] font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              Confirm
            </button>
            <button
              type="button"
              disabled={actionBusy}
              onClick={() => setApplyFindingId(null)}
              className="rounded border border-slate-200/90 px-2 py-1 text-[10px] font-semibold dark:border-gdc-border"
            >
              Cancel
            </button>
          </div>
        </div>
      ) : null}
    </section>
  )
}
