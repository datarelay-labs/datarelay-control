import type { WizardApiTestState, WizardState } from './wizard-state'
import { unionSchemaFromExtractedEvents } from '../../../utils/unionSchema'
import { appendObservedFieldPath } from '../../../utils/observedSchemaPaths'

export function databaseSampleRows(value: unknown): Array<Record<string, unknown>> {
  if (!Array.isArray(value)) return []
  return value.filter((row): row is Record<string, unknown> => row != null && typeof row === 'object' && !Array.isArray(row))
}

/** Database adapter emits each result row as one event; do not apply HTTP JSONPath extraction. */
export function applyDatabaseSample(next: WizardApiTestState): WizardApiTestState {
  if (next.status !== 'success' || !next.ok) return next
  const rows = databaseSampleRows(next.parsedJson ?? next.rawResponse)
  return { ...next, extractedEvents: rows, eventCount: rows.length, unionSchema: unionSchemaFromExtractedEvents(rows) }
}

export function databaseCheckpointIssue(state: Pick<WizardState, 'stream' | 'apiTest'>): string | null {
  const stream = state.stream
  const mode = stream.dbCheckpointMode.trim().toUpperCase() || 'NONE'
  if (mode === 'NONE') return null
  const primary = stream.dbCheckpointColumn.trim()
  const order = (stream.dbCheckpointOrderColumn ?? '').trim()
  if (!['SINGLE_COLUMN', 'COMPOSITE_ORDER'].includes(mode)) return 'Select a supported SQL checkpoint mode.'
  if (!primary || (mode === 'COMPOSITE_ORDER' && (!order || order === primary))) return 'Configure the required distinct SQL checkpoint columns in Connect.'
  if (![primary, ...(mode === 'COMPOSITE_ORDER' ? [order] : [])].every(name => /^[A-Za-z_][A-Za-z0-9_]*$/.test(name))) {
    return 'SQL checkpoint columns must be simple identifiers (letters, digits and underscores).'
  }
  const rows = databaseSampleRows(state.apiTest.parsedJson ?? state.apiTest.rawResponse)
  const schema = state.apiTest.unionSchema
  for (const name of mode === 'COMPOSITE_ORDER' ? [primary, order] : [primary]) {
    if (rows.length > 0 && !rows.every(row => Object.prototype.hasOwnProperty.call(row, name))) {
      return `SQL checkpoint column "${name}" is absent from the sample result. Adjust the SELECT or checkpoint column.`
    }
    if (rows.length === 0 && schema?.fields.length && !schema.fields.some(field => field.field_path === appendObservedFieldPath('$', name))) {
      return `SQL checkpoint column "${name}" is absent from the saved sample schema. Run Test again.`
    }
  }
  return null
}
