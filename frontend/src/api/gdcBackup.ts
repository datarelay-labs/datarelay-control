import { requestBlob, requestJson, resolveApiBaseUrl, safeRequestJsonResult } from '../api'
import { GDC_API_PREFIX } from './gdcApiPrefix'

export type ImportMode = 'additive' | 'clone'

export type ImportPreviewCounts = {
  connectors: number
  sources: number
  streams: number
  mappings: number
  enrichments: number
  destinations: number
  routes: number
  checkpoints: number
}

export type ImportPreviewConflict = {
  code: string
  message: string
  details?: Record<string, unknown> | null
}

export type ImportPreviewWarning = {
  code: string
  message: string
}

export type ImportNameConflictChoice = 'skip' | 'rename'

/** A connector/destination of the bundle whose final name already exists (apply needs an explicit choice). */
export type ImportNameConflict = {
  entity_type: 'connector' | 'stream' | 'destination'
  name: string
  export_id: number | null
  existing_ids: number[]
  message: string
}

export type ImportPreviewResult = {
  ok: boolean
  export_kind: string | null
  counts: ImportPreviewCounts
  conflicts: ImportPreviewConflict[]
  warnings: ImportPreviewWarning[]
  unsupported_items: string[]
  name_conflicts?: ImportNameConflict[]
  requires_name_conflict_choice?: boolean
  preview_token: string
}

export type ImportSkippedEntity = {
  entity_type: 'connector' | 'stream' | 'destination' | 'route'
  name: string
  export_id: number | null
  reason: 'NAME_EXISTS' | 'DESTINATION_SKIPPED'
  existing_ids: number[]
}

export type ImportRenamedEntity = {
  entity_type: 'connector' | 'stream' | 'destination'
  name: string
  new_name: string
  entity_id: number
}

/** What a downloaded export reports about its own masking (``export_integrity``); null when unreadable. */
export type BackupExportSummary = {
  secretsMasked: boolean | null
  maskedFieldCount: number | null
  issues: string[]
}

export type ImportSecretReentry = {
  entity_type: 'connector' | 'destination'
  entity_id: number
  name: string
  source_type: string | null
  fields: string[]
  blocks_operation: boolean
  message: string
  edit_path: string
}

export type ImportApplyResult = {
  ok: boolean
  created: {
    connector_ids: number[]
    source_ids: number[]
    stream_ids: number[]
    destination_ids: number[]
  }
  /** Entities not created because their name already exists (on_name_conflict=skip) and routes that needed them. */
  skipped?: ImportSkippedEntity[]
  /** Entities created under a new unique name (on_name_conflict=rename). */
  renamed?: ImportRenamedEntity[]
  /** Created connectors/destinations whose secrets were masked in the bundle and must be re-entered. */
  secrets_to_reenter?: ImportSecretReentry[]
  redirect_path: string | null
  idempotency_key?: string | null
  idempotent_replay?: boolean
}

export type CloneBackupResponse = {
  connector_id: number
  stream_ids: number[]
  redirect_path: string
}

function exportPath(path: string): string {
  return `${resolveApiBaseUrl()}${GDC_API_PREFIX}${path}`
}

export function buildConnectorExportPath(
  connectorId: number,
  opts: {
    include_streams?: boolean
    include_routes?: boolean
    include_checkpoints?: boolean
    include_destinations?: boolean
  } = {},
): string {
  const q = new URLSearchParams()
  if (opts.include_streams === false) q.set('include_streams', 'false')
  if (opts.include_routes === false) q.set('include_routes', 'false')
  if (opts.include_checkpoints === false) q.set('include_checkpoints', 'false')
  if (opts.include_destinations === true) q.set('include_destinations', 'true')
  const qs = q.toString()
  return exportPath(`/backup/connectors/${connectorId}/export${qs ? `?${qs}` : ''}`)
}

export function buildStreamExportPath(
  streamId: number,
  opts: { include_routes?: boolean; include_checkpoints?: boolean; include_destinations?: boolean } = {},
): string {
  const q = new URLSearchParams()
  if (opts.include_routes === false) q.set('include_routes', 'false')
  if (opts.include_checkpoints === false) q.set('include_checkpoints', 'false')
  if (opts.include_destinations === true) q.set('include_destinations', 'true')
  const qs = q.toString()
  return exportPath(`/backup/streams/${streamId}/export${qs ? `?${qs}` : ''}`)
}

export function buildWorkspaceExportPath(opts: { include_checkpoints?: boolean; include_destinations?: boolean } = {}): string {
  const q = new URLSearchParams()
  if (opts.include_checkpoints === false) q.set('include_checkpoints', 'false')
  if (opts.include_destinations === false) q.set('include_destinations', 'false')
  const qs = q.toString()
  return exportPath(`/backup/workspace/export${qs ? `?${qs}` : ''}`)
}

/** Extract ``/api/v1/...`` path from a full export URL built by ``build*ExportPath``. */
function exportUrlToApiPath(url: string): string {
  const marker = '/api/v1/'
  const idx = url.indexOf(marker)
  if (idx >= 0) return url.slice(idx)
  try {
    const parsed = new URL(url)
    return `${parsed.pathname}${parsed.search}`
  } catch {
    return url
  }
}

/** Read ``export_integrity`` from the downloaded file so the UI states what the export really masked. */
async function summarizeExportBlob(blob: Blob): Promise<BackupExportSummary> {
  const unknown: BackupExportSummary = { secretsMasked: null, maskedFieldCount: null, issues: [] }
  try {
    if (typeof blob.text !== 'function') return unknown
    const parsed = JSON.parse(await blob.text()) as { export_integrity?: Record<string, unknown> } | null
    const integrity = parsed?.export_integrity
    if (!integrity || typeof integrity !== 'object') return unknown
    return {
      secretsMasked: typeof integrity.secrets_masked === 'boolean' ? integrity.secrets_masked : null,
      maskedFieldCount: typeof integrity.masked_field_count === 'number' ? integrity.masked_field_count : null,
      issues: Array.isArray(integrity.issues) ? integrity.issues.map((i) => String(i)) : [],
    }
  } catch {
    return unknown
  }
}

export async function downloadBackupUrl(url: string, filename: string): Promise<BackupExportSummary> {
  const path = exportUrlToApiPath(url)
  const { blob, filename: fromHeader } = await requestBlob(path, { method: 'GET' })
  const summary = await summarizeExportBlob(blob)
  const href = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = href
  a.download = fromHeader ?? filename
  a.rel = 'noopener'
  a.click()
  URL.revokeObjectURL(href)
  return summary
}

export async function postImportPreview(bundle: unknown, mode: ImportMode): Promise<ImportPreviewResult> {
  return requestJson<ImportPreviewResult>(`${GDC_API_PREFIX}/backup/import/preview`, {
    method: 'POST',
    body: JSON.stringify({ bundle, mode }),
  })
}

export async function postImportApply(
  bundle: unknown,
  mode: ImportMode,
  previewToken: string,
  opts: {
    confirm?: boolean
    clone_name_suffix?: string
    idempotency_key?: string
    on_name_conflict?: ImportNameConflictChoice
  } = {},
): Promise<ImportApplyResult> {
  return requestJson<ImportApplyResult>(`${GDC_API_PREFIX}/backup/import/apply`, {
    method: 'POST',
    body: JSON.stringify({
      bundle,
      mode,
      preview_token: previewToken,
      confirm: opts.confirm ?? true,
      clone_name_suffix: opts.clone_name_suffix ?? ' (copy)',
      ...(opts.idempotency_key ? { idempotency_key: opts.idempotency_key } : {}),
      ...(opts.on_name_conflict ? { on_name_conflict: opts.on_name_conflict } : {}),
    }),
  })
}

export async function postCloneConnector(connectorId: number, nameSuffix?: string): Promise<CloneBackupResponse> {
  return requestJson<CloneBackupResponse>(`${GDC_API_PREFIX}/backup/connectors/${connectorId}/clone`, {
    method: 'POST',
    body: JSON.stringify({ name_suffix: nameSuffix ?? ' (copy)' }),
  })
}

export async function postCloneStream(streamId: number, nameSuffix?: string): Promise<CloneBackupResponse> {
  return requestJson<CloneBackupResponse>(`${GDC_API_PREFIX}/backup/streams/${streamId}/clone`, {
    method: 'POST',
    body: JSON.stringify({ name_suffix: nameSuffix ?? ' (copy)' }),
  })
}

export type CurlImportDraft = {
  draft_kind: string
  connector: Record<string, unknown>
  source_config_json: Record<string, unknown>
  stream: {
    name: string
    stream_type: string
    enabled: boolean
    status: string
    config_json: Record<string, unknown>
    polling_interval: number
  }
  parsed: Record<string, unknown>
  warnings: string[]
  parse_errors: string[]
  secrets_included: boolean
}

export type CurlParseResult = {
  ok: boolean
  draft: CurlImportDraft | null
  warnings: string[]
  parse_errors: string[]
}

export type PostmanRequestSummary = {
  item_id: string
  name: string
  folder_path: string
  method: string
  url_preview: string
}

export type PostmanParseResult = {
  ok: boolean
  items: PostmanRequestSummary[]
  draft: CurlImportDraft | null
  warnings: string[]
  parse_errors: string[]
}

export async function postCurlParse(curlCommand: string, connectorName?: string): Promise<CurlParseResult> {
  const res = await safeRequestJsonResult<CurlParseResult>(`${GDC_API_PREFIX}/backup/curl/parse`, {
    method: 'POST',
    body: JSON.stringify({ curl_command: curlCommand, connector_name: connectorName ?? null }),
  })
  if (!res.ok) throw new Error('message' in res ? res.message : 'Curl parse failed')
  return res.data
}

export async function postPostmanParse(
  collection: Record<string, unknown>,
  opts: { itemId?: string; connectorName?: string } = {},
): Promise<PostmanParseResult> {
  const path = `${GDC_API_PREFIX}/backup/postman/parse`
  const res = await safeRequestJsonResult<PostmanParseResult>(path, {
    method: 'POST',
    body: JSON.stringify({
      collection,
      item_id: opts.itemId ?? null,
      connector_name: opts.connectorName ?? null,
    }),
  })
  if (!res.ok) throw new Error('message' in res ? res.message : 'Postman parse failed')
  return res.data
}
