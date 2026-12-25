import {
  AlertCircle,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
  LayoutGrid,
  List,
  Loader2,
  MoreHorizontal,
  Plus,
  RefreshCw,
  Search,
  X,
} from 'lucide-react'
import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { newStreamPath, streamEditWizardStepPath } from '../../config/nav-paths'
import {
  createDestination,
  deleteDestination,
  fetchDestinationDeleteImpact,
  isDestinationStaleWriteError,
  previewTestDestination,
  testDestination,
  updateDestination,
  updateDestinationWithFreshToken,
  type DestinationDeleteImpact,
  type DestinationListItem,
  type DestinationWritePayload,
  type DestinationTestResult,
} from '../../api/gdcDestinations'
import { isDestinationFormDirty } from './destination-form-dirty'
import { useDestinationsOverviewData, type DestinationOverviewRow } from './use-destinations-overview-data'
import { formatApiErrorMessage } from '../../lib/api-error-message'
import { formatOperationalRate } from '../../lib/observability-format'
import type { DestinationUiHealth } from './destination-runtime-metrics'
import type { StreamsMetricsWindow } from '../../constants/streamConsoleFilters'
import { streamsTimeRangeLabel } from '../../constants/streamConsoleFilters'
import {
  loadStreamsAutoRefresh,
  loadStreamsTimeRange,
  persistStreamsAutoRefresh,
  persistStreamsTimeRange,
  type StreamsAutoRefreshOption,
} from '../../localPreferences'
import { destinationDetailPath } from '../../config/nav-paths'
import { cn } from '../../lib/utils'
import { useSessionCapabilities } from '../../lib/rbac'
import { DangerousActionDialog } from '../ui/dangerous-action-dialog'
import { HelpTooltip } from '../ui/help-tooltip'
import { HELP_COPY } from '../ui/help-tooltip-copy'
import { PagePurposeHeader, type PageHelpContent } from '../ui/page-purpose-header'
import { computeDestinationsKpi } from './destination-kpi-strip'
import { DestinationsHealthOverview } from './destinations-health-overview'
import { DestinationDetailDrawer, type LastTestResult } from './destination-detail-drawer'
import { DestinationCardView } from './destination-card-view'
import {
  CapacityCell,
  CapacityGaugePreviewCard,
  DonutChart,
  HealthBadge,
  QueueDepthCell,
  extractCapacityConfig,
} from './destination-mini-charts'
import { formatTimestampWithResolvedTimezone } from '../../lib/platform-timestamps'

const DESTINATIONS_HELP: PageHelpContent = {
  docsHref: '/help/delivery',
  title: 'Destinations',
  intro:
    'Destinations are reusable delivery endpoints. Routes connect a Stream to a Destination and own destination-specific delivery and processing behavior.',
  sections: [
    {
      title: 'Destination vs Route',
      bullets: [
        'Destination: where DataRelay sends data, such as a SIEM, syslog receiver, webhook, or archive endpoint.',
        'Route: the path from one Stream to one Destination, including destination-specific processing and failure behavior.',
        'One Destination can receive data from multiple Streams through separate Routes.',
      ],
    },
    {
      title: 'What should I watch?',
      body: 'Start with health, current EPS, configured capacity when available, delivery success, and connected Routes. Open a Destination when capacity or delivery posture needs diagnosis.',
    },
    {
      title: 'What should I do next?',
      body: 'Create a Destination when you need a new delivery endpoint. Then attach it to a Stream through a Route rather than creating a duplicate Stream for destination-specific behavior.',
    },
  ],
}

// ─── Form state ───────────────────────────────────────────────────────────────

type WebhookPayloadMode = 'SINGLE_EVENT_OBJECT' | 'BATCH_JSON_ARRAY'
type TlsVerifyMode = 'strict' | 'insecure_skip_verify'

function normalizeWebhookPayloadMode(raw: unknown): WebhookPayloadMode {
  if (raw === 'BATCH_JSON_ARRAY') return 'BATCH_JSON_ARRAY'
  return 'SINGLE_EVENT_OBJECT'
}

function normalizeTlsVerifyMode(raw: unknown): TlsVerifyMode {
  if (raw === 'insecure_skip_verify') return 'insecure_skip_verify'
  return 'strict'
}

type FormState = {
  name: string
  destination_type: DestinationListItem['destination_type']
  host: string
  port: string
  url: string
  webhookPayloadMode: WebhookPayloadMode
  webhookTimeout: string
  enabled: boolean
  tlsVerifyMode: TlsVerifyMode
  tlsCaCertPath: string
  tlsClientCertPath: string
  tlsClientKeyPath: string
  tlsServerName: string
  tlsConnectTimeout: string
  tlsWriteTimeout: string
  /**
   * Stored config keys this form has no control for (webhook `headers`, `formatter_config`, ...).
   * They are sent back unchanged on save so editing an unrelated field never deletes them
   * (F-137). Secret values arrive masked and the API restores the stored value for the mask.
   */
  extraConfig: Record<string, unknown>
  /** Destination type `extraConfig` belongs to; it is dropped when the type is changed. */
  extraConfigType: DestinationListItem['destination_type'] | null
  // Capacity & Monitoring
  capacityLimitEps: string    // '' = no value set; ignored when capacityUnlimited
  capacityUnlimited: boolean  // true → no capacity limit (capacity_limit_eps = null)
  capacityWarningPct: string  // 1–99, default '70'
  capacityCriticalPct: string // 1–100, default '85'
}

type SheetMode = 'closed' | 'create' | 'edit'

const INITIAL_FORM: FormState = {
  name: '',
  destination_type: 'SYSLOG_UDP',
  host: '',
  port: '514',
  url: '',
  webhookPayloadMode: 'SINGLE_EVENT_OBJECT',
  webhookTimeout: '10',
  enabled: true,
  tlsVerifyMode: 'strict',
  tlsCaCertPath: '',
  tlsClientCertPath: '',
  tlsClientKeyPath: '',
  tlsServerName: '',
  tlsConnectTimeout: '5',
  tlsWriteTimeout: '5',
  extraConfig: {},
  extraConfigType: null,
  capacityLimitEps: '',
  capacityUnlimited: false,
  capacityWarningPct: '70',
  capacityCriticalPct: '85',
}

/** Config keys owned by the destination form; every other stored key is preserved on save. */
const FORM_MANAGED_CONFIG_KEYS = new Set([
  'url',
  'payload_mode',
  'host',
  'port',
  'protocol',
  'tls_enabled',
  'tls_verify_mode',
  'tls_ca_cert_path',
  'tls_client_cert_path',
  'tls_client_key_path',
  'tls_server_name',
  'connect_timeout',
  'write_timeout',
])

const MASKED_HEADER_PLACEHOLDER = '********'
/** RFC 9110 token characters allowed in an HTTP header name. */
const HEADER_NAME_RE = /^[!#$%&'*+.^_`|~0-9A-Za-z-]+$/

function extractExtraConfig(cfg: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(cfg)) {
    if (!FORM_MANAGED_CONFIG_KEYS.has(key)) out[key] = value
  }
  return out
}

function extraConfigHeaders(form: FormState): Record<string, unknown> {
  const raw = form.extraConfig.headers
  return raw != null && typeof raw === 'object' && !Array.isArray(raw) ? (raw as Record<string, unknown>) : {}
}

/** Unmanaged keys to send, or none when the destination type was changed in the form. */
function preservedExtraConfig(form: FormState, forProbe: boolean): Record<string, unknown> {
  if (form.extraConfigType !== form.destination_type) return {}
  const out: Record<string, unknown> = { ...form.extraConfig }
  if (forProbe && 'headers' in out) {
    // The unsaved-form probe has no stored row to restore masked values from; never send the
    // placeholder as if it were the real header value.
    const kept = Object.fromEntries(
      Object.entries(extraConfigHeaders(form)).filter(([, v]) => v !== MASKED_HEADER_PLACEHOLDER),
    )
    if (Object.keys(kept).length > 0) out.headers = kept
    else delete out.headers
  }
  return out
}

function defaultPortFor(type: DestinationListItem['destination_type']): string {
  if (type === 'SYSLOG_TLS') return '6514'
  return '514'
}

function buildTargetSummary(row: DestinationListItem): string {
  if (row.destination_type === 'WEBHOOK_POST') {
    return String(row.config_json.url ?? '-')
  }
  const host = String(row.config_json.host ?? '-')
  const port = String(row.config_json.port ?? '-')
  const proto =
    row.destination_type === 'SYSLOG_TLS' ? 'tls' : row.destination_type === 'SYSLOG_TCP' ? 'tcp' : 'udp'
  return `${host}:${port} / ${proto}`
}

function buildCapacityRateLimitJson(form: FormState): Record<string, unknown> {
  const warningPct = Math.max(1, Math.min(99, parseInt(form.capacityWarningPct) || 70))
  const criticalPct = Math.max(1, Math.min(100, parseInt(form.capacityCriticalPct) || 85))
  const rl: Record<string, unknown> = {
    capacity_unit: 'EPS',
    capacity_warning_threshold_pct: warningPct,
    capacity_critical_threshold_pct: criticalPct,
  }
  if (!form.capacityUnlimited && form.capacityLimitEps.trim() !== '') {
    const eps = parseFloat(form.capacityLimitEps)
    if (Number.isFinite(eps) && eps >= 1) rl.capacity_limit_eps = eps
  }
  return rl
}

function payloadFromForm(form: FormState, options: { forProbe?: boolean } = {}): DestinationWritePayload {
  const rate_limit_json = buildCapacityRateLimitJson(form)
  const extra = preservedExtraConfig(form, options.forProbe === true)

  if (form.destination_type === 'WEBHOOK_POST') {
    return {
      name: form.name.trim(),
      destination_type: 'WEBHOOK_POST',
      enabled: form.enabled,
      config_json: { ...extra, url: form.url.trim(), payload_mode: form.webhookPayloadMode, timeout_seconds: Number(form.webhookTimeout) },
      rate_limit_json,
    }
  }
  if (form.destination_type === 'SYSLOG_TLS') {
    const cfg: Record<string, unknown> = {
      ...extra,
      host: form.host.trim(),
      port: Number(form.port),
      tls_enabled: true,
      tls_verify_mode: form.tlsVerifyMode,
    }
    if (form.tlsCaCertPath.trim()) cfg.tls_ca_cert_path = form.tlsCaCertPath.trim()
    if (form.tlsClientCertPath.trim()) cfg.tls_client_cert_path = form.tlsClientCertPath.trim()
    if (form.tlsClientKeyPath.trim()) cfg.tls_client_key_path = form.tlsClientKeyPath.trim()
    if (form.tlsServerName.trim()) cfg.tls_server_name = form.tlsServerName.trim()
    if (form.tlsConnectTimeout.trim()) cfg.connect_timeout = Number(form.tlsConnectTimeout)
    if (form.tlsWriteTimeout.trim()) cfg.write_timeout = Number(form.tlsWriteTimeout)
    return {
      name: form.name.trim(),
      destination_type: 'SYSLOG_TLS',
      enabled: form.enabled,
      config_json: cfg,
      rate_limit_json,
    }
  }
  return {
    name: form.name.trim(),
    destination_type: form.destination_type,
    enabled: form.enabled,
    config_json: {
      ...extra,
      host: form.host.trim(),
      port: Number(form.port),
      protocol: form.destination_type === 'SYSLOG_TCP' ? 'tcp' : 'udp',
    },
    rate_limit_json,
  }
}

function formFromRow(row: DestinationListItem): FormState {
  const cfg = row.config_json || {}
  const { limitEps, thresholds } = extractCapacityConfig(row)
  return {
    name: row.name,
    destination_type: row.destination_type,
    host: String(cfg.host ?? ''),
    port: String(cfg.port ?? defaultPortFor(row.destination_type)),
    url: String(cfg.url ?? ''),
    webhookPayloadMode: normalizeWebhookPayloadMode(cfg.payload_mode),
    webhookTimeout: row.destination_type === 'WEBHOOK_POST' && cfg.timeout_seconds != null ? String(cfg.timeout_seconds) : '10',
    enabled: row.enabled,
    tlsVerifyMode: normalizeTlsVerifyMode(cfg.tls_verify_mode),
    tlsCaCertPath: String(cfg.tls_ca_cert_path ?? ''),
    tlsClientCertPath: String(cfg.tls_client_cert_path ?? ''),
    tlsClientKeyPath: String(cfg.tls_client_key_path ?? ''),
    tlsServerName: String(cfg.tls_server_name ?? ''),
    tlsConnectTimeout: cfg.connect_timeout != null ? String(cfg.connect_timeout) : '5',
    tlsWriteTimeout: cfg.write_timeout != null ? String(cfg.write_timeout) : '5',
    extraConfig: extractExtraConfig(cfg),
    extraConfigType: row.destination_type,
    capacityLimitEps: limitEps != null ? String(limitEps) : '',
    capacityUnlimited: limitEps == null,
    capacityWarningPct: String(thresholds.warningPct),
    capacityCriticalPct: String(thresholds.criticalPct),
  }
}


function formatEps(eps: number | null): string {
  return formatOperationalRate(eps)
}


function protocolLabel(form: FormState): string {
  if (form.destination_type === 'WEBHOOK_POST') {
    const url = form.url.trim().toLowerCase()
    return url.startsWith('https://') ? 'HTTPS POST' : url.startsWith('http://') ? 'HTTP POST' : 'HTTP(S) POST'
  }
  if (form.destination_type === 'SYSLOG_TLS') return 'TCP + TLS'
  if (form.destination_type === 'SYSLOG_TCP') return 'TCP'
  return 'UDP'
}

function validateTransportForm(form: FormState): string | null {
  if (form.destination_type === 'SYSLOG_TLS' && Boolean(form.tlsClientCertPath.trim()) !== Boolean(form.tlsClientKeyPath.trim())) {
    return 'Client certificate and client key paths must be provided together.'
  }
  if (form.destination_type === 'WEBHOOK_POST' && (!form.webhookTimeout.trim() || !Number.isFinite(Number(form.webhookTimeout)) || Number(form.webhookTimeout) < 1)) {
    return 'Webhook timeout must be a finite number of at least 1 second.'
  }
  return null
}

function validateCapacityForm(form: FormState): string | null {
  if (!form.capacityUnlimited && form.capacityLimitEps.trim() !== '') {
    const eps = parseFloat(form.capacityLimitEps)
    if (!Number.isFinite(eps) || eps < 1 || eps > 1_000_000) {
      return 'Maximum Throughput must be between 1 and 1,000,000 EPS.'
    }
  }
  const warning = parseInt(form.capacityWarningPct)
  const critical = parseInt(form.capacityCriticalPct)
  if (isNaN(warning) || warning < 1 || warning > 99) {
    return 'Warning Threshold must be between 1 and 99.'
  }
  if (isNaN(critical) || critical < 1 || critical > 100) {
    return 'Critical Threshold must be between 1 and 100.'
  }
  if (warning >= critical) {
    return 'Warning Threshold must be less than Critical Threshold.'
  }
  return null
}

type TestBottomToast = {
  udp?: boolean
  destinationName: string
  success: boolean
  message: string
  latencyMs: number
  tlsDetail?: {
    verifyMode?: string
    negotiatedVersion?: string | null
    cipher?: string | null
    serverName?: string
  } | null
}

function extractTlsDetail(detail: Record<string, unknown> | null | undefined): TestBottomToast['tlsDetail'] {
  if (!detail || typeof detail !== 'object') return null
  if (detail.protocol !== 'tls') return null
  return {
    verifyMode: typeof detail.verify_mode === 'string' ? detail.verify_mode : undefined,
    negotiatedVersion:
      typeof detail.negotiated_tls_version === 'string'
        ? detail.negotiated_tls_version
        : detail.negotiated_tls_version == null
          ? null
          : String(detail.negotiated_tls_version),
    cipher:
      typeof detail.cipher === 'string'
        ? detail.cipher
        : detail.cipher == null
          ? null
          : String(detail.cipher),
    serverName: typeof detail.server_name === 'string' ? detail.server_name : undefined,
  }
}

// ─── Type badge ───────────────────────────────────────────────────────────────

const TYPE_BADGE: Record<string, string> = {
  SYSLOG_UDP: 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-600 dark:bg-slate-800/60 dark:text-slate-300',
  SYSLOG_TCP: 'border-sky-300 bg-sky-50 text-sky-800 dark:border-sky-500/40 dark:bg-sky-500/10 dark:text-sky-300',
  SYSLOG_TLS: 'border-amber-300 bg-amber-50 text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/10 dark:text-amber-300',
  WEBHOOK_POST: 'border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-500/40 dark:bg-emerald-500/10 dark:text-emerald-300',
}

function TypeBadge({ type }: { type: string }) {
  return (
    <span className={cn('inline-flex rounded-md border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide', TYPE_BADGE[type] ?? 'border-slate-300 bg-slate-100 text-slate-600 dark:border-slate-600 dark:bg-slate-700/30 dark:text-slate-400')}>
      {type.replace('_', ' ')}
    </span>
  )
}

// ─── Row kebab menu ───────────────────────────────────────────────────────────

function RowKebabMenu({
  row,
  onOpenDetail,
  onEdit,
  onTest,
  onToggleEnabled,
  onDelete,
  testBusy,
  actionBusy,
  canEdit,
  canTest,
}: {
  row: DestinationOverviewRow
  onOpenDetail: () => void
  onEdit: () => void
  onTest: () => void
  onToggleEnabled: (next: boolean) => void
  onDelete: () => void
  testBusy: boolean
  actionBusy: boolean
  canEdit: boolean
  canTest: boolean
}) {
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    function handle(e: MouseEvent) {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', handle)
    return () => document.removeEventListener('mousedown', handle)
  }, [open])

  const items: Array<{ label: string; action: () => void; disabled?: boolean; danger?: boolean }> = [
    { label: 'Open detail', action: onOpenDetail },
    ...(canEdit ? [{ label: 'Edit', action: onEdit, disabled: !row.enabled }] : []),
    ...(canTest ? [{ label: testBusy ? 'Testing…' : 'Test delivery', action: onTest, disabled: testBusy }] : []),
    ...(canEdit ? [
      { label: row.enabled ? 'Disable' : 'Enable', action: () => onToggleEnabled(!row.enabled), disabled: actionBusy },
      { label: 'Delete', action: onDelete, danger: true },
    ] : []),
  ]

  return (
    <div ref={ref} className="relative">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-label={`Destination actions for ${row.name}`}
        className="flex h-7 w-7 items-center justify-center rounded-md border border-slate-200/80 dark:border-gdc-border text-slate-400 hover:border-slate-500 hover:text-slate-800 dark:text-slate-200"
      >
        <MoreHorizontal className="h-3.5 w-3.5" />
      </button>
      {open && (
        <div className="absolute right-0 top-8 z-30 min-w-[150px] rounded-lg border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section py-1 shadow-xl">
          {items.map(({ label, action, danger, disabled }) => (
            <button
              key={label}
              type="button"
              disabled={disabled}
              onClick={() => { setOpen(false); action() }}
              className={cn(
                'block w-full px-3 py-1.5 text-left text-[12px] hover:bg-slate-100 dark:hover:bg-gdc-elevated disabled:opacity-50 disabled:cursor-not-allowed',
                danger ? 'text-red-400 hover:text-red-300' : 'text-slate-700 dark:text-slate-300 hover:text-slate-900 dark:text-slate-50'
              )}
            >
              {label}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

// ─── Pagination ───────────────────────────────────────────────────────────────

const PAGE_SIZE_OPTIONS = [10, 25, 50] as const
type PageSize = (typeof PAGE_SIZE_OPTIONS)[number]

function Pagination({
  total,
  page,
  pageSize,
  onPage,
  onPageSize,
}: {
  total: number
  page: number
  pageSize: PageSize
  onPage: (p: number) => void
  onPageSize: (s: PageSize) => void
}) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize))
  const from = total === 0 ? 0 : (page - 1) * pageSize + 1
  const to = Math.min(page * pageSize, total)

  return (
    <div className="flex items-center justify-between px-3 py-2 text-[11px] text-slate-600 dark:text-gdc-muted">
      <div className="flex items-center gap-2">
        <span>Rows per page</span>
        <select
          aria-label="Rows per page"
          value={pageSize}
          onChange={(e) => { onPageSize(Number(e.target.value) as PageSize); onPage(1) }}
          className="rounded border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-1.5 py-0.5 text-[11px] text-slate-700 dark:text-slate-300"
        >
          {PAGE_SIZE_OPTIONS.map((s) => (
            <option key={s} value={s}>{s}</option>
          ))}
        </select>
      </div>
      <div className="flex items-center gap-1">
        <span className="mr-2">{from}–{to} of {total}</span>
        <button type="button" aria-label="First page" disabled={page <= 1} onClick={() => onPage(1)} className="rounded p-1 hover:bg-slate-100 dark:hover:bg-gdc-elevated disabled:opacity-30">
          <ChevronsLeft className="h-3.5 w-3.5" />
        </button>
        <button type="button" aria-label="Previous page" disabled={page <= 1} onClick={() => onPage(page - 1)} className="rounded p-1 hover:bg-slate-100 dark:hover:bg-gdc-elevated disabled:opacity-30">
          <ChevronLeft className="h-3.5 w-3.5" />
        </button>
        <span className="px-1 tabular-nums">{page} / {totalPages}</span>
        <button type="button" aria-label="Next page" disabled={page >= totalPages} onClick={() => onPage(page + 1)} className="rounded p-1 hover:bg-slate-100 dark:hover:bg-gdc-elevated disabled:opacity-30">
          <ChevronRight className="h-3.5 w-3.5" />
        </button>
        <button type="button" aria-label="Last page" disabled={page >= totalPages} onClick={() => onPage(totalPages)} className="rounded p-1 hover:bg-slate-100 dark:hover:bg-gdc-elevated disabled:opacity-30">
          <ChevronsRight className="h-3.5 w-3.5" />
        </button>
      </div>
    </div>
  )
}

// ─── Form-level probe result (persisted until save/close) ─────────────────────

type FormProbeResult = {
  udp?: boolean
  success: boolean
  latencyMs: number
  message: string
  testedAt: string
}

// ─── Capacity Recommendation Card ─────────────────────────────────────────────

function CapacityRecommendationCard({
  currentEps,
  peakEps,
  configuredLimitEps,
  unlimited,
  warningPct,
  criticalPct,
  onApply,
}: {
  currentEps: number | null
  peakEps: number | null
  configuredLimitEps: number | null
  unlimited: boolean
  warningPct: number
  criticalPct: number
  onApply: (eps: number) => void
}) {
  const recommendedEps =
    peakEps != null && peakEps > 0
      ? Math.round(peakEps * 1.2)
      : currentEps != null && currentEps > 0
      ? Math.round(currentEps * 1.3)
      : null

  const currentUsagePct =
    !unlimited && configuredLimitEps != null && configuredLimitEps > 0 && currentEps != null
      ? Math.round((currentEps / configuredLimitEps) * 100)
      : null

  const peakUsagePct =
    !unlimited && configuredLimitEps != null && configuredLimitEps > 0 && peakEps != null
      ? Math.round((peakEps / configuredLimitEps) * 100)
      : null

  const remainingEps =
    !unlimited && configuredLimitEps != null && currentEps != null
      ? Math.max(0, configuredLimitEps - currentEps)
      : null

  const headroomEps =
    !unlimited && configuredLimitEps != null && peakEps != null
      ? configuredLimitEps - peakEps
      : null

  const isPeakCritical = peakUsagePct != null && peakUsagePct >= criticalPct
  const usageColor =
    currentUsagePct == null ? 'text-slate-500 dark:text-gdc-muted'
    : currentUsagePct >= criticalPct ? 'text-red-400'
    : currentUsagePct >= warningPct ? 'text-amber-400'
    : 'text-emerald-400'

  function fmtEps(v: number | null): string {
    return formatOperationalRate(v)
  }

  return (
    <div className="rounded-xl border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section p-4">
      <p className="mb-3 text-[10px] font-semibold uppercase tracking-widest text-slate-500 dark:text-gdc-muted">Capacity Recommendation</p>

      <div className="space-y-2 text-[12px]">
        {/* Traffic metrics */}
        {([
          { label: 'Current Traffic', value: currentEps != null ? `${fmtEps(currentEps)} EPS` : '—' },
          { label: '5 Min Avg', value: currentEps != null ? `${fmtEps(currentEps)} EPS` : '—' },
          { label: 'Peak (24h)', value: peakEps != null ? `${fmtEps(peakEps)} EPS` : '—' },
        ] as const).map(({ label, value }) => (
          <div key={label} className="flex items-center justify-between gap-2">
            <span className="text-slate-500 dark:text-gdc-muted">{label}</span>
            <span className="tabular-nums font-semibold text-slate-700 dark:text-slate-300">{value}</span>
          </div>
        ))}

        <div className="border-t border-slate-200/80 dark:border-gdc-border pt-2 space-y-2">
          <div className="flex items-center justify-between gap-2">
            <span className="text-slate-500 dark:text-gdc-muted">Configured</span>
            <span className="tabular-nums font-semibold text-slate-700 dark:text-slate-300">
              {unlimited ? 'No limit' : configuredLimitEps != null ? `${configuredLimitEps.toLocaleString()} EPS` : '—'}
            </span>
          </div>
          <div className="flex items-center justify-between gap-2">
            <span className="text-slate-500 dark:text-gdc-muted">Recommended</span>
            <span className={cn('tabular-nums font-semibold', recommendedEps != null ? 'text-slate-700 dark:text-slate-300' : 'text-slate-500 italic')}>
              {recommendedEps != null ? `${recommendedEps.toLocaleString()} EPS` : 'Unavailable'}
            </span>
          </div>
        </div>

        {/* Expected Usage + Remaining (only when a limit is set) */}
        {!unlimited && configuredLimitEps != null && (
          <div className="border-t border-slate-200/80 dark:border-gdc-border pt-2 space-y-2">
            <div className="flex items-center justify-between gap-2">
              <span className="text-slate-500 dark:text-gdc-muted">Expected Usage</span>
              <span className={cn('tabular-nums font-semibold', usageColor)}>
                {currentUsagePct != null ? `${currentUsagePct}%` : '—'}
              </span>
            </div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-slate-500 dark:text-gdc-muted">Remaining</span>
              <span className="tabular-nums font-semibold text-slate-700 dark:text-slate-300">
                {remainingEps != null ? `${fmtEps(remainingEps)} EPS` : '—'}
              </span>
            </div>
            {headroomEps != null && (
              <div className="flex items-center justify-between gap-2">
                <span className="text-slate-500 dark:text-gdc-muted">Headroom</span>
                <span className={cn('tabular-nums font-semibold', headroomEps < 0 ? 'text-red-400' : 'text-slate-700 dark:text-slate-300')}>
                  {fmtEps(headroomEps)} EPS
                </span>
              </div>
            )}
          </div>
        )}

        {/* Peak Warning badge */}
        {isPeakCritical && (
          <div className="flex items-center gap-2 rounded-md border border-red-500/30 bg-red-500/10 px-2 py-1.5">
            <span className="text-[9px] font-bold uppercase text-red-400">Peak Warning</span>
            <span className="text-[11px] text-red-300">Peak reached {peakUsagePct}% of capacity</span>
          </div>
        )}
      </div>

      {/* Apply / Unavailable */}
      {recommendedEps != null ? (
        <button
          type="button"
          onClick={() => onApply(recommendedEps)}
          className="mt-4 w-full rounded-md border border-slate-300 bg-slate-50 px-3 py-2 text-[12px] font-semibold text-slate-800 transition-colors hover:bg-slate-100 dark:border-gdc-border dark:bg-gdc-section dark:text-slate-200 dark:hover:bg-gdc-elevated"
        >
          Apply Recommendation ({recommendedEps.toLocaleString()} EPS)
        </button>
      ) : (
        <p className="mt-3 text-[11px] italic text-slate-600 dark:text-gdc-muted">
          Recommendation unavailable — no traffic data yet.
        </p>
      )}
    </div>
  )
}

// ─── Test Connection Result Card ───────────────────────────────────────────────

function TestConnectionResultCard({ result }: { result: FormProbeResult }) {
  return (
    <div className={cn(
      'rounded-xl border p-4',
      result.success
        ? 'border-emerald-500/30 bg-emerald-950/20'
        : 'border-red-500/30 bg-red-950/20',
    )}>
      <p className="mb-2 text-[10px] font-semibold uppercase tracking-widest text-slate-500 dark:text-gdc-muted">Test Connection</p>
      <div className="space-y-2 text-[12px]">
        <div className="flex items-center justify-between gap-2">
          <span className="text-slate-500 dark:text-gdc-muted">Connection</span>
          <span className={cn('font-bold', result.success ? 'text-emerald-400' : 'text-red-400')}>
            {result.success ? (result.udp ? 'Sent — receipt unconfirmed' : '✓ Success') : '✗ Failed'}
          </span>
        </div>
        {result.success && result.latencyMs > 0 && (
          <div className="flex items-center justify-between gap-2">
            <span className="text-slate-500 dark:text-gdc-muted">Latency</span>
            <span className="tabular-nums font-semibold text-slate-800 dark:text-slate-200">{result.latencyMs.toFixed(1)} ms</span>
          </div>
        )}
        {result.success && result.udp && (
          <p className="text-slate-500 dark:text-gdc-muted">UDP does not confirm receiver receipt. Verify the event at the receiver.</p>
        )}
        {!result.success && result.message && (
          <div className="flex items-start justify-between gap-2">
            <span className="shrink-0 text-slate-500 dark:text-gdc-muted">Error</span>
            <span className="text-right text-[11px] text-red-300 line-clamp-2">{result.message}</span>
          </div>
        )}
        <div className="flex items-center justify-between gap-2">
          <span className="text-slate-500 dark:text-gdc-muted">Last Tested</span>
          <span className="text-slate-600 dark:text-gdc-muted">{result.testedAt}</span>
        </div>
      </div>
    </div>
  )
}

// ─── Column header ────────────────────────────────────────────────────────────

const TH = 'px-3 py-2.5 text-left text-[10px] font-semibold uppercase tracking-wider text-slate-500 dark:text-gdc-muted whitespace-nowrap'
const TD = 'px-3 py-2.5'

// ─── Main Component ───────────────────────────────────────────────────────────

export function DestinationsManagementPage() {
  const location = useLocation()
  const navigate = useNavigate()
  const capabilities = useSessionCapabilities()
  const canMutateDestinations = capabilities.workspace_mutations === true
  const canTestDestinations = capabilities.validation_mutations === true
  const returnToSavedWizardDraft =
    (location.state as { returnToSavedWizardDraft?: unknown } | null)?.returnToSavedWizardDraft === true
  const [autoRefresh, setAutoRefresh] = useState<StreamsAutoRefreshOption>('Off')
  const [timeRange, setTimeRange] = useState<StreamsMetricsWindow>('1h')
  const [refreshVersion, setRefreshVersion] = useState(0)

  useLayoutEffect(() => {
    setAutoRefresh(loadStreamsAutoRefresh())
    setTimeRange(loadStreamsTimeRange())
  }, [])

  const { rows, loading, runtimeLoading, error, runtimeError, refresh } = useDestinationsOverviewData({
    timeRange,
    refreshVersion,
  })

  // ─── Auto-refresh ──────────────────────────────────────────────────────────

  useEffect(() => {
    if (autoRefresh === 'Off') return
    const ms =
      autoRefresh === '15s' ? 15_000
      : autoRefresh === '30s' ? 30_000
      : autoRefresh === '1m' ? 60_000
      : autoRefresh === '5m' ? 300_000
      : 0
    if (!ms) return
    const id = window.setInterval(() => setRefreshVersion((v) => v + 1), ms)
    return () => window.clearInterval(id)
  }, [autoRefresh])

  const handleAutoRefreshChange = useCallback((value: StreamsAutoRefreshOption) => {
    setAutoRefresh(value)
    persistStreamsAutoRefresh(value)
  }, [])

  const handleTimeRangeChange = useCallback((value: StreamsMetricsWindow) => {
    setTimeRange(value)
    persistStreamsTimeRange(value)
    setRefreshVersion((v) => v + 1)
  }, [])


  // ─── CRUD state ────────────────────────────────────────────────────────────

  const [saving, setSaving] = useState(false)
  const [localError, setLocalError] = useState<string | null>(null)
  const [deletedMessage, setDeletedMessage] = useState<string | null>(null)
  const [sheetMode, setSheetMode] = useState<SheetMode>(
    returnToSavedWizardDraft && canMutateDestinations ? 'create' : 'closed',
  )
  const [editingId, setEditingId] = useState<number | null>(null)
  const [editingRow, setEditingRow] = useState<DestinationOverviewRow | null>(null)
  const [form, setForm] = useState<FormState>(INITIAL_FORM)
  // Webhook request headers: write-only name/value pair being added (F-136).
  const [newHeaderName, setNewHeaderName] = useState('')
  const [newHeaderValue, setNewHeaderValue] = useState('')
  const [headerError, setHeaderError] = useState<string | null>(null)
  const pendingWebhookHeader = form.destination_type === 'WEBHOOK_POST' && Boolean(newHeaderName.trim() || newHeaderValue.length)
  const clearHeaderDraft = () => {
    setNewHeaderName('')
    setNewHeaderValue('')
    setHeaderError(null)
  }
  const addWebhookHeader = () => {
    const name = newHeaderName.trim()
    if (!HEADER_NAME_RE.test(name)) {
      setHeaderError('Header name may only contain letters, digits and - _ . ! # $ % & \' * + ^ ` | ~.')
      return
    }
    if (!newHeaderValue.trim()) {
      setHeaderError('Header value is required. It is hidden after you save.')
      return
    }
    if (newHeaderValue === MASKED_HEADER_PLACEHOLDER) {
      setHeaderError('Enter the real header value; the masked placeholder keeps the stored one.')
      return
    }
    const sameType = form.extraConfigType === 'WEBHOOK_POST'
    const existing = sameType ? extraConfigHeaders(form) : {}
    if (Object.keys(existing).some((k) => k.toLowerCase() === name.toLowerCase())) {
      setHeaderError(`Header ${name} already exists. Remove it first to replace its value.`)
      return
    }
    setForm((s) => {
      const base = s.extraConfigType === 'WEBHOOK_POST' ? s.extraConfig : {}
      const headers = { ...(base.headers as Record<string, unknown> | undefined), [name]: newHeaderValue }
      return { ...s, extraConfigType: 'WEBHOOK_POST', extraConfig: { ...base, headers } }
    })
    setNewHeaderName('')
    setNewHeaderValue('')
    setHeaderError(null)
  }
  const [formBaseline, setFormBaseline] = useState<FormState | null>(
    returnToSavedWizardDraft && canMutateDestinations ? INITIAL_FORM : null,
  )
  const [expectedUpdatedAt, setExpectedUpdatedAt] = useState<string | null>(null)
  const [discardConfirmOpen, setDiscardConfirmOpen] = useState(false)
  const [probeOk, setProbeOk] = useState<boolean | null>(null)
  const [probeBusy, setProbeBusy] = useState(false)
  const [probeBanner, setProbeBanner] = useState<{ tone: 'success' | 'error'; text: string } | null>(null)
  const [probeResult, setProbeResult] = useState<FormProbeResult | null>(null)
  const [testBusyId, setTestBusyId] = useState<number | null>(null)
  const testBusyRef = useRef(false)
  const [actionBusyId, setActionBusyId] = useState<number | null>(null)
  const [deleteModal, setDeleteModal] = useState<{ row: DestinationListItem; confirm: string } | null>(null)
  const [deleteBusy, setDeleteBusy] = useState(false)
  // Retained/removed history for the open delete dialog; delete stays blocked until it is known.
  const [deleteImpact, setDeleteImpact] = useState<
    { status: 'loading' } | { status: 'error'; message: string } | { status: 'ready'; impact: DestinationDeleteImpact }
  >({ status: 'loading' })
  const deleteModalId = deleteModal?.row.id ?? null
  useEffect(() => {
    if (deleteModalId == null) return
    let cancelled = false
    setDeleteImpact({ status: 'loading' })
    void fetchDestinationDeleteImpact(deleteModalId)
      .then((impact) => {
        if (cancelled) return
        if (impact.destination_id !== deleteModalId || [
          impact.routes, impact.streams, impact.delivery_logs_retained,
          impact.pending_replay_jobs, impact.completed_replay_jobs,
        ].some((count) => !Number.isInteger(count) || count < 0)) {
          setDeleteImpact({ status: 'error', message: 'Delete impact does not match the selected destination or is incomplete.' })
          return
        }
        setDeleteImpact({ status: 'ready', impact })
      })
      .catch((e: unknown) => {
        if (!cancelled) setDeleteImpact({ status: 'error', message: formatApiErrorMessage(e, 'request failed') })
      })
    return () => {
      cancelled = true
    }
  }, [deleteModalId])
  const [disableDialogRow, setDisableDialogRow] = useState<DestinationListItem | null>(null)
  // A session capability downgrade immediately closes any pending write-only UI.
  // The backend remains the authorization authority for all API calls.
  useEffect(() => {
    if (canMutateDestinations) return
    setSheetMode('closed')
    setDiscardConfirmOpen(false)
    setDeleteModal(null)
    setDisableDialogRow(null)
  }, [canMutateDestinations])
  const [testBottomToast, setTestBottomToast] = useState<TestBottomToast | null>(null)
  const testToastClearTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  // ─── Drawer & view ────────────────────────────────────────────────────────

  const [drawerRow, setDrawerRow] = useState<DestinationOverviewRow | null>(null)
  const [viewMode, setViewMode] = useState<'table' | 'card'>('table')
  /** Last test result keyed by destination id */
  const [testResultById, setTestResultById] = useState<Map<number, LastTestResult>>(new Map())

  // ─── Filters & pagination ─────────────────────────────────────────────────

  const [searchQ, setSearchQ] = useState('')
  const [healthFilter, setHealthFilter] = useState<'ALL' | DestinationUiHealth>('ALL')
  const capacityWarningFilter = useMemo(
    () => new URLSearchParams(location.search).get('filter')?.trim().toLowerCase() === 'warning',
    [location.search],
  )
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState<PageSize>(10)

  // KPI
  const kpi = useMemo(() => computeDestinationsKpi(rows), [rows])

  const filteredRows = useMemo(() => {
    let list = [...rows]
    const q = searchQ.trim().toLowerCase()
    if (q) {
      list = list.filter(
        (r) =>
          r.name.toLowerCase().includes(q) ||
          String(r.id).includes(q) ||
          buildTargetSummary(r).toLowerCase().includes(q) ||
          r.routes.some((rt) => rt.stream_name.toLowerCase().includes(q)),
      )
    }
    if (healthFilter !== 'ALL') {
      list = list.filter((r) => r.runtime.health === healthFilter)
    }
    if (capacityWarningFilter) {
      list = list.filter((r) => r.runtime.capacityWarning === true)
    }
    return list.sort((a, b) => a.id - b.id)
  }, [rows, searchQ, healthFilter, capacityWarningFilter])

  const pagedRows = useMemo(() => {
    const start = (page - 1) * pageSize
    return filteredRows.slice(start, start + pageSize)
  }, [filteredRows, page, pageSize])

  // Reset to page 1 on filter change
  useEffect(() => { setPage(1) }, [searchQ, healthFilter, capacityWarningFilter])

  const clearCapacityWarningFilter = useCallback(() => {
    const params = new URLSearchParams(location.search)
    params.delete('filter')
    const qs = params.toString()
    navigate(qs ? `/destinations?${qs}` : '/destinations')
  }, [location.search, navigate])

  // ─── Toast helpers ─────────────────────────────────────────────────────────

  function dismissTestToast() {
    if (testToastClearTimerRef.current) {
      clearTimeout(testToastClearTimerRef.current)
      testToastClearTimerRef.current = null
    }
    setTestBottomToast(null)
  }

  function showTestToast(payload: TestBottomToast) {
    if (testToastClearTimerRef.current) clearTimeout(testToastClearTimerRef.current)
    setTestBottomToast(payload)
    testToastClearTimerRef.current = setTimeout(() => {
      setTestBottomToast(null)
      testToastClearTimerRef.current = null
    }, 10000)
  }

  useEffect(() => {
    return () => {
      if (testToastClearTimerRef.current) clearTimeout(testToastClearTimerRef.current)
    }
  }, [])

  // ─── Sheet helpers ─────────────────────────────────────────────────────────

  function openCreateSheet() {
    if (!canMutateDestinations) return
    clearHeaderDraft()
    setEditingId(null)
    setEditingRow(null)
    setSheetMode('create')
    setForm(INITIAL_FORM)
    setFormBaseline(INITIAL_FORM)
    setExpectedUpdatedAt(null)
    setDiscardConfirmOpen(false)
    setProbeOk(null)
    setProbeBanner(null)
    setProbeResult(null)
    setLocalError(null)
  }

  function openEditSheet(row: DestinationOverviewRow) {
    if (!canMutateDestinations) return
    clearHeaderDraft()
    const next = formFromRow(row)
    setEditingId(row.id)
    setEditingRow(row)
    setSheetMode('edit')
    setForm(next)
    setFormBaseline(next)
    setExpectedUpdatedAt(row.updated_at ?? null)
    setDiscardConfirmOpen(false)
    setProbeOk(null)
    setProbeBanner(null)
    setProbeResult(null)
    setLocalError(null)
  }

  function forceCloseSheet() {
    clearHeaderDraft()
    setSheetMode('closed')
    setEditingId(null)
    setEditingRow(null)
    setFormBaseline(null)
    setExpectedUpdatedAt(null)
    setDiscardConfirmOpen(false)
  }

  function finishCancelledSheet() {
    const returnToDraft = returnToSavedWizardDraft && sheetMode === 'create'
    forceCloseSheet()
    if (returnToDraft) {
      navigate(newStreamPath(), { replace: true, state: { resumeSavedWizardDraft: true } })
    }
  }

  function closeSheet() {
    if (saving) return
    if (sheetMode !== 'closed' && (isDestinationFormDirty(formBaseline, form) || pendingWebhookHeader)) {
      setDiscardConfirmOpen(true)
      return
    }
    finishCancelledSheet()
  }

  async function onProbeForm() {
    if (!canTestDestinations || !canMutateDestinations) return
    if (pendingWebhookHeader) {
      setHeaderError('Request header not added. Select Add header or Clear draft before testing.')
      setProbeOk(null)
      setProbeResult(null)
      setProbeBanner(null)
      return
    }
    if (!form.name.trim()) {
      setProbeBanner({ tone: 'error', text: 'Enter a name before running the connection test.' })
      return
    }
    if (form.destination_type === 'WEBHOOK_POST' && !form.url.trim()) {
      setProbeBanner({ tone: 'error', text: 'Enter a URL for the webhook destination.' })
      return
    }
    if (form.destination_type !== 'WEBHOOK_POST' && (!form.host.trim() || !form.port.trim())) {
      setProbeBanner({ tone: 'error', text: 'Enter both host and port before testing.' })
      return
    }
    const transportError = validateTransportForm(form)
    if (transportError) {
      setProbeOk(null)
      setProbeResult(null)
      setProbeBanner({ tone: 'error', text: transportError })
      return
    }
    setProbeBusy(true)
    setProbeBanner(null)
    setLocalError(null)
    try {
      const payload = payloadFromForm(form, { forProbe: true })
      const result = await previewTestDestination(payload)
      const testedAt = formatTimestampWithResolvedTimezone(new Date().toISOString(), { precision: 'second' })
      setProbeOk(result.success)
      setProbeResult({
        udp: form.destination_type === 'SYSLOG_UDP',
        success: result.success,
        latencyMs: Number(result.latency_ms),
        message: result.message,
        testedAt,
      })
      setProbeBanner({
        tone: result.success ? 'success' : 'error',
        text: `${result.success ? (form.destination_type === 'SYSLOG_UDP' ? 'Sent — receipt unconfirmed' : 'Test finished (ok)') : 'Test finished (failed)'} · ${result.message} · ${Number(result.latency_ms).toFixed(1)} ms`,
      })
    } catch (err) {
      const testedAt = formatTimestampWithResolvedTimezone(new Date().toISOString(), { precision: 'second' })
      const message = err instanceof Error ? err.message : 'Connection test request failed.'
      setProbeOk(false)
      setProbeResult({ success: false, latencyMs: 0, message, testedAt })
      setProbeBanner({ tone: 'error', text: message })
    } finally {
      setProbeBusy(false)
    }
  }

  async function onSubmitSheet(e: React.FormEvent) {
    e.preventDefault()
    if (!canMutateDestinations) return
    if (pendingWebhookHeader) {
      setHeaderError('Request header not added. Select Add header or Clear draft before saving.')
      return
    }
    if (!form.name.trim()) {
      setLocalError('Destination name is required. Enter a name before saving.')
      return
    }
    if (form.destination_type === 'WEBHOOK_POST') {
      const url = form.url.trim()
      if (!url) {
        setLocalError('Webhook URL is required. Use an http:// or https:// URL, for example https://example.com/hook')
        return
      }
      if (!/^https?:\/\//i.test(url) || !url.slice(url.indexOf('://') + 3).trim()) {
        setLocalError(
          'Webhook URL must start with http:// or https:// and include a host. Example: https://example.com/hook',
        )
        return
      }
    }
    if (form.destination_type !== 'WEBHOOK_POST' && (!form.host.trim() || !form.port.trim())) {
      setLocalError('Host and port are required for this destination type.')
      return
    }

    const transportError = validateTransportForm(form)
    if (transportError) {
      setLocalError(transportError)
      return
    }
    setSaving(true)
    setLocalError(null)
    try {
      const payload = payloadFromForm(form)
      if (sheetMode === 'create') {
        const created = await createDestination(payload)
        forceCloseSheet()
        if (returnToSavedWizardDraft) {
          if (!Number.isSafeInteger(created.id) || created.id <= 0) {
            setLocalError('Destination saved, but no valid ID was returned. Review the destination before returning to the Stream draft.')
            await refresh()
            return
          }
          navigate(newStreamPath(), {
            replace: true,
            state: { resumeSavedWizardDraft: true, createdDestinationId: created.id },
          })
          return
        }
      } else if (sheetMode === 'edit' && editingId != null) {
        if (!expectedUpdatedAt) {
          throw new Error('Missing destination concurrency token; refresh and try again.')
        }
        const updated = await updateDestination(editingId, {
          ...payload,
          expected_updated_at: expectedUpdatedAt,
        })
        setFormBaseline(form)
        setExpectedUpdatedAt(updated.updated_at ?? expectedUpdatedAt)
        forceCloseSheet()
      }
      await refresh()
      if (probeOk === false) {
        setLocalError('Saved. Last connection test had not succeeded — verify connectivity when possible.')
      }
    } catch (err) {
      if (isDestinationStaleWriteError(err)) {
        setLocalError(
          'This destination changed since you started editing. Your unsaved changes are still preserved. Refresh/review the latest destination before saving again.',
        )
      } else {
        setLocalError(err instanceof Error ? err.message : 'Save failed.')
      }
    } finally {
      setSaving(false)
    }
  }

  /** Why this destination cannot be deleted yet, or null when delete may proceed (F-144). */
  function deleteBlockReason(row: DestinationListItem): string | null {
    if (row.enabled) {
      return `'${row.name}' is still enabled. Disable it before deleting.`
    }
    const freshImpact = deleteImpact.status === 'ready' && deleteImpact.impact.destination_id === row.id ? deleteImpact.impact : null
    const routeCount = Math.max(row.routes?.length ?? 0, freshImpact?.routes ?? 0)
    if (routeCount > 0) {
      const streams = Math.max(row.streams_using_count ?? 0, freshImpact?.streams ?? 0)
      return `'${row.name}' is used by ${routeCount} route${routeCount === 1 ? '' : 's'} on ${streams} stream${streams === 1 ? '' : 's'}. Remove those routes from their streams before deleting.`
    }
    if (deleteImpact.status === 'loading') return 'Checking delivery history and replay jobs before delete\u2026'
    if (deleteImpact.status === 'ready' && !freshImpact) return 'Delete impact has not been verified for this destination. Reopen the dialog.'
    if (deleteImpact.status === 'error') {
      return `Could not check delivery history and replay jobs (${deleteImpact.message}). Close this dialog and try again.`
    }
    return null
  }

  /** Retention lines for the delete dialog: what is kept and what is removed (E-129 / E-130). */
  function deleteHistoryBullets(): string[] {
    if (deleteImpact.status !== 'ready') return []
    const { delivery_logs_retained: logs, pending_replay_jobs: pending, completed_replay_jobs: completed } = deleteImpact.impact
    const bullets: string[] = []
    if (logs > 0) {
      bullets.push(
        `Keeps ${logs} delivery log${logs === 1 ? '' : 's'}. They stay searchable by stream but no longer show this destination.`,
      )
    }
    const replayTotal = pending + completed
    if (replayTotal > 0) {
      bullets.push(
        `Permanently deletes ${replayTotal} replay job${replayTotal === 1 ? '' : 's'} for this destination (${pending} not yet delivered, ${completed} already replayed or discarded). Undelivered events will never be sent.`,
      )
    }
    return bullets
  }

  // Always open the dialog, even when delete is blocked, so the operator sees the impact and the
  // reason instead of a click that appears to do nothing.
  function openDeleteFlow(row: DestinationListItem) {
    if (!canMutateDestinations) return
    setLocalError(null)
    setDeleteImpact({ status: 'loading' })
    setDeleteModal({ row, confirm: '' })
  }

  async function executeDelete() {
    if (!canMutateDestinations || !deleteModal) return
    if (deleteModal.confirm.trim() !== deleteModal.row.name.trim() || deleteBlockReason(deleteModal.row) || deleteBusy) return
    setDeleteBusy(true)
    setDeletedMessage(null)
    setLocalError(null)
    try {
      await deleteDestination(deleteModal.row.id)
      setDeletedMessage(`Destination "${deleteModal.row.name}" was deleted.`)
      setDeleteModal(null)
      await refresh()
    } catch (err) {
      setLocalError(formatApiErrorMessage(err, 'Delete failed.'))
    } finally {
      setDeleteBusy(false)
    }
  }

  async function onTestRow(row: DestinationListItem) {
    if (!canTestDestinations || testBusyRef.current) return
    testBusyRef.current = true
    setTestBusyId(row.id)
    setLocalError(null)
    const testTime = new Date().toISOString().slice(0, 19).replace('T', ' ')
    try {
      const result: DestinationTestResult = await testDestination(row.id)
      await refresh()
      // Persist result for Detail Drawer
      setTestResultById((prev) => {
        const next = new Map(prev)
        next.set(row.id, {
          time: testTime,
          success: result.success,
          latencyMs: Number(result.latency_ms),
          message: result.message,
          responseCode: null,
        })
        return next
      })
      showTestToast({
        destinationName: row.name,
        udp: row.destination_type === 'SYSLOG_UDP',
        success: result.success,
        message: result.message,
        latencyMs: Number(result.latency_ms),
        tlsDetail: extractTlsDetail(result.detail ?? null),
      })
    } catch (err) {
      const errMsg = err instanceof Error ? err.message : 'Test request failed.'
      setTestResultById((prev) => {
        const next = new Map(prev)
        next.set(row.id, { time: testTime, success: false, latencyMs: 0, message: errMsg })
        return next
      })
      showTestToast({
        destinationName: row.name,
        success: false,
        message: errMsg,
        latencyMs: 0,
        tlsDetail: null,
      })
    } finally {
      testBusyRef.current = false
      setTestBusyId(null)
    }
  }

  async function onToggleEnabled(row: DestinationListItem, nextEnabled: boolean) {
    if (!canMutateDestinations) return
    if (!nextEnabled) {
      setDisableDialogRow(row)
      return
    }
    setActionBusyId(row.id)
    setLocalError(null)
    try {
      await updateDestinationWithFreshToken(row.id, { enabled: true })
      await refresh()
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : 'Update failed.')
    } finally {
      setActionBusyId(null)
    }
  }

  async function executeDisableDestination() {
    if (!canMutateDestinations || !disableDialogRow) return
    setActionBusyId(disableDialogRow.id)
    setLocalError(null)
    try {
      await updateDestinationWithFreshToken(disableDialogRow.id, { enabled: false })
      setDisableDialogRow(null)
      await refresh()
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : 'Update failed.')
    } finally {
      setActionBusyId(null)
    }
  }

  const sheetOpen = canMutateDestinations && sheetMode !== 'closed'
  const isRefreshing = loading || runtimeLoading

  // ─── Render ────────────────────────────────────────────────────────────────

  return (
    <div className="flex w-full min-w-0 flex-col gap-5" data-testid="destinations-management-page">

      <PagePurposeHeader
        title="Destinations"
        showTitle={false}
        purpose="Where is DataRelay sending data, and can each endpoint accept the current load? Review destination health and capacity, then inspect the Routes that deliver to it."
        help={DESTINATIONS_HELP}
        testId="destinations-purpose-header"
        actions={canMutateDestinations ? (
          <button
            type="button"
            data-testid="destinations-new"
            onClick={openCreateSheet}
            className="inline-flex h-9 items-center justify-center gap-1.5 rounded-lg bg-gdc-primary px-4 text-sm font-semibold text-white hover:bg-violet-700 focus:outline-none focus:ring-2 focus:ring-violet-500/30"
          >
            <Plus className="h-4 w-4" aria-hidden />
            New Destination
          </button>
        ) : undefined}
      />

      {!canMutateDestinations ? (
        <p role="note" data-testid="destinations-readonly-access" className="rounded-lg border border-slate-200 bg-slate-50 p-3 text-sm text-slate-700 dark:border-gdc-border dark:bg-gdc-section dark:text-slate-200">
          Read-only access: Destination configuration requires workspace write permission. View health, Routes and diagnostics without creating or changing a Destination.
        </p>
      ) : null}
      {returnToSavedWizardDraft ? (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-violet-200 bg-violet-50 px-4 py-3 text-[12px] text-violet-900 dark:border-violet-500/40 dark:bg-violet-500/10 dark:text-violet-100" data-testid="destination-saved-wizard-return">
          <p>{canMutateDestinations
            ? 'Creating a destination for a saved Stream draft. Save to return to the Destinations step and choose a delivery path.'
            : 'Destination creation is unavailable to this role. Your saved Stream draft is unchanged.'}</p>
          <button type="button" className="font-semibold underline underline-offset-2" onClick={() => navigate(newStreamPath(), { replace: true, state: { resumeSavedWizardDraft: true } })}>
            Return to Stream draft
          </button>
        </div>
      ) : null}

      <div
        className="flex flex-wrap items-center justify-end gap-2"
        data-testid="destinations-console-controls"
        aria-label="Destinations refresh and time range"
      >
        <label className="flex items-center gap-1.5 text-xs font-medium text-slate-600 dark:text-gdc-muted">
          <span className="shrink-0">Time range</span>
          <select
            value={timeRange}
            onChange={(e) => handleTimeRangeChange(e.target.value as StreamsMetricsWindow)}
            className="rounded-lg border border-slate-200/90 bg-white px-2.5 py-1.5 text-sm font-medium text-slate-800 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-100"
            aria-label="Metrics time range"
            data-testid="destinations-time-range"
          >
            {(['15m', '1h', '24h', '7d', '30d'] as const).map((w) => (
              <option key={w} value={w}>{streamsTimeRangeLabel(w)}</option>
            ))}
          </select>
        </label>
        <label className="flex items-center gap-1.5 text-xs font-medium text-slate-600 dark:text-gdc-muted">
          <span className="shrink-0">Auto refresh</span>
          <select
            value={autoRefresh}
            onChange={(e) => handleAutoRefreshChange(e.target.value as StreamsAutoRefreshOption)}
            className="rounded-lg border border-slate-200/90 bg-white px-2.5 py-1.5 text-sm font-medium text-slate-800 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-100"
            aria-label="Auto refresh interval"
            data-testid="destinations-auto-refresh"
          >
            {(['Off', '15s', '30s', '1m', '5m'] as const).map((opt) => (
              <option key={opt} value={opt}>{opt === 'Off' ? 'Off' : opt}</option>
            ))}
          </select>
        </label>
        <button
          type="button"
          onClick={() => { void refresh() }}
          disabled={isRefreshing}
          className="inline-flex h-9 items-center gap-1.5 rounded-lg border border-slate-200/90 px-3 text-sm font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-60 dark:border-gdc-border dark:text-slate-200 dark:hover:bg-gdc-elevated"
          aria-label="Refresh destinations now"
          data-testid="destinations-manual-refresh"
        >
          <RefreshCw className={cn('h-3.5 w-3.5', isRefreshing && 'animate-spin')} aria-hidden />
          Refresh
        </button>
      </div>

      {/* Error banners */}
      {(error || localError) && (
        <div
          role="alert"
          data-testid="destination-page-error"
          className="rounded-lg border border-red-300 bg-red-50 px-4 py-3 text-sm text-red-800 dark:border-red-500/40 dark:bg-red-950/30 dark:text-red-200"
        >
          {error ?? localError}
        </div>
      )}
      {runtimeError && (
        <div className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-2 text-sm text-amber-900 dark:border-amber-500/30 dark:bg-amber-950/25 dark:text-amber-200">
          Runtime metrics unavailable: {runtimeError}
        </div>
      )}

      <DestinationsHealthOverview kpi={kpi} loading={isRefreshing && rows.length === 0} />

      {capacityWarningFilter ? (
        <div className="flex flex-wrap gap-2" data-testid="destinations-operational-filter-chip">
          <span className="inline-flex items-center gap-1 rounded-full border border-amber-200/80 bg-amber-50/80 py-0.5 pl-2.5 pr-1 text-[11px] font-medium text-amber-950 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-100">
            <span className="text-amber-700/80 dark:text-amber-200/80">Operational</span>
            <span className="font-semibold">Capacity Warning</span>
            <button
              type="button"
              onClick={clearCapacityWarningFilter}
              className="inline-flex h-5 w-5 items-center justify-center rounded-full hover:bg-amber-200/60 dark:hover:bg-amber-500/20"
              aria-label="Clear capacity warning filter"
              data-testid="destinations-clear-operational-filter"
            >
              <X className="h-3 w-3" aria-hidden />
            </button>
          </span>
        </div>
      ) : null}

      {deletedMessage ? (
        <p
          role="status"
          data-testid="destination-deleted-message"
          className="rounded-md border border-emerald-500/25 bg-emerald-500/[0.07] px-3 py-2 text-sm text-emerald-950 dark:text-emerald-100/90"
        >
          {deletedMessage}
        </p>
      ) : null}

      {/* Table / Card toolbar */}
      <div className="flex flex-wrap items-center gap-2" data-testid="destinations-list-toolbar">
        {testBusyId != null && <span role="status" className="text-xs text-slate-600 dark:text-gdc-muted">Testing destination connection…</span>}
        <h2 className="text-sm font-semibold text-slate-800 dark:text-slate-200">
          Destinations
          <span className="ml-1.5 tabular-nums text-slate-500 dark:text-gdc-muted">({filteredRows.length})</span>
        </h2>

        <div className="flex flex-1 items-center gap-2 sm:max-w-xs ml-auto lg:ml-4">
          <label className="relative flex flex-1 items-center">
            <Search className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-slate-500 dark:text-gdc-muted" aria-hidden />
            <input
              aria-label="Search destinations"
          placeholder="Search destinations…"
              value={searchQ}
              onChange={(e) => setSearchQ(e.target.value)}
              data-testid="destinations-search"
              className="h-9 w-full rounded-lg border border-slate-200/90 bg-white py-1 pl-8 pr-2 text-sm text-slate-800 placeholder:text-slate-400 focus:border-slate-400 focus:outline-none dark:border-gdc-border dark:bg-gdc-card dark:text-slate-100"
            />
          </label>
        </div>

        {/* Status filter */}
        <select
          value={healthFilter}
          onChange={(e) => setHealthFilter(e.target.value as typeof healthFilter)}
          data-testid="destinations-status-filter"
          className="h-9 rounded-lg border border-slate-200/90 bg-white px-2.5 text-sm text-slate-800 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-100"
          aria-label="Filter by status"
        >
          <option value="ALL">All Status</option>
          <option value="Healthy">Healthy</option>
          <option value="Warning">Warning</option>
          <option value="Critical">Critical</option>
          <option value="Disabled">Disabled</option>
        </select>

        {/* View toggle */}
        <div className="flex rounded-lg border border-slate-200/90 bg-white p-0.5 dark:border-gdc-border dark:bg-gdc-card" role="group" aria-label="View mode">
          <button
            type="button"
            onClick={() => setViewMode('table')}
            data-testid="destinations-view-table"
            className={cn(
              'flex h-7 w-7 items-center justify-center rounded-md transition-colors',
              viewMode === 'table' ? 'bg-violet-50 text-violet-700 dark:bg-violet-500/15 dark:text-violet-200' : 'text-slate-500 hover:text-slate-700 dark:text-slate-300'
            )}
            title="Table view"
            aria-pressed={viewMode === 'table'}
          >
            <List className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => setViewMode('card')}
            data-testid="destinations-view-card"
            className={cn(
              'flex h-7 w-7 items-center justify-center rounded-md transition-colors',
              viewMode === 'card' ? 'bg-violet-50 text-violet-700 dark:bg-violet-500/15 dark:text-violet-200' : 'text-slate-500 hover:text-slate-700 dark:text-slate-300'
            )}
            title="Card view"
            aria-pressed={viewMode === 'card'}
          >
            <LayoutGrid className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {/* ─── Table View ──────────────────────────────────────────────────────── */}
      {viewMode === 'table' ? (
        <section className="overflow-hidden rounded-xl border border-slate-200/80 bg-white shadow-sm dark:border-gdc-border dark:bg-gdc-card" data-testid="destinations-table-panel">
          {loading ? (
            <div className="flex items-center justify-center gap-2 py-12 text-sm text-slate-500 dark:text-gdc-muted">
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
              Loading destinations…
            </div>
          ) : rows.length === 0 ? (
            <div className="flex flex-col items-center justify-center gap-3 px-6 py-16" data-testid="destinations-empty-panel">
              <p className="text-sm font-semibold text-slate-800 dark:text-slate-200">No destinations yet</p>
              <p className="max-w-md text-center text-sm text-slate-500 dark:text-gdc-muted">
                Create a destination to send stream output to syslog or webhook endpoints.
              </p>
              {canMutateDestinations ? (
                <button
                type="button"
                onClick={openCreateSheet}
                data-testid="destinations-create-first"
                className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-gdc-primary px-3.5 py-2 text-sm font-semibold text-white hover:bg-violet-700"
              >
                <Plus className="h-4 w-4" aria-hidden />
                Create First Destination
              </button>
              ) : <p className="text-sm text-slate-600 dark:text-gdc-muted">Ask an administrator for workspace write access to create a Destination.</p>}
            </div>
          ) : filteredRows.length === 0 ? (
            <div className="px-6 py-12 text-center text-sm text-slate-500 dark:text-gdc-muted" data-testid="destinations-no-match">
              No destinations match your filters.
            </div>
          ) : (
            <>
              <div className="overflow-x-auto">
                <table className="w-full">
                  <thead>
                    <tr className="border-b border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section">
                      <th className={TH}>Destination</th>
                      <th className={cn(TH, 'text-center')}>Capacity Usage</th>
                      <th className={TH}>EPS (Current)</th>
                      <th className={cn(TH, 'text-center')}>Success Rate ({timeRange})</th>
                      <th className={TH}>Queue Depth</th>
                      <th className={TH}>Current status</th>
                      <th className={cn(TH, 'text-right')}>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pagedRows.map((row) => {
                      const rt = row.runtime
                      const { limitEps, thresholds: capThresholds } = extractCapacityConfig(row)
                      const dimmed = !row.enabled

                      return (
                        <Fragment key={row.id}>
                          <tr
                            data-testid={`destination-row-${row.id}`}
                            className={cn(
                              'border-b border-slate-200/80 dark:border-gdc-border last:border-0 transition-colors hover:bg-slate-50/80 dark:hover:bg-gdc-elevated/80 cursor-pointer',
                              dimmed && 'opacity-55'
                            )}
                            onClick={() => setDrawerRow(row)}
                          >
                            {/* Destination */}
                            <td className={cn(TD, 'min-w-[180px]')}>
                              <div className="flex items-start gap-2">
                                <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section text-[11px] font-bold text-slate-600 dark:text-gdc-muted">
                                  {row.name.slice(0, 2).toUpperCase()}
                                </div>
                                <div className="min-w-0">
                                  <div className="text-[12px] font-semibold text-slate-900 dark:text-slate-50 truncate max-w-[160px]">{row.name}</div>
                                  <div className="mt-0.5 flex items-center gap-1.5">
                                    <TypeBadge type={row.destination_type} />
                                    <span className="text-[10px] text-slate-500 dark:text-gdc-muted">{rt.connectedStreams} route{rt.connectedStreams !== 1 ? 's' : ''}</span>
                                  </div>
                                </div>
                              </div>
                            </td>

                            {/* Capacity Usage */}
                            <td className={cn(TD, 'text-center')} onClick={(e) => e.stopPropagation()}>
                              <CapacityCell currentEps={rt.currentEps} capacityLimitEps={limitEps} thresholds={capThresholds} />
                            </td>

                            {/* EPS (Current) */}
                            <td className={TD}>
                              <div className="tabular-nums">
                                <div className="text-[13px] font-bold text-slate-900 dark:text-slate-50">{runtimeLoading ? '…' : formatEps(rt.currentEps)}</div>
                                {limitEps != null ? (
                                  <div className="text-[10px] text-slate-500 dark:text-gdc-muted">/ {limitEps.toLocaleString()} EPS</div>
                                ) : (
                                  <div className="text-[10px] text-slate-600 dark:text-gdc-muted">No limit</div>
                                )}
                              </div>
                            </td>

                            {/* Success Rate */}
                            <td className={cn(TD, 'text-center')} onClick={(e) => e.stopPropagation()}>
                              <div className="flex flex-col items-center gap-0.5">
                                <DonutChart successPct={rt.hasDeliveryActivity ? rt.successRatePct : null} size={44} strokeWidth={5} />
                              </div>
                            </td>

                            {/* Queue Depth */}
                            <td className={TD}>
                              <QueueDepthCell depth={null} />
                            </td>

                            {/* Status */}
                            <td className={TD}>
                              <HealthBadge health={rt.health} />
                              {rt.recoveryNote ? <p className="mt-1 max-w-48 text-[10px] text-slate-600 dark:text-gdc-muted">{rt.recoveryNote}</p> : null}
                            </td>

                            {/* Actions */}
                            <td className={cn(TD, 'text-right')} onClick={(e) => e.stopPropagation()}>
                              <RowKebabMenu
                                row={row}
                                onOpenDetail={() => setDrawerRow(row)}
                                onEdit={() => openEditSheet(row)}
                                onTest={() => void onTestRow(row)}
                                onToggleEnabled={(next) => void onToggleEnabled(row, next)}
                                onDelete={() => openDeleteFlow(row)}
                                testBusy={testBusyId === row.id}
                                actionBusy={actionBusyId === row.id}
                                canEdit={canMutateDestinations}
                                canTest={canTestDestinations}
                              />
                            </td>
                          </tr>
                        </Fragment>
                      )
                    })}
                  </tbody>
                </table>
              </div>

              {/* Pagination */}
              <div className="border-t border-slate-200/80 dark:border-gdc-border">
                <Pagination
                  total={filteredRows.length}
                  page={page}
                  pageSize={pageSize}
                  onPage={setPage}
                  onPageSize={setPageSize}
                />
              </div>
            </>
          )}
        </section>
      ) : (
        /* ─── Card View ─────────────────────────────────────────────────────── */
        <>
          <DestinationCardView
            rows={filteredRows}
            canEdit={canMutateDestinations}
            canTest={canTestDestinations}
            onSelectRow={setDrawerRow}
            onEditRow={(row) => openEditSheet(row)}
            onDeleteRow={(row) => openDeleteFlow(row)}
            onTestRow={(row) => void onTestRow(row)}
          />
          {filteredRows.length > 0 && (
            <div className="rounded-xl border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-card">
              <Pagination
                total={filteredRows.length}
                page={page}
                pageSize={pageSize}
                onPage={setPage}
                onPageSize={setPageSize}
              />
            </div>
          )}
        </>
      )}

      {/* ─── Detail Drawer ────────────────────────────────────────────────────── */}
      {drawerRow && (
        <DestinationDetailDrawer
          row={drawerRow}
          onClose={() => setDrawerRow(null)}
          onEdit={canMutateDestinations ? () => { openEditSheet(drawerRow); setDrawerRow(null) } : undefined}
          lastTestResult={testResultById.get(drawerRow.id) ?? null}
        />
      )}

      {/* ─── Create / Edit Sheet ──────────────────────────────────────────────── */}
      {sheetOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto bg-slate-950/70 p-4 sm:p-6"
          role="dialog"
          aria-modal="true"
        >
          <div className="my-auto flex max-h-[min(94vh,920px)] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-bg shadow-2xl">

            {/* ── Dialog header ── */}
            <div className="flex shrink-0 items-start justify-between gap-3 border-b border-slate-200/80 dark:border-gdc-border px-6 py-5">
              <div>
                <h3 className="text-base font-semibold tracking-tight text-slate-900 dark:text-slate-50">
                  {sheetMode === 'create' ? 'Create Destination' : 'Edit Destination'}
                </h3>
                <p className="mt-1 text-[12px] text-slate-500 dark:text-gdc-muted">
                  Test connection with current fields, then save.
                </p>
              </div>
              <button type="button" onClick={closeSheet} className="rounded p-1 text-slate-500 hover:bg-slate-100 dark:hover:bg-gdc-elevated hover:text-slate-800 dark:text-slate-200" aria-label="Close">
                <X className="h-4 w-4" />
              </button>
            </div>

            {localError ? (
              <div
                role="alert"
                data-testid="destination-form-error"
                className="mx-6 mt-3 rounded-lg border border-red-300 bg-red-50 px-4 py-3 text-[13px] leading-relaxed text-red-900 dark:border-red-500/40 dark:bg-red-950/35 dark:text-red-100"
              >
                <p className="font-semibold">Cannot save destination</p>
                <p className="mt-1">{localError}</p>
                <p className="mt-1 text-[12px] text-red-700/90 dark:text-red-200/90">Fix the highlighted fields, then save again.</p>
              </div>
            ) : null}
            {probeBanner && (
              <div
                role="status"
                aria-live="polite"
                className={cn(
                  'mx-6 mt-3 rounded-lg border px-4 py-3 text-[13px] leading-relaxed',
                  probeBanner.tone === 'success'
                    ? 'border-emerald-300 bg-emerald-50 text-emerald-900 dark:border-emerald-500/40 dark:bg-emerald-950/30 dark:text-emerald-100'
                    : 'border-red-300 bg-red-50 text-red-900 dark:border-red-500/40 dark:bg-red-950/35 dark:text-red-100',
                )}
              >
                {probeBanner.text}
              </div>
            )}

            {/* ── Body: form + right panel ── */}
            <form id="dest-form" onSubmit={(e) => void onSubmitSheet(e)} className="flex min-h-0 flex-1 overflow-hidden">

              {/* Left: form sections */}
              <div className="flex-1 min-w-0 overflow-y-auto px-6 py-5 space-y-6">

                {/* ── Section 1: Connection ── */}
                <section>
                  <div className="mb-4 flex items-center gap-3">
                    <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md bg-gdc-primary text-[11px] font-bold text-white">1</span>
                    <div>
                      <p className="text-[13px] font-semibold text-slate-800 dark:text-slate-200">Connection</p>
                      <p className="text-[11px] text-slate-500 dark:text-gdc-muted">Configure how Data Relay connects to your destination.</p>
                    </div>
                  </div>

                  <div className="space-y-4">
                    <div className="grid gap-4 sm:grid-cols-2">
                      <label className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                        Name *
                        <input
                          required
                          className="mt-1.5 h-10 w-full rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50 placeholder:text-slate-600 focus:border-slate-400 dark:focus:border-slate-500 focus:outline-none"
                          value={form.name}
                          onChange={(e) => setForm((s) => ({ ...s, name: e.target.value }))}
                        />
                      </label>
                      <label className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                        <span className="inline-flex items-center gap-1">
                          Type *
                          <HelpTooltip content={HELP_COPY.destinationVsRoute.content} ariaLabel="Destination type help" />
                        </span>
                        <select
                          aria-label="Type"
                          className="mt-1.5 h-10 w-full rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50 focus:border-slate-400 dark:focus:border-slate-500 focus:outline-none"
                          value={form.destination_type}
                          onChange={(e) => {
                            const next = e.target.value as FormState['destination_type']
                            if (pendingWebhookHeader && next !== 'WEBHOOK_POST') {
                              setHeaderError('Request header not added. Select Add header or Clear draft before changing type.')
                              return
                            }
                            setForm((s) => {
                              const isSyslogChange = next !== s.destination_type && next !== 'WEBHOOK_POST'
                              return { ...s, destination_type: next, port: isSyslogChange ? defaultPortFor(next) : s.port }
                            })
                          }}
                        >
                          <option value="SYSLOG_UDP">SYSLOG_UDP</option>
                          <option value="SYSLOG_TCP">SYSLOG_TCP</option>
                          <option value="SYSLOG_TLS">SYSLOG_TLS</option>
                          <option value="WEBHOOK_POST">WEBHOOK_POST</option>
                        </select>
                      </label>
                    </div>

                    <p className="text-[12px] text-slate-500 dark:text-gdc-muted">
                      Protocol: <span className="font-semibold text-slate-700 dark:text-slate-300">{protocolLabel(form)}</span>
                    </p>

                    {form.destination_type === 'WEBHOOK_POST' ? (
                      <div className="space-y-4">
                        {form.extraConfigType === 'WEBHOOK_POST' && Object.keys(extraConfigHeaders(form)).length > 0 ? (
                          <div data-testid="webhook-stored-headers" className="space-y-2">
                            <p className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                              Configured request headers
                            </p>
                            <p className="text-[12px] text-slate-500 dark:text-gdc-muted">
                              Header values are hidden and kept unchanged when you save. Remove a header explicitly to delete it.
                            </p>
                            <ul className="space-y-1">
                              {Object.keys(extraConfigHeaders(form)).map((headerName) => (
                                <li
                                  key={headerName}
                                  className="flex items-center justify-between gap-3 rounded-md border border-slate-200/80 px-3 py-1.5 text-[13px] dark:border-gdc-border"
                                >
                                  <span className="font-mono">{headerName}: ********</span>
                                  <button
                                    type="button"
                                    className="text-[12px] font-medium text-red-600 hover:underline dark:text-red-400"
                                    aria-label={`Remove header ${headerName}`}
                                    onClick={() =>
                                      setForm((s) => {
                                        const remaining = { ...(s.extraConfig.headers as Record<string, unknown>) }
                                        delete remaining[headerName]
                                        const nextExtra = { ...s.extraConfig }
                                        if (Object.keys(remaining).length > 0) nextExtra.headers = remaining
                                        else delete nextExtra.headers
                                        return { ...s, extraConfig: nextExtra }
                                      })
                                    }
                                  >
                                    Remove
                                  </button>
                                </li>
                              ))}
                            </ul>
                          </div>
                        ) : null}
                        <div data-testid="webhook-header-editor" className="space-y-2">
                          <p className="text-[13px] font-medium text-slate-700 dark:text-slate-300">Add request header</p>
                          <p className="text-[12px] text-slate-500 dark:text-gdc-muted">
                            Use this for Authorization or an API key. The value is write-only: it is hidden after you save.
                          </p>
                          <div className="flex flex-wrap items-center gap-2">
                            <input
                              aria-label="Header name"
                              className="h-9 min-w-[10rem] flex-1 rounded-md border border-slate-200/80 bg-white px-3 font-mono text-[13px] dark:border-gdc-border dark:bg-gdc-section dark:text-slate-50"
                              value={newHeaderName}
                              onChange={(e) => setNewHeaderName(e.target.value)}
                              placeholder="Authorization"
                              autoComplete="off"
                            />
                            <input
                              aria-label="Header value"
                              type="password"
                              className="h-9 min-w-[10rem] flex-1 rounded-md border border-slate-200/80 bg-white px-3 font-mono text-[13px] dark:border-gdc-border dark:bg-gdc-section dark:text-slate-50"
                              value={newHeaderValue}
                              onChange={(e) => setNewHeaderValue(e.target.value)}
                              placeholder="Bearer …"
                              autoComplete="new-password"
                            />
                            <button
                              type="button"
                              className="h-9 rounded-md border border-slate-300 px-3 text-[13px] font-medium text-slate-800 hover:bg-slate-50 dark:border-gdc-border dark:text-slate-100 dark:hover:bg-gdc-rowHover"
                              onClick={addWebhookHeader}
                            >
                              Add header
                            </button>
                          </div>
                          {pendingWebhookHeader && <p className="text-xs text-amber-700 dark:text-amber-300">
                            Header draft is not included until you select Add header.{' '}
                            <button type="button" onClick={clearHeaderDraft} className="font-semibold underline">Clear draft</button>
                          </p>}
                          {headerError ? (
                            <p role="alert" className="text-[12px] text-red-600 dark:text-red-400">
                              {headerError}
                            </p>
                          ) : null}
                        </div>
                        <label className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                          URL *
                          <input
                            required
                            className="mt-1.5 h-10 w-full rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50 placeholder:text-slate-600"
                            value={form.url}
                            onChange={(e) => setForm((s) => ({ ...s, url: e.target.value }))}
                            placeholder="https://example.com/webhook"
                          />
                        </label>
                        <label className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                          Webhook Payload Mode
                          <select
                            className="mt-1.5 h-10 w-full rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50"
                            value={form.webhookPayloadMode}
                            onChange={(e) => setForm((s) => ({ ...s, webhookPayloadMode: e.target.value as WebhookPayloadMode }))}
                          >
                            <option value="SINGLE_EVENT_OBJECT">Single Event Object</option>
                            <option value="BATCH_JSON_ARRAY">Batch JSON Array</option>
                          </select>
                        </label>
                        <label className="block text-[13px] font-medium text-slate-700 dark:text-slate-300">
                          Webhook Timeout (s)
                          <input type="number" min={1} step="any" value={form.webhookTimeout}
                            onChange={(e) => setForm((s) => ({ ...s, webhookTimeout: e.target.value }))}
                            className="mt-1.5 h-10 w-full rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50" />
                        </label>
                        <p className="text-xs text-slate-500 dark:text-gdc-muted">Applies to connection tests and delivery read/write timeouts. Retries are at-least-once: a receiver may accept a request before its response times out. Use receiver-side deduplication where supported.</p>
                        {form.url.trim().toLowerCase().startsWith('http://') && (
                          <p className="text-xs text-amber-700 dark:text-amber-300">HTTP is unencrypted. Use HTTPS to protect credentials and events in transit.</p>
                        )}
                      </div>
                    ) : (
                      <div className="space-y-4">
                        <div className="grid gap-4 sm:grid-cols-2">
                          <label className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                            Host *
                            <input
                              required
                              className="mt-1.5 h-10 w-full rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50"
                              value={form.host}
                              onChange={(e) => setForm((s) => ({ ...s, host: e.target.value }))}
                            />
                          </label>
                          <label className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                            Port *
                            <input
                              required
                              type="number"
                              min={1}
                              max={65535}
                              className="mt-1.5 h-10 w-full rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50"
                              value={form.port}
                              onChange={(e) => setForm((s) => ({ ...s, port: e.target.value }))}
                            />
                          </label>
                        </div>
                        {form.destination_type === 'SYSLOG_TLS' && (
                          <fieldset
                            data-testid="syslog-tls-section"
                            className="space-y-3 rounded-lg border border-amber-200 bg-amber-50/70 p-4 dark:border-amber-500/30 dark:bg-amber-950/20"
                          >
                            <legend className="px-1 text-[12px] font-semibold uppercase tracking-wide text-amber-800 dark:text-amber-300">
                              TLS Settings
                            </legend>
                            <label className="block text-[13px] font-medium text-slate-600 dark:text-gdc-muted">
                              Verification Mode
                              <select
                                className="mt-1.5 h-10 w-full rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50"
                                value={form.tlsVerifyMode}
                                onChange={(e) => setForm((s) => ({ ...s, tlsVerifyMode: e.target.value as TlsVerifyMode }))}
                              >
                                <option value="strict">strict (CA + hostname check)</option>
                                <option value="insecure_skip_verify">insecure_skip_verify (lab only)</option>
                              </select>
                            </label>
                            {form.tlsVerifyMode === 'insecure_skip_verify' && (
                              <p role="alert" data-testid="tls-insecure-warning" className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-[12px] text-amber-800 dark:border-amber-500/40 dark:bg-amber-900/40 dark:text-amber-100">
                                Insecure mode disables certificate verification. Use only for lab/local testing.
                              </p>
                            )}
                            <p className="text-xs text-slate-500 dark:text-gdc-muted">Certificate and key paths refer to files on the server that runs Data Relay Control, not your browser or workstation. Client certificate and key must be configured together.</p>
                            <div className="grid gap-3 sm:grid-cols-2">
                              {[
                                { label: 'CA Certificate Path (optional)', key: 'tlsCaCertPath' as const, placeholder: '/etc/datarelay-control/tls/ca.pem' },
                                { label: 'SNI Server Name (optional)', key: 'tlsServerName' as const, placeholder: 'defaults to host' },
                                { label: 'Client Certificate Path (optional)', key: 'tlsClientCertPath' as const, placeholder: '/etc/datarelay-control/tls/client.crt' },
                                { label: 'Client Key Path (optional)', key: 'tlsClientKeyPath' as const, placeholder: '/etc/datarelay-control/tls/client.key' },
                              ].map(({ label, key, placeholder }) => (
                                <label key={key} className="text-[13px] font-medium text-slate-600 dark:text-gdc-muted">
                                  {label}
                                  <input
                                    placeholder={placeholder}
                                    className="mt-1.5 h-10 w-full rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50 placeholder:text-slate-600"
                                    value={form[key]}
                                    onChange={(e) => setForm((s) => ({ ...s, [key]: e.target.value }))}
                                  />
                                </label>
                              ))}
                              {[
                                { label: 'Connect Timeout (s)', key: 'tlsConnectTimeout' as const },
                                { label: 'Write Timeout (s)', key: 'tlsWriteTimeout' as const },
                              ].map(({ label, key }) => (
                                <label key={key} className="text-[13px] font-medium text-slate-600 dark:text-gdc-muted">
                                  {label}
                                  <input
                                    type="number"
                                    min={1}
                                    step="1"
                                    className="mt-1.5 h-10 w-full rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50"
                                    value={form[key]}
                                    onChange={(e) => setForm((s) => ({ ...s, [key]: e.target.value }))}
                                  />
                                </label>
                              ))}
                            </div>
                          </fieldset>
                        )}
                      </div>
                    )}

                    <label className="inline-flex items-center gap-2 text-[13px] text-slate-600 dark:text-gdc-muted">
                      <input
                        type="checkbox"
                        checked={form.enabled}
                        onChange={(e) => setForm((s) => ({ ...s, enabled: e.target.checked }))}
                        className="accent-slate-700"
                      />
                      <span className="inline-flex items-center gap-1">
                        Enable this destination
                        <HelpTooltip content={HELP_COPY.destinationEnabled.content} ariaLabel="Destination enabled help" />
                      </span>
                    </label>
                  </div>
                </section>

                <div className="border-t border-slate-200/80 dark:border-gdc-border" />

                {/* ── Section 2: Capacity & Monitoring ── */}
                <section>
                  <div className="mb-4 flex items-center gap-3">
                    <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md bg-gdc-primary text-[11px] font-bold text-white">2</span>
                    <div>
                      <p className="text-[13px] font-semibold text-slate-800 dark:text-slate-200">Capacity &amp; Monitoring</p>
                      <p className="text-[11px] text-slate-500 dark:text-gdc-muted">Define expected capacity for monitoring and alerting.</p>
                    </div>
                  </div>

                  <div className="space-y-4">
                    {/* Maximum Throughput */}
                    <div>
                      <p className="mb-1.5 text-[13px] font-medium text-slate-600 dark:text-gdc-muted">
                        Maximum Throughput (EPS)
                        <HelpTooltip content="Expected maximum events per second. Used for capacity gauges and alerts only — does not throttle delivery." ariaLabel="Maximum throughput help" />
                      </p>
                      <div className="flex items-center gap-2">
                        <input
                          type="number"
                          min={1}
                          max={1000000}
                          step={1}
                          disabled={form.capacityUnlimited}
                          placeholder="5000"
                          className="h-10 w-40 rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50 placeholder:text-slate-600 focus:border-slate-400 dark:focus:border-slate-500 focus:outline-none disabled:opacity-40"
                          value={form.capacityLimitEps}
                          onChange={(e) => setForm((s) => ({ ...s, capacityLimitEps: e.target.value }))}
                        />
                        <select
                          disabled={form.capacityUnlimited}
                          className="h-10 rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50 focus:border-slate-400 dark:focus:border-slate-500 focus:outline-none disabled:opacity-40"
                          value="EPS"
                          onChange={() => {}}
                        >
                          <option value="EPS">EPS</option>
                        </select>
                        <label className="inline-flex items-center gap-1.5 text-[12px] text-slate-600 dark:text-gdc-muted">
                          <input
                            type="checkbox"
                            checked={form.capacityUnlimited}
                            onChange={(e) => setForm((s) => ({ ...s, capacityUnlimited: e.target.checked, capacityLimitEps: e.target.checked ? '' : s.capacityLimitEps }))}
                            className="accent-slate-700"
                          />
                          Unlimited
                        </label>
                      </div>
                      <p className="mt-1 text-[11px] text-slate-600 dark:text-gdc-muted">
                        {form.capacityUnlimited ? 'No capacity limit — excluded from overall capacity calculation.' : 'Expected maximum events per second that this destination can handle.'}
                      </p>
                      {!form.capacityUnlimited && form.capacityLimitEps.trim() !== '' && (() => {
                        const eps = parseFloat(form.capacityLimitEps)
                        if (!Number.isFinite(eps) || eps < 1 || eps > 1_000_000) {
                          return <p className="mt-1 text-[11px] text-red-400">Must be between 1 and 1,000,000.</p>
                        }
                        return null
                      })()}
                    </div>

                    {/* Warning / Critical Thresholds */}
                    <div className="grid gap-4 sm:grid-cols-2">
                      <div>
                        <label className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                          Warning Threshold (%)
                          <input
                            type="number"
                            min={1}
                            max={99}
                            step={1}
                            className={cn(
                              'mt-1.5 h-10 w-full rounded-md border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50 focus:outline-none',
                              (() => {
                                const w = parseInt(form.capacityWarningPct)
                                const c = parseInt(form.capacityCriticalPct)
                                return (isNaN(w) || w < 1 || w > 99 || (!isNaN(c) && w >= c))
                                  ? 'border-red-500/60 focus:border-red-500'
                                  : 'border-slate-200/80 dark:border-gdc-border focus:border-slate-400 dark:focus:border-slate-500'
                              })(),
                            )}
                            value={form.capacityWarningPct}
                            onChange={(e) => setForm((s) => ({ ...s, capacityWarningPct: e.target.value }))}
                          />
                        </label>
                        <p className="mt-1 text-[11px] text-slate-600 dark:text-gdc-muted">When usage exceeds this, warning status is shown.</p>
                      </div>
                      <div>
                        <label className="text-[13px] font-medium text-slate-700 dark:text-slate-300">
                          Critical Threshold (%)
                          <input
                            type="number"
                            min={1}
                            max={100}
                            step={1}
                            className={cn(
                              'mt-1.5 h-10 w-full rounded-md border bg-white dark:bg-gdc-section px-3 text-[13px] text-slate-900 dark:text-slate-50 focus:outline-none',
                              (() => {
                                const w = parseInt(form.capacityWarningPct)
                                const c = parseInt(form.capacityCriticalPct)
                                return (isNaN(c) || c < 1 || c > 100 || (!isNaN(w) && w >= c))
                                  ? 'border-red-500/60 focus:border-red-500'
                                  : 'border-slate-200/80 dark:border-gdc-border focus:border-slate-400 dark:focus:border-slate-500'
                              })(),
                            )}
                            value={form.capacityCriticalPct}
                            onChange={(e) => setForm((s) => ({ ...s, capacityCriticalPct: e.target.value }))}
                          />
                        </label>
                        <p className="mt-1 text-[11px] text-slate-600 dark:text-gdc-muted">When usage exceeds this, critical status is shown.</p>
                      </div>
                    </div>

                    {/* Threshold validation error */}
                    {(() => {
                      const err = validateCapacityForm(form)
                      if (!err) return null
                      return (
                        <p className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-[12px] text-amber-800 dark:border-amber-500/40 dark:bg-amber-950/30 dark:text-amber-300">
                          {err}
                        </p>
                      )
                    })()}

                    {/* Info banner */}
                    <div className="flex items-start gap-2 rounded-lg border border-sky-200 bg-sky-50 px-4 py-3 text-[12px] text-sky-800 dark:border-sky-500/20 dark:bg-sky-500/5 dark:text-sky-300">
                      <span className="mt-0.5 shrink-0 text-sky-400">ⓘ</span>
                      <span>Capacity settings are used for monitoring and alerting only. They do not throttle or limit delivery.</span>
                    </div>
                  </div>
                </section>

                <div className="border-t border-slate-200/80 dark:border-gdc-border" />

                {/* ── Section 3: Advanced ── */}
                <section>
                  <div className="mb-3 flex items-center gap-3">
                    <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full border border-slate-200/80 dark:border-gdc-border text-[11px] font-bold text-slate-500 dark:text-gdc-muted">3</span>
                    <div>
                      <p className="text-[13px] font-semibold text-slate-500 dark:text-gdc-muted">Advanced <span className="text-[11px] font-normal text-slate-600 dark:text-gdc-muted">(Optional)</span></p>
                      <p className="text-[11px] text-slate-600 dark:text-gdc-muted">Additional connection settings.</p>
                    </div>
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {['Timeout & Retry', 'Buffer & Performance', 'Compression', 'TLS / Security', 'Other Settings'].map((label) => (
                      <button
                        key={label}
                        type="button"
                        className="inline-flex items-center gap-1.5 rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-3 py-1.5 text-[11px] text-slate-500 dark:text-gdc-muted hover:border-slate-600 hover:text-slate-600 dark:text-gdc-muted"
                        disabled
                      >
                        <ChevronRight className="h-3 w-3" />
                        {label}
                      </button>
                    ))}
                  </div>
                </section>

                {probeOk === false && (
                  <div className="rounded-lg border border-amber-300 bg-amber-50 px-4 py-3 text-[12px] leading-relaxed text-amber-800 dark:border-amber-500/40 dark:bg-amber-950/40 dark:text-amber-100">
                    The last connection test did not succeed. You can still save.{' '}
                    {form.destination_type === 'SYSLOG_TLS' && /certificate|issuer|verify|hostname|trust|\bCA\b/i.test(probeResult?.message ?? '')
                      ? 'Check the trusted CA certificate path, server certificate chain, TLS server name and any required client certificate and key. Keep certificate verification enabled and retest.'
                      : 'Verify host, port, or URL and firewall rules.'}
                  </div>
                )}
              </div>

              {/* Right panel */}
              <div className="hidden w-[296px] shrink-0 overflow-y-auto border-l border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-bg p-4 xl:block space-y-4">
                {(() => {
                  const warnPct = parseInt(form.capacityWarningPct) || 70
                  const critPct = parseInt(form.capacityCriticalPct) || 85
                  const configuredLimitEps = !form.capacityUnlimited && form.capacityLimitEps.trim() !== ''
                    ? parseFloat(form.capacityLimitEps)
                    : null
                  const runtimeEps = editingRow?.runtime.currentEps ?? null
                  // Current usage pct against configured limit
                  const liveUsagePct = configuredLimitEps != null && configuredLimitEps > 0 && runtimeEps != null
                    ? Math.round((runtimeEps / configuredLimitEps) * 100)
                    : null
                  const healthLabel =
                    form.capacityUnlimited ? 'No Limit'
                    : liveUsagePct == null ? '—'
                    : liveUsagePct >= critPct ? `${liveUsagePct}% Capacity`
                    : liveUsagePct >= warnPct ? `${liveUsagePct}% Capacity`
                    : `${liveUsagePct}% Capacity`
                  const healthColor =
                    form.capacityUnlimited ? 'text-slate-600 dark:text-gdc-muted border-slate-600 bg-slate-700/30'
                    : liveUsagePct == null ? 'text-slate-500 dark:text-gdc-muted border-slate-700 bg-transparent'
                    : liveUsagePct >= critPct ? 'text-red-300 border-red-500/40 bg-red-500/10'
                    : liveUsagePct >= warnPct ? 'text-amber-300 border-amber-500/40 bg-amber-500/10'
                    : 'text-emerald-300 border-emerald-500/40 bg-emerald-500/10'
                  const healthStatusLabel =
                    form.capacityUnlimited ? null
                    : liveUsagePct == null ? null
                    : liveUsagePct >= critPct ? 'Critical'
                    : liveUsagePct >= warnPct ? 'Warning'
                    : 'Healthy'

                  return (
                    <>
                      {/* ── Destination Summary ── */}
                      <div className="rounded-xl border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section p-4">
                        <p className="mb-3 text-[10px] font-semibold uppercase tracking-widest text-slate-500 dark:text-gdc-muted">Destination Summary</p>
                        <div className="space-y-2.5 text-[12px]">
                          {([
                            { label: 'Type', value: form.destination_type },
                            { label: 'Protocol', value: protocolLabel(form) },
                            {
                              label: 'Endpoint',
                              value: form.destination_type === 'WEBHOOK_POST'
                                ? (form.url.trim() || '—')
                                : (form.host.trim() && form.port.trim() ? `${form.host.trim()}:${form.port.trim()}` : '—'),
                            },
                            {
                              label: 'Status',
                              value: form.enabled ? 'Enabled' : 'Disabled',
                              color: form.enabled ? 'text-emerald-400' : 'text-slate-500 dark:text-gdc-muted',
                            },
                            {
                              label: 'Capacity',
                              value: form.capacityUnlimited
                                ? 'No limit'
                                : (configuredLimitEps != null ? `${configuredLimitEps.toLocaleString()} EPS` : '—'),
                            },
                            { label: 'Warning at', value: `${warnPct}%` },
                            { label: 'Critical at', value: `${critPct}%` },
                          ] as const).map(({ label, value, color }: { label: string; value: string; color?: string }) => (
                            <div key={label} className="flex items-start justify-between gap-2">
                              <span className="shrink-0 text-slate-500 dark:text-gdc-muted">{label}</span>
                              <span className={cn('text-right font-semibold', color ?? 'text-slate-800 dark:text-slate-200')}>{value}</span>
                            </div>
                          ))}
                          {/* Capacity Health Badge */}
                          {(healthStatusLabel != null || form.capacityUnlimited) && (
                            <div className="flex items-center justify-between gap-2 pt-1">
                              <span className="shrink-0 text-slate-500 dark:text-gdc-muted">Health</span>
                              <span className={cn('inline-flex items-center gap-1 rounded border px-2 py-0.5 text-[10px] font-semibold', healthColor)}>
                                {healthStatusLabel && <span className="h-1.5 w-1.5 rounded-full bg-current opacity-70" />}
                                {healthStatusLabel ? `${healthStatusLabel} · ${healthLabel}` : healthLabel}
                              </span>
                            </div>
                          )}
                        </div>
                      </div>

                      {/* ── Capacity Recommendation ── */}
                      <CapacityRecommendationCard
                        currentEps={runtimeEps}
                        peakEps={null}
                        configuredLimitEps={configuredLimitEps}
                        unlimited={form.capacityUnlimited}
                        warningPct={warnPct}
                        criticalPct={critPct}
                        onApply={(eps) => setForm((s) => ({ ...s, capacityLimitEps: String(eps), capacityUnlimited: false }))}
                      />

                      {/* ── Test Connection Result ── */}
                      {probeResult && <TestConnectionResultCard result={probeResult} />}

                      {/* ── Capacity Gauge Preview ── */}
                      <CapacityGaugePreviewCard
                        warningPct={warnPct}
                        criticalPct={critPct}
                        limitEps={configuredLimitEps}
                        unlimited={form.capacityUnlimited}
                      />
                    </>
                  )
                })()}
              </div>

            </form>

            {/* ── Dialog footer ── */}
            <div className="flex shrink-0 items-center justify-between gap-3 border-t border-slate-200/80 dark:border-gdc-border px-6 py-4">
              <button type="button" onClick={closeSheet} disabled={saving} className="inline-flex h-10 items-center px-3 text-[13px] font-semibold text-slate-500 hover:text-slate-700 disabled:opacity-50 dark:text-slate-300">
                Cancel
              </button>
              <div className="flex items-center gap-3">
                <button
                  type="button"
                  onClick={() => void onProbeForm()}
                  disabled={probeBusy || !canTestDestinations}
                  className="inline-flex h-10 min-w-[140px] items-center justify-center gap-1.5 rounded-md border border-slate-200/80 dark:border-gdc-border bg-white dark:bg-gdc-section px-4 text-[13px] font-semibold text-slate-800 dark:text-slate-200 hover:border-slate-500 disabled:opacity-60"
                >
                  {probeBusy ? 'Testing…' : '⊸ Test Connection'}
                </button>
                <button
                  form="dest-form"
                  type="submit"
                  disabled={saving || validateCapacityForm(form) !== null}
                  className="inline-flex h-10 min-w-[140px] items-center justify-center rounded-md bg-gdc-primary px-4 text-[13px] font-semibold text-white hover:bg-violet-700 disabled:opacity-60"
                >
                  {saving ? 'Saving…' : sheetMode === 'create' ? 'Save Destination' : 'Save Changes'}
                </button>
              </div>
            </div>

          </div>
        </div>
      )}

      {/* ─── Test Result Toast ────────────────────────────────────────────────── */}
      {testBottomToast && (
        <div
          role="status"
          aria-live="polite"
          className={cn(
            'fixed bottom-4 left-1/2 z-[60] w-[min(100%,560px)] -translate-x-1/2 rounded-lg border px-4 py-3 shadow-xl',
            testBottomToast.success
              ? 'border-emerald-300 bg-emerald-50 dark:border-emerald-500/50 dark:bg-emerald-950/95'
              : 'border-red-300 bg-red-50 dark:border-red-500/50 dark:bg-red-950/95',
          )}
        >
          <div className="flex gap-3">
            {testBottomToast.success ? (
              <CheckCircle2 className="mt-0.5 h-5 w-5 shrink-0 text-emerald-400" aria-hidden />
            ) : (
              <AlertCircle className="mt-0.5 h-5 w-5 shrink-0 text-red-400" aria-hidden />
            )}
            <div className="min-w-0 flex-1">
              <p className="text-[13px] font-semibold text-slate-900 dark:text-slate-50">
                Connection test · {testBottomToast.destinationName}
              </p>
              <p className="mt-1 line-clamp-3 text-[12px] leading-snug text-slate-700 dark:text-slate-300">
                <span className={testBottomToast.success ? 'text-emerald-700 dark:text-emerald-300' : 'text-red-700 dark:text-red-300'}>
                  {testBottomToast.success ? (testBottomToast.udp ? 'Sent — receipt unconfirmed' : 'Success') : 'Failed'}
                </span>
                {testBottomToast.latencyMs > 0 && (
                  <span className="text-slate-500 dark:text-gdc-muted"> · {testBottomToast.latencyMs.toFixed(1)} ms</span>
                )}
                <span className="text-slate-500 dark:text-gdc-muted"> · {testBottomToast.message}</span>
              </p>
              {testBottomToast.tlsDetail && (
                <p data-testid="tls-test-detail" className="mt-1 text-[11px] font-mono text-slate-600 dark:text-gdc-muted">
                  TLS · {testBottomToast.tlsDetail.verifyMode ?? '—'}
                  {testBottomToast.tlsDetail.negotiatedVersion ? ` · ${testBottomToast.tlsDetail.negotiatedVersion}` : ''}
                  {testBottomToast.tlsDetail.cipher ? ` · ${testBottomToast.tlsDetail.cipher}` : ''}
                  {testBottomToast.tlsDetail.serverName ? ` · sni=${testBottomToast.tlsDetail.serverName}` : ''}
                </p>
              )}
            </div>
            <button
              type="button"
              onClick={dismissTestToast}
              className="shrink-0 rounded p-1 text-slate-500 hover:bg-white/10 hover:text-slate-800 dark:text-slate-200"
              aria-label="Dismiss test result"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>
      )}

      {deleteModal && (
        <DangerousActionDialog
          open
          onOpenChange={(open) => {
            if (!open && !deleteBusy) setDeleteModal(null)
          }}
          title="Delete destination permanently?"
          targetName={`${deleteModal.row.name} (Destination #${deleteModal.row.id})`}
          impactBullets={[
            'Removes this destination configuration permanently.',
            'Every route that uses this destination must be removed from its stream first.',
            ...deleteHistoryBullets(),
          ]}
          dependencies={[
            { label: 'Connected routes', count: Math.max(deleteModal.row.routes?.length ?? 0, deleteImpact.status === 'ready' && deleteImpact.impact.destination_id === deleteModal.row.id ? deleteImpact.impact.routes : 0) },
            { label: 'Streams using destination', count: Math.max(deleteModal.row.streams_using_count ?? 0, deleteImpact.status === 'ready' && deleteImpact.impact.destination_id === deleteModal.row.id ? deleteImpact.impact.streams : 0) },
          ]}
          recoveryLinks={[
            ...(deleteModal.row.routes ?? []).slice(0, 10).map((route) => ({
              label: `${route.stream_name} (Stream #${route.stream_id}, Route #${route.route_id})`,
              to: streamEditWizardStepPath(String(route.stream_id), 'destinations'),
            })),
            ...((deleteModal.row.routes?.length ?? 0) > 0 || (deleteImpact.status === 'ready' && deleteImpact.impact.routes > 0)
              ? [{ label: 'View current destination dependencies', to: destinationDetailPath(String(deleteModal.row.id)) }]
              : []),
          ]}
          blockReason={deleteBlockReason(deleteModal.row)}
          reversibility="Active destination deletion is permanent. Saved configuration revisions and audit records are retained under their retention rules. Disable instead to stop delivery while keeping configuration."
          confirmMode="type-name"
          expectedTypeName={deleteModal.row.name}
          typeNameValue={deleteModal.confirm}
          onTypeNameChange={(value) => setDeleteModal((m) => (m ? { ...m, confirm: value } : m))}
          primaryLabel="Delete destination"
          busy={deleteBusy}
          error={localError}
          onConfirm={() => void executeDelete()}
          dataTestId="destination-delete-dialog"
        />
      )}
      {disableDialogRow ? (
        <DangerousActionDialog
          open
          onOpenChange={(open) => {
            if (!open && actionBusyId == null) setDisableDialogRow(null)
          }}
          title="Disable destination?"
          targetName={disableDialogRow.name}
          impactBullets={[
            'Stops delivery on routes that use this destination.',
            'Configuration is kept — re-enable when ready.',
            'Events processed while this destination is disabled may be skipped. Re-enabling does not automatically catch up; review available Replay recovery or source reprocessing.'
          ]}
          dependencies={
            disableDialogRow.routes.length > 0
              ? [
                  { label: 'Connected routes', count: disableDialogRow.routes.length },
                  { label: 'Streams using destination', count: disableDialogRow.streams_using_count },
                ]
              : []
          }
          reversibility="Reversible configuration — enabling resumes new delivery, not automatic backfill."
          risk="medium"
          primaryLabel="Disable destination"
          busy={actionBusyId === disableDialogRow.id}
          error={localError}
          onConfirm={() => void executeDisableDestination()}
          dataTestId="destination-disable-dialog"
        />
      ) : null}
      {discardConfirmOpen ? (
        <DangerousActionDialog
          open
          onOpenChange={(open) => {
            if (!open) setDiscardConfirmOpen(false)
          }}
          title="Discard unsaved destination changes?"
          targetName={form.name.trim() || 'Destination'}
          impactBullets={[
            'Unsaved edits in this editor will be discarded.',
            'The destination on the server is unchanged until you save.',
          ]}
          reversibility="Your current draft will be lost. Re-open the destination to continue editing."
          risk="medium"
          primaryLabel="Discard changes"
          onConfirm={() => finishCancelledSheet()}
          dataTestId="destination-discard-dirty-dialog"
        />
      ) : null}
    </div>
  )
}

// suppress warnings
void Link
void destinationDetailPath
