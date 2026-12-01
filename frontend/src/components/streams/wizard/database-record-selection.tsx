import type { WizardState } from './wizard-state'
import { databaseCheckpointIssue, databaseSampleRows } from './wizard-database-sample'
import { UnionSchemaStatusCard } from './union-schema-status-card'

export function DatabaseRecordSelection({ state }: { state: WizardState }) {
  const rows = databaseSampleRows(state.apiTest.parsedJson ?? state.apiTest.rawResponse)
  const column = state.stream.dbCheckpointColumn.trim()
  const mode = state.stream.dbCheckpointMode.toUpperCase()
  const issue = databaseCheckpointIssue(state)
  const schema = state.apiTest.unionSchema
  const hasSample = state.apiTest.status === 'success' && state.apiTest.ok
  return (
    <section className="space-y-3 rounded-xl border border-slate-200 p-4 dark:border-gdc-border dark:bg-gdc-card" data-testid="database-record-selection">
      <h3 className="text-sm font-semibold text-slate-900 dark:text-slate-100">Record Selection</h3>
      <p className="text-xs text-slate-600 dark:text-gdc-muted">
        Each SQL result row is one event. No JSON extraction path or separate HTTP sync position is required.
      </p>
      <dl className="grid gap-2 rounded-lg border border-slate-200 p-3 text-xs text-slate-700 dark:border-gdc-border dark:text-slate-200 sm:grid-cols-2">
        <div><dt className="font-semibold">Record source</dt><dd>SQL result rows (entire row)</dd></div>
        <div><dt className="font-semibold">Runtime sync</dt><dd data-testid="database-record-sync">{mode === 'NONE' ? 'Full query each poll' : column || 'Checkpoint column missing'}</dd></div>
        {mode === 'COMPOSITE_ORDER' && <div><dt className="font-semibold">Order column</dt><dd>{state.stream.dbCheckpointOrderColumn || 'Not selected'}</dd></div>}
        <div><dt className="font-semibold">Sample evidence</dt><dd>{rows.length ? `${rows.length} returned rows · preview cap 25` : schema ? `${schema.total_events} events in saved Union Schema` : hasSample ? 'No returned rows' : 'Run Test to fetch sample rows'}</dd></div>
      </dl>
      <p className="text-xs text-slate-600 dark:text-gdc-muted">
        Change the SQL checkpoint column in Connect → Request Configuration. Preview does not advance the runtime checkpoint.
      </p>
      {issue && <p role="alert" className="text-xs text-amber-700 dark:text-amber-300">{issue}</p>}
      {schema && <UnionSchemaStatusCard state={state} extractedEventCount={rows.length || schema.total_events} />}
      {rows.length > 0 && <pre className="max-h-72 overflow-auto rounded-lg bg-slate-50 p-3 text-xs text-slate-800 dark:bg-gdc-section dark:text-slate-200">{JSON.stringify(rows[0], null, 2)}</pre>}
    </section>
  )
}
