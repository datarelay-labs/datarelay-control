import { Loader2, RefreshCw, Shield } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'
import {
  fetchStreamProtectionRules,
  fetchStreamProtectionSummary,
  patchProtectionRule,
  type ProtectionMode,
  type ProtectionRule,
  type StreamProtectionSummaryResponse,
} from '../../api/gdcProtection'
import {
  fetchRouteProtectionEffective,
  fetchRouteProtectionRules,
  patchRouteProtectionRule,
  type RouteProtectionEffective,
  type RouteProtectionRule,
} from '../../api/gdcRouteProtection'
import { fetchStreamGovernance, type GovernanceRouteOverride } from '../../api/gdcStreamGovernance'
import { searchRuntimeDeliveryLogs } from '../../api/gdcRuntime'
import { notifyStreamGovernanceChanged } from '../../lib/stream-governance-events'
import { compatibleGovernancePreload } from '../../lib/stream-governance-snapshot'
import { SCHEMA_DRIFT_POLICY_LOG_DRILLDOWN_STAGES } from '../logs/delivery-log-stages'
import {
  formatAutoProtectActivityTime,
  parseAutoProtectActivityLogs,
  type AutoProtectActivityEntry,
} from '../../lib/auto-protect-activity'
import { protectionRuleOrigin } from '../../lib/protection-rule-origin'
import { cn } from '../../lib/utils'
import { opTable, opTd, opTh, opThRow, opTr } from '../dashboard/widgets/operational-table-styles'
import { formatTimestampWithResolvedTimezone } from '../../lib/platform-timestamps'
import { formatApiErrorMessage } from '../../lib/api-error-message'

const MODES: ProtectionMode[] = ['full_mask', 'partial_mask', 'hash', 'tokenization', 'drop_field']

function modeLabel(mode: string): string {
  switch (mode) {
    case 'full_mask':
      return 'Mask (full)'
    case 'partial_mask':
      return 'Mask (partial)'
    case 'hash':
      return 'Hash'
    case 'tokenization':
      return 'Tokenize'
    case 'drop_field':
      return 'Remove field'
    default:
      return mode
  }
}

const OVERRIDE_ACTION_LABEL: Record<string, string> = {
  audit: 'Audit only',
  mask_full: 'Mask (full)',
  mask_partial: 'Mask (partial)',
  tokenize: 'Tokenize',
  hash: 'Hash',
  drop_field: 'Remove field',
}

/** Overrides of one Route, which Edit Stream keeps in the Stream's Data Protection document (BFS F-1410). */
function overridesOfRoute(
  governance: Awaited<ReturnType<typeof fetchStreamGovernance>>,
  routeId: number,
): GovernanceRouteOverride[] {
  if (!governance) return []
  const nested = (governance.rules ?? []).flatMap((rule) =>
    (rule.route_overrides ?? []).map((item) => ({ ...item, field_path: item.field_path ?? rule.field_path })),
  )
  const seen = new Set<string>()
  return [...nested, ...(governance.route_overrides ?? [])].filter((item) => {
    if (item.route_id !== routeId || !item.enabled) return false
    const key = `${item.field_path ?? ''}`
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
}

export function ProtectionPanel({
  streamId,
  routeId,
  canOperate,
  onEffectiveChange,
  initialSummary,
  initialEffective,
}: {
  streamId: number
  routeId?: number
  canOperate: boolean
  onEffectiveChange?: (effective: RouteProtectionEffective | null) => void
  initialSummary?: StreamProtectionSummaryResponse | null
  initialEffective?: RouteProtectionEffective | null
}) {
  const isRouteScope = routeId != null
  const preload = !isRouteScope ? compatibleGovernancePreload(streamId, initialSummary) : undefined
  const preloadRef = useRef(preload)
  preloadRef.current = preload
  const effectivePreload =
    isRouteScope && routeId != null && initialEffective != null && initialEffective.route_id === routeId
      ? initialEffective
      : undefined
  const effectivePreloadRef = useRef(effectivePreload)
  effectivePreloadRef.current = effectivePreload
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [summary, setSummary] = useState<StreamProtectionSummaryResponse | null>(preload ?? null)
  const [routeEffective, setRouteEffective] = useState<RouteProtectionEffective | null>(effectivePreload ?? null)
  const [rules, setRules] = useState<Array<ProtectionRule | RouteProtectionRule>>([])
  const [routeOverrides, setRouteOverrides] = useState<GovernanceRouteOverride[]>([])
  const [autoProtectActivity, setAutoProtectActivity] = useState<AutoProtectActivityEntry[]>([])
  const [actionBusy, setActionBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)

  useEffect(() => {
    if (preload != null) setSummary(preload)
  }, [preload])

  const load = useCallback(async (opts?: { skipSummary?: boolean; skipEffective?: boolean }) => {
    setLoading(true)
    setError(null)
    try {
      if (isRouteScope) {
        const skipEffective = opts?.skipEffective === true && effectivePreloadRef.current != null
        const [r, effective, governance, logs] = await Promise.all([
          fetchRouteProtectionRules(routeId),
          skipEffective ? Promise.resolve(effectivePreloadRef.current) : fetchRouteProtectionEffective(routeId),
          fetchStreamGovernance(streamId),
          searchRuntimeDeliveryLogs({
            stream_id: streamId,
            route_id: routeId,
            stage: SCHEMA_DRIFT_POLICY_LOG_DRILLDOWN_STAGES.autoProtectApplied,
            window: '24h',
            limit: 20,
          }),
        ])
        onEffectiveChange?.(effective)
        setRouteEffective(effective)
        setRouteOverrides(overridesOfRoute(governance, routeId))
        const routeRules = r?.rules ?? []
        setRules(routeRules)
        const enabled = routeRules.filter((rule) => rule.enabled)
        setSummary({
          stream_id: streamId,
          protection_enabled: r?.protection_enabled ?? true,
          enabled_rule_count: enabled.length,
          disabled_rule_count: routeRules.length - enabled.length,
          full_mask_count: enabled.filter((x) => x.protection_mode === 'full_mask').length,
          partial_mask_count: enabled.filter((x) => x.protection_mode === 'partial_mask').length,
          hash_count: enabled.filter((x) => x.protection_mode === 'hash').length,
          tokenization_count: enabled.filter((x) => x.protection_mode === 'tokenization').length,
          vault_entry_count: 0,
          by_mode: {
            full_mask: enabled.filter((x) => x.protection_mode === 'full_mask').length,
            partial_mask: enabled.filter((x) => x.protection_mode === 'partial_mask').length,
            hash: enabled.filter((x) => x.protection_mode === 'hash').length,
            tokenization: enabled.filter((x) => x.protection_mode === 'tokenization').length,
          },
          by_class: { secret: 0, pii: 0, security_metadata: 0 },
          total_rules: routeRules.length,
          total_protected_events: 0,
          total_protected_fields: 0,
          last_protected_at: null,
          protection_rules: routeRules.length,
          protected_events: 0,
          protected_fields: 0,
        })
        setAutoProtectActivity(parseAutoProtectActivityLogs(logs?.logs ?? []).slice(0, 10))
        if (r == null) setError('Protection APIs unavailable.')
        return
      }

      const skipSummary = opts?.skipSummary === true
      if (skipSummary) {
        const [r, logs] = await Promise.all([
          fetchStreamProtectionRules(streamId),
          searchRuntimeDeliveryLogs({
            stream_id: streamId,
            stage: SCHEMA_DRIFT_POLICY_LOG_DRILLDOWN_STAGES.autoProtectApplied,
            window: '24h',
            limit: 20,
          }),
        ])
        setRules(r?.rules ?? [])
        setAutoProtectActivity(parseAutoProtectActivityLogs(logs?.logs ?? []).slice(0, 10))
        if (preloadRef.current == null && r == null) {
          setError('Protection APIs unavailable.')
        }
        return
      }

      const [s, r, logs] = await Promise.all([
        fetchStreamProtectionSummary(streamId),
        fetchStreamProtectionRules(streamId),
        searchRuntimeDeliveryLogs({
          stream_id: streamId,
          stage: SCHEMA_DRIFT_POLICY_LOG_DRILLDOWN_STAGES.autoProtectApplied,
          window: '24h',
          limit: 20,
        }),
      ])
      setSummary(s)
      setRules(r?.rules ?? [])
      setAutoProtectActivity(parseAutoProtectActivityLogs(logs?.logs ?? []).slice(0, 10))
      if (s == null && r == null) {
        setError('Protection APIs unavailable.')
      }
    } catch (e) {
      setError(formatApiErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }, [isRouteScope, onEffectiveChange, routeId, streamId])

  useEffect(() => {
    const skipSummary = !isRouteScope && preloadRef.current != null
    const skipEffective = isRouteScope && effectivePreloadRef.current != null
    void load({ skipSummary, skipEffective })
  }, [streamId, routeId, isRouteScope, load])

  async function onToggleEnabled(rule: ProtectionRule | RouteProtectionRule) {
    if (!canOperate) return
    setActionBusy(true)
    setMessage(null)
    try {
      if (isRouteScope) {
        await patchRouteProtectionRule(routeId, rule.id, { enabled: !rule.enabled })
      } else {
        await patchProtectionRule(streamId, rule.id, { enabled: !rule.enabled })
      }
      setMessage('Rule updated.')
      await load()
      if (!isRouteScope) notifyStreamGovernanceChanged(streamId)
    } catch (e) {
      setMessage(formatApiErrorMessage(e))
    } finally {
      setActionBusy(false)
    }
  }

  async function onModeChange(rule: ProtectionRule | RouteProtectionRule, mode: ProtectionMode) {
    if (!canOperate || rule.protection_mode === mode) return
    setActionBusy(true)
    setMessage(null)
    try {
      if (isRouteScope) {
        await patchRouteProtectionRule(routeId, rule.id, { protection_mode: mode })
      } else {
        await patchProtectionRule(streamId, rule.id, { protection_mode: mode })
      }
      setMessage('Mode updated.')
      await load()
      if (!isRouteScope) notifyStreamGovernanceChanged(streamId)
    } catch (e) {
      setMessage(formatApiErrorMessage(e))
    } finally {
      setActionBusy(false)
    }
  }

  const protectionOn = summary?.protection_enabled ?? true

  return (
    <section
      className="rounded-xl border border-slate-200/90 bg-white p-3 dark:border-gdc-border dark:bg-gdc-card"
      aria-label="Protection"
      data-testid="protection-summary"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="inline-flex items-center gap-1.5 text-[13px] font-semibold text-slate-900 dark:text-slate-100">
          <Shield className="h-4 w-4 text-indigo-600 dark:text-indigo-400" aria-hidden />
          Protection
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

      {!protectionOn ? (
        <p className="mt-2 text-[11px] text-slate-500 dark:text-gdc-muted" role="status">
          Protection engine disabled (GDC_PROTECTION_ENABLED=false)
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

      <p className="mt-3 text-[11px] font-semibold text-slate-700 dark:text-slate-200">Protection metrics</p>
      <dl className="mt-1 grid grid-cols-2 gap-2 text-[11px] sm:grid-cols-4" data-testid="protection-metrics">
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Protection rules</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100">
            {summary?.protection_rules ?? summary?.total_rules ?? '—'}
          </dd>
        </div>
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Protected events</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100">
            {summary?.protected_events ?? summary?.total_protected_events ?? '—'}
          </dd>
        </div>
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Protected fields</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100">
            {summary?.protected_fields ?? summary?.total_protected_fields ?? '—'}
          </dd>
        </div>
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Last protected</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100">
            {summary?.last_protected_at
              ? formatTimestampWithResolvedTimezone(summary.last_protected_at)
              : '—'}
          </dd>
        </div>
      </dl>

      <dl className="mt-3 grid grid-cols-2 gap-2 text-[11px] sm:grid-cols-5">
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Enabled rules</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100">{summary?.enabled_rule_count ?? '—'}</dd>
        </div>
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Mask (full)</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100">{summary?.full_mask_count ?? '—'}</dd>
        </div>
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Mask (partial)</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100">{summary?.partial_mask_count ?? '—'}</dd>
        </div>
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Hash</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100">{summary?.hash_count ?? '—'}</dd>
        </div>
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Disabled</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100">{summary?.disabled_rule_count ?? '—'}</dd>
        </div>
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Tokenization</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100">{summary?.tokenization_count ?? '—'}</dd>
        </div>
        <div>
          <dt className="text-slate-500 dark:text-gdc-muted">Vault entries</dt>
          <dd className="font-semibold text-slate-900 dark:text-slate-100" data-testid="protection-vault-entries">
            {summary?.vault_entry_count ?? '—'}
          </dd>
        </div>
      </dl>

      <div className="mt-3" data-testid="recent-auto-protect-activity">
        <p className="text-[11px] font-semibold text-slate-700 dark:text-slate-200">Recent Auto Protect Activity</p>
        {autoProtectActivity.length === 0 ? (
          <p className="mt-1 text-[11px] text-slate-500 dark:text-gdc-muted" role="status">
            {loading ? 'Loading…' : 'No recent auto protect activity.'}
          </p>
        ) : (
          <ul className="mt-1 space-y-1.5">
            {autoProtectActivity.map((entry) => (
              <li
                key={entry.id}
                className="rounded-md border border-slate-100 bg-slate-50/80 px-2 py-1.5 dark:border-gdc-border dark:bg-gdc-elevated/60"
                data-testid={`auto-protect-activity-${entry.id}`}
              >
                <p className="font-mono text-[10px] tabular-nums text-slate-500 dark:text-gdc-muted">
                  {formatAutoProtectActivityTime(entry.timeIso)}
                </p>
                <p className="font-mono text-[10px] text-slate-900 dark:text-slate-100">{entry.fieldPath}</p>
                <p className="text-[10px] font-medium text-indigo-800 dark:text-indigo-200">{entry.protectionMode}</p>
              </li>
            ))}
          </ul>
        )}
      </div>

      {isRouteScope && routeOverrides.length > 0 ? (
        <div
          className="mt-3 rounded-md border border-violet-200/80 bg-violet-500/[0.05] px-3 py-2 text-[11px] text-slate-700 dark:border-violet-500/30 dark:text-slate-200"
          data-testid="route-protection-overrides"
        >
          <p className="font-semibold">Overrides of this Route from Edit Stream &gt; Data Protection</p>
          <ul className="mt-1 space-y-0.5">
            {routeOverrides.map((item) => (
              <li key={item.override_key ?? item.field_path ?? ''}>
                <span className="font-mono text-[10px]">{item.field_path}</span>
                {item.protection_action ? ` · ${OVERRIDE_ACTION_LABEL[item.protection_action] ?? item.protection_action}` : ''}
                {item.delivery_behavior ? ` · delivery: ${item.delivery_behavior}` : ''}
              </li>
            ))}
          </ul>
          <p className="mt-1 text-slate-500 dark:text-gdc-muted">They replace the Stream rule for the same field. Change them in Edit Stream.</p>
        </div>
      ) : null}

      <div className="mt-3 overflow-x-auto" data-testid="protection-rules-table">
        <table className={opTable}>
          <thead>
            <tr className={opThRow}>
              <th className={opTh}>Path</th>
              <th className={opTh}>Class</th>
              <th className={opTh}>Mode</th>
              <th className={opTh}>Origin</th>
              <th className={opTh}>Enabled</th>
              {canOperate ? <th className={opTh}>Actions</th> : null}
            </tr>
          </thead>
          <tbody>
            {rules.length === 0 ? (
              <tr className={opTr}>
                <td
                  className={cn(opTd, 'text-slate-500 dark:text-gdc-muted')}
                  colSpan={canOperate ? 6 : 5}
                >
                  {loading ? 'Loading…' : routeEffective && routeEffective.rule_count > 0 ? 'No route-local protection rules. Effective ' + routeEffective.processing_status + ' configuration applies from ' + routeEffective.persisted_source + ' scope (' + routeEffective.rule_count + ' rule(s)).' : 'No protection rules.'}
                </td>
              </tr>
            ) : (
              rules.map((rule) => (
                <tr key={rule.id} className={opTr} data-testid={`protection-rule-row-${rule.id}`}>
                  <td className={cn(opTd, 'font-mono text-[10px]')}>{rule.field_path}</td>
                  <td className={opTd}>{rule.sensitivity_class}</td>
                  <td className={opTd}>
                    {canOperate ? (
                      <select
                        className="rounded border border-slate-200/90 bg-white px-1 py-0.5 text-[10px] dark:border-gdc-border dark:bg-gdc-card"
                        value={rule.protection_mode}
                        disabled={actionBusy}
                        onChange={(e) => void onModeChange(rule, e.target.value as ProtectionMode)}
                      >
                        {MODES.map((m) => (
                          <option key={m} value={m}>
                            {modeLabel(m)}
                          </option>
                        ))}
                      </select>
                    ) : (
                      modeLabel(rule.protection_mode)
                    )}
                  </td>
                  <td className={opTd} data-testid={`protection-rule-origin-${rule.id}`}>
                    {protectionRuleOrigin(rule.source_finding_id)}
                  </td>
                  <td className={opTd}>{rule.enabled ? 'Yes' : 'No'}</td>
                  {canOperate ? (
                    <td className={opTd}>
                      <button
                        type="button"
                        disabled={actionBusy}
                        onClick={() => void onToggleEnabled(rule)}
                        className="rounded border border-slate-200/90 px-2 py-0.5 text-[10px] font-semibold hover:bg-slate-50 disabled:opacity-50 dark:border-gdc-border dark:hover:bg-gdc-rowHover"
                      >
                        {rule.enabled ? 'Disable' : 'Enable'}
                      </button>
                    </td>
                  ) : null}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </section>
  )
}
