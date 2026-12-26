import { useCallback, useEffect, useState } from 'react'
import {
  fetchStreamDeduplication,
  saveStreamDeduplication,
  streamDeduplicationConfigWithKey,
  type StreamDeduplicationConfig,
} from '../../api/gdcRuntimeUi'
import { formatApiErrorMessage } from '../../lib/api-error-message'

/** The key currently persisted on the stream ('' = deduplication off). */
function persistedKey(config: StreamDeduplicationConfig | null): string {
  if (!config?.enabled) return ''
  return String(config.key_field === 'custom_jsonpath' ? config.custom_jsonpath ?? '' : config.key_field ?? '')
}

type Props = {
  streamId: number
  /** Deduplication changes the running pipeline, so it follows the Edit page's stop-first rule. */
  running: boolean
  readOnly?: boolean
  /** Events are posted to the Stream (webhook): every request is an execution of its own. */
  pushIngest?: boolean
  /**
   * Called after a confirmed save. The save changes the stream row, whose `updated_at` is the
   * revision token of the Edit page's draft, so the page adopts the new token (BFS F-201).
   */
  onSaved?: () => void | Promise<void>
}

/**
 * Discoverable Deduplication control on the stream Edit page (manifest `wizard.feature.dedup`, F-132).
 * Before this, the only surface was a field inside the legacy API Test page that nothing linked to.
 */
export function StreamDeduplicationCard({ streamId, running, readOnly = false, pushIngest = false, onSaved }: Props) {
  const [loaded, setLoaded] = useState(false)
  const [config, setConfig] = useState<StreamDeduplicationConfig | null>(null)
  const [draftKey, setDraftKey] = useState('')
  const [scope, setScope] = useState<StreamDeduplicationConfig['scope']>('current_run')
  const [windowHours, setWindowHours] = useState('24')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<{ tone: 'ok' | 'err'; text: string } | null>(null)

  useEffect(() => {
    let cancelled = false
    void (async () => {
      const current = await fetchStreamDeduplication(streamId)
      if (cancelled) return
      setConfig(current)
      setDraftKey(persistedKey(current))
      setScope(current?.scope ?? 'current_run')
      setWindowHours(String(current?.window_hours ?? 24))
      setLoaded(true)
    })()
    return () => {
      cancelled = true
    }
  }, [streamId])

  const savedKey = persistedKey(config)
  const windowValid = scope !== 'last_n_hours' || (Number.isSafeInteger(Number(windowHours)) && Number(windowHours) > 0)
  const dirty = draftKey.trim() !== savedKey.trim() || scope !== (config?.scope ?? 'current_run') ||
    (scope === 'last_n_hours' && Number(windowHours) !== (config?.window_hours ?? 24))
  const blockedReason = readOnly
    ? 'You do not have permission to change deduplication.'
    : running
      ? 'Stop the stream before changing deduplication.'
      : null

  const save = useCallback(async () => {
    if (blockedReason || !windowValid || !config) return
    setBusy(true)
    setMessage(null)
    try {
      const wanted = streamDeduplicationConfigWithKey({ ...config, scope, window_hours: scope === 'last_n_hours' ? Number(windowHours) : null }, draftKey)
      await saveStreamDeduplication(streamId, wanted)
      const readBack = await fetchStreamDeduplication(streamId)
      if (!readBack || readBack.enabled !== wanted.enabled || readBack.key_field !== wanted.key_field ||
          readBack.custom_jsonpath !== wanted.custom_jsonpath || readBack.duplicate_handling !== wanted.duplicate_handling ||
          readBack.scope !== wanted.scope || readBack.window_hours !== wanted.window_hours) {
        throw new Error(
          'Saved deduplication settings do not match the requested key, scope or window. Reload before retrying.',
        )
      }
      setConfig(readBack)
      setDraftKey(persistedKey(readBack))
      setScope(readBack.scope)
      setWindowHours(String(readBack.window_hours ?? 24))
      setMessage({ tone: 'ok', text: wanted.enabled ? 'Deduplication saved and confirmed.' : 'Deduplication turned off.' })
      await onSaved?.()
    } catch (error) {
      setMessage({ tone: 'err', text: formatApiErrorMessage(error, 'Could not save deduplication.') })
    } finally {
      setBusy(false)
    }
  }, [blockedReason, config, draftKey, scope, windowHours, windowValid, streamId, onSaved])

  return (
    <section
      className="mt-4 rounded-lg border border-slate-200/80 bg-white p-3 text-[12px] dark:border-gdc-border dark:bg-gdc-card"
      aria-labelledby="stream-dedup-heading"
      data-testid="stream-dedup-card"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 id="stream-dedup-heading" className="text-[13px] font-semibold text-slate-900 dark:text-slate-100">
          Deduplication
        </h3>
        <span className="text-[11px] text-slate-500 dark:text-gdc-mutedStrong" data-testid="stream-dedup-state">
          {!loaded ? 'Loading…' : !config ? 'Unavailable' : savedKey ? `On · key ${savedKey}` : 'Off'}
        </span>
      </div>
      <p className="mt-1 text-slate-600 dark:text-gdc-muted">
        Skip events whose key was already seen within the selected scope. Leave the key empty to turn
        deduplication off. Use a field name such as <code>event_id</code> or a JSONPath such as <code>$.id</code>.
      </p>
      <div className="mt-2 flex flex-wrap items-end gap-2">
        <label className="block min-w-[14rem] flex-1">
          <span className="font-medium text-slate-700 dark:text-slate-200">Deduplication key</span>
          <input
            type="text"
            value={draftKey}
            onChange={(e) => setDraftKey(e.target.value)}
            disabled={!loaded || !config || busy || blockedReason != null}
            placeholder="event_id or $.id (empty = off)"
            data-testid="stream-dedup-key-input"
            className="mt-1 h-8 w-full rounded border border-slate-300 bg-white px-2 font-mono text-[11px] disabled:opacity-60 dark:border-gdc-border dark:bg-gdc-elevated dark:text-slate-100"
          />
        </label>
        <label className="block min-w-[12rem] flex-1">
          <span className="font-medium text-slate-700 dark:text-slate-200">Deduplication scope</span>
          <select value={scope} onChange={(e) => setScope(e.target.value as StreamDeduplicationConfig['scope'])}
            disabled={!loaded || !config || busy || blockedReason != null}
            data-testid="stream-dedup-scope"
            className="mt-1 h-8 w-full rounded border border-slate-300 bg-white px-2 text-[11px] dark:border-gdc-border dark:bg-gdc-elevated dark:text-slate-100">
            <option value="current_run">Current run only</option>
            <option value="checkpoint_window">Since last checkpoint</option>
            <option value="last_n_hours">Recent hours (across runs)</option>
          </select>
        </label>
        {scope === 'last_n_hours' && <label className="block">
          <span className="font-medium text-slate-700 dark:text-slate-200">Window (hours)</span>
          <input type="number" min={1} step={1} value={windowHours} onChange={(e) => setWindowHours(e.target.value)}
            disabled={!loaded || !config || busy || blockedReason != null}
            data-testid="stream-dedup-window"
            className="mt-1 h-8 w-24 rounded border border-slate-300 bg-white px-2 text-[11px] dark:border-gdc-border dark:bg-gdc-elevated dark:text-slate-100" />
        </label>}
        <button
          type="button"
          onClick={() => void save()}
          disabled={!loaded || !config || busy || !dirty || !windowValid || blockedReason != null}
          data-testid="stream-dedup-save"
          className="inline-flex h-8 items-center rounded-md bg-violet-600 px-3 text-[12px] font-semibold text-white hover:bg-violet-700 disabled:cursor-not-allowed disabled:opacity-50"
        >
          {busy ? 'Saving…' : 'Save deduplication'}
        </button>
      </div>
      <p className="mt-2 text-[11px] text-slate-600 dark:text-gdc-muted" data-testid="stream-dedup-scope-description">
        {scope === 'current_run'
          ? pushIngest
            ? 'Only duplicates within one webhook request are skipped. To skip an event the sender posts again, choose Recent hours.'
            : 'Only duplicates within a single execution are skipped. The next poll starts a new key set.'
          : scope === 'checkpoint_window'
            ? 'Uses successful-delivery registry entries since the latest recorded checkpoint; without a checkpoint, uses available retained history.'
            : 'Uses successful-delivery registry entries within the selected number of hours.'}
        {scope !== 'current_run' && ' Historical coverage is bounded by retained logs and the latest 500 registry entries; it is not an exactly-once guarantee.'}
      </p>
      {!windowValid && <p role="alert" className="text-xs text-red-700 dark:text-red-300">Enter a positive whole number of hours.</p>}
      {blockedReason ? (
        <p className="mt-1 text-amber-700 dark:text-amber-300" data-testid="stream-dedup-blocked">
          {blockedReason}
        </p>
      ) : null}
      {message ? (
        <p
          role={message.tone === 'err' ? 'alert' : 'status'}
          className={message.tone === 'err' ? 'mt-1 text-red-700 dark:text-red-300' : 'mt-1 text-emerald-700 dark:text-emerald-300'}
          data-testid="stream-dedup-message"
        >
          {message.text}
        </p>
      ) : null}
    </section>
  )
}
