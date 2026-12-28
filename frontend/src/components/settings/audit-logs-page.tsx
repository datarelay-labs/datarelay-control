import { ClipboardList, RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { listAuditLogs, type AuditLogItemDto } from '../../api/gdcAudit'
import { gdcUi } from '../../lib/gdc-ui-tokens'
import { sessionRoleLabel } from '../../auth/role-labels'
import { cn } from '../../lib/utils'
import { useDisplayTimezoneOptional } from '../../contexts/display-timezone-context'
import { formatTimestampWithResolvedTimezone } from '../../lib/platform-timestamps'
import { formatApiErrorMessage } from '../../lib/api-error-message'

const PAGE_SIZE = 100

// Only render fixed labels for metadata fields declared by the audit producers.
const CHANGE_FIELDS: Record<string, Record<string, string>> = {
  GOVERNANCE_NOTIFICATION_CONFIG_UPDATED: {
    approval_events: 'Approval events',
    violation_events: 'Violation events',
    quarantine_events: 'Quarantine events',
    replay_events: 'Replay events',
    email_enabled: 'Email enabled',
    email_recipients: 'Email recipients',
    webhook_enabled: 'Webhook enabled',
    webhook_url: 'Webhook URL',
  },
  PROTECTION_RULE_UPDATED: {
    protection_mode: 'Protection mode',
    enabled: 'Enabled',
    sensitivity_class: 'Sensitivity class',
  },
}

function changedFieldLabels(row: AuditLogItemDto): string[] {
  if (row.action === 'USER_UPDATED') {
    const meta = row.metadata_json ?? {}
    const role = typeof meta.role === 'string' ? sessionRoleLabel(meta.role) : 'Unknown role'
    return [
      ...(role !== 'Unknown role' ? [`Role: ${role}`] : []),
      ...(meta.status === 'ACTIVE' ? ['Status: Active'] : meta.status === 'DISABLED' ? ['Status: Disabled'] : []),
      ...(Object.prototype.hasOwnProperty.call(meta, 'timezone') ? ['Display timezone'] : []),
      ...(meta.must_change_password === true ? ['Password reset (change required)'] : []),
    ]
  }
  const fields = Object.prototype.hasOwnProperty.call(CHANGE_FIELDS, row.action) ? CHANGE_FIELDS[row.action] : undefined
  const reported = row.metadata_json?.changed_fields
  if (!fields || !Array.isArray(reported)) return []
  return Object.entries(fields)
    .filter(([key]) => reported.includes(key))
    .map(([, label]) => label)
}

function entityLabel(row: AuditLogItemDto) {
  if (!row.entity_type) return '—'
  const id = row.entity_id != null ? `#${row.entity_id}` : ''
  return `${row.entity_type}${id ? ` ${id}` : ''}`
}

function resultBadgeClass(result: string) {
  if (result === 'success') return 'border-emerald-500/35 bg-emerald-500/15 text-emerald-800 dark:text-emerald-200'
  if (result === 'failure') return 'border-red-500/35 bg-red-500/15 text-red-800 dark:text-red-200'
  return 'border-slate-200 bg-slate-50 text-slate-700 dark:border-gdc-border dark:bg-gdc-panel dark:text-gdc-muted'
}

type AppliedFilters = {
  action: string
  entity_type: string
  result: string
}

export function AuditLogsPage() {
  const displayTimezone = useDisplayTimezoneOptional()
  const formatTimestamp = displayTimezone?.formatTimestamp ?? formatTimestampWithResolvedTimezone
  const [rows, setRows] = useState<AuditLogItemDto[]>([])
  const [total, setTotal] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [actionDraft, setActionDraft] = useState('')
  const [entityDraft, setEntityDraft] = useState('')
  const [resultDraft, setResultDraft] = useState('')
  const [applied, setApplied] = useState<AppliedFilters>({ action: '', entity_type: '', result: '' })
  const [offset, setOffset] = useState(0)

  const load = useCallback(async (nextOffset: number, filters: AppliedFilters) => {
    setBusy(true)
    setError(null)
    try {
      const res = await listAuditLogs({
        action: filters.action.trim() || undefined,
        entity_type: filters.entity_type.trim() || undefined,
        result: filters.result.trim() || undefined,
        limit: PAGE_SIZE,
        offset: nextOffset,
      })
      setRows(res.items)
      setTotal(res.total)
      setOffset(nextOffset)
    } catch (e) {
      setError(formatApiErrorMessage(e, 'Failed to load audit logs'))
    } finally {
      setBusy(false)
    }
  }, [])

  useEffect(() => {
    void load(0, { action: '', entity_type: '', result: '' })
  }, [load])

  const applyFilters = () => {
    const next = {
      action: actionDraft,
      entity_type: entityDraft,
      result: resultDraft,
    }
    setApplied(next)
    void load(0, next)
  }

  const pageStart = total === 0 ? 0 : offset + 1
  const pageEnd = offset + rows.length
  const canPrev = offset > 0 && !busy
  const canNext = offset + rows.length < total && !busy

  return (
    <div className="space-y-6" data-testid="audit-logs-page">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h2 className={cn('text-xl font-semibold', gdcUi.textTitle)}>Audit Logs</h2>
          <p className={cn(gdcUi.textMuted, 'mt-1 max-w-2xl text-sm')}>
            Operator and administrator actions recorded separately from runtime delivery logs.
          </p>
        </div>
        <button
          type="button"
          className={cn(gdcUi.secondaryBtn, 'inline-flex items-center gap-1.5')}
          disabled={busy}
          onClick={() => void load(offset, applied)}
          data-testid="audit-logs-refresh"
        >
          <RefreshCw className={cn('h-4 w-4', busy && 'animate-spin')} />
          Refresh
        </button>
      </div>

      <div className={cn(gdcUi.cardShell, 'p-4')}>
        <div className="mb-4 flex flex-wrap items-end gap-3">
          <label className="flex flex-col gap-1 text-xs text-slate-600 dark:text-gdc-muted">
            Action
            <input
              className={gdcUi.input}
              value={actionDraft}
              onChange={(e) => setActionDraft(e.target.value)}
              placeholder="USER_LOGIN"
              data-testid="audit-filter-action"
            />
          </label>
          <label className="flex flex-col gap-1 text-xs text-slate-600 dark:text-gdc-muted">
            Entity type
            <input
              className={gdcUi.input}
              value={entityDraft}
              onChange={(e) => setEntityDraft(e.target.value)}
              placeholder="STREAM"
              data-testid="audit-filter-entity"
            />
          </label>
          <label className="flex flex-col gap-1 text-xs text-slate-600 dark:text-gdc-muted">
            Result
            <select
              className={gdcUi.input}
              value={resultDraft}
              onChange={(e) => setResultDraft(e.target.value)}
              data-testid="audit-filter-result"
            >
              <option value="">All</option>
              <option value="success">success</option>
              <option value="failure">failure</option>
            </select>
          </label>
          <button
            type="button"
            className={gdcUi.primaryBtn}
            disabled={busy}
            onClick={applyFilters}
            data-testid="audit-filter-apply"
          >
            Apply filters
          </button>
        </div>

        {error ? (
          <p className="text-sm text-red-700 dark:text-red-300" data-testid="audit-logs-error">
            {error}
          </p>
        ) : null}

        <div className="overflow-x-auto">
          <table className="w-full min-w-[720px] text-left text-sm" data-testid="audit-logs-table">
            <thead>
              <tr className="border-b border-slate-200 dark:border-gdc-border text-xs uppercase tracking-wide text-slate-600 dark:text-gdc-muted">
                <th className="px-3 py-2 font-medium">Time</th>
                <th className="px-3 py-2 font-medium">Actor</th>
                <th className="px-3 py-2 font-medium">Action</th>
                <th className="px-3 py-2 font-medium">Entity</th>
                <th className="px-3 py-2 font-medium">Result</th>
                <th className="px-3 py-2 font-medium">Summary</th>
              </tr>
            </thead>
            <tbody>
              {rows.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-3 py-8 text-center text-slate-600 dark:text-gdc-muted">
                    {busy ? 'Loading…' : 'No audit entries match the current filters.'}
                  </td>
                </tr>
              ) : (
                rows.map((row) => (
                  <tr key={row.id} className="border-b border-slate-200 dark:border-gdc-border/60 hover:bg-slate-50 dark:hover:bg-gdc-elevated/40">
                    <td className="whitespace-nowrap px-3 py-2 text-slate-600 dark:text-gdc-muted">{formatTimestamp(row.created_at)}</td>
                    <td className="px-3 py-2">{row.actor_username || '—'}</td>
                    <td className="px-3 py-2 font-mono text-xs">{row.action}</td>
                    <td className="px-3 py-2 text-slate-600 dark:text-gdc-muted">{entityLabel(row)}</td>
                    <td className="px-3 py-2">
                      <span
                        className={cn(
                          'inline-flex rounded border px-2 py-0.5 text-xs font-medium',
                          resultBadgeClass(row.result),
                        )}
                      >
                        {row.result}
                      </span>
                    </td>
                    <td className="max-w-md truncate px-3 py-2" title={row.summary || ''}>
                      {row.summary || '—'}
                      {changedFieldLabels(row).length > 0 && (
                        <div className="mt-1 whitespace-normal text-xs text-slate-600 dark:text-gdc-muted">
                          Changed: {changedFieldLabels(row).join(', ')}
                        </div>
                      )}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
        <div className="mt-3 flex flex-wrap items-center justify-between gap-3 text-xs text-slate-600 dark:text-gdc-muted">
          <p className="flex items-center gap-2">
            <ClipboardList className="h-3.5 w-3.5" />
            Showing {pageStart}-{pageEnd} of {total} entries
          </p>
          <div className="flex items-center gap-2">
            <button
              type="button"
              className={gdcUi.secondaryBtn}
              disabled={!canPrev}
              onClick={() => void load(Math.max(0, offset - PAGE_SIZE), applied)}
              data-testid="audit-logs-prev"
            >
              Previous
            </button>
            <button
              type="button"
              className={gdcUi.secondaryBtn}
              disabled={!canNext}
              onClick={() => void load(offset + PAGE_SIZE, applied)}
              data-testid="audit-logs-next"
            >
              Next
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
