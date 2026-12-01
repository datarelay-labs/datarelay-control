import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { buildInitialState, buildStreamConfigPayload } from './wizard-state'
import { applyDatabaseSample, databaseCheckpointIssue } from './wizard-database-sample'
import { wizardSampleStepGateReady } from './wizard-step-gates'
import { DatabaseRecordSelection } from './database-record-selection'

function sampled() {
  const state = buildInitialState()
  state.connector.sourceType = 'DATABASE_QUERY'
  state.stream.sqlQuery = 'SELECT id, updated_at FROM logs'
  state.apiTest = applyDatabaseSample({ ...state.apiTest, status: 'success', ok: true,
    statusCode: 200, finishedAt: 123, parsedJson: [{ id: 1, updated_at: '2026-01-01' }, { id: 2, updated_at: '2026-01-02' }] })
  return state
}

describe('SQL record selection contract', () => {
  it('uses complete SQL rows and no duplicate JSONPath checkpoint', () => {
    const state = sampled()
    expect(state.apiTest.extractedEvents).toHaveLength(2)
    expect(state.apiTest.unionSchema?.total_events).toBe(2)
    expect(wizardSampleStepGateReady(state)).toBe(true)
    expect(buildStreamConfigPayload(state)).toMatchObject({ checkpoint_mode: 'NONE' })
    render(<DatabaseRecordSelection state={state} />)
    expect(screen.getByTestId('database-record-sync')).toHaveTextContent('Full query each poll')
    expect(screen.getByText('2 returned rows · preview cap 25')).toBeInTheDocument()
    expect(screen.queryByText('Advanced (Custom)')).not.toBeInTheDocument()
  })

  it('uses the same selected SQL column for readiness and persistence', () => {
    const state = sampled()
    state.stream.dbCheckpointColumn = 'id'
    state.stream.dbCheckpointMode = 'SINGLE_COLUMN'
    expect(databaseCheckpointIssue(state)).toBeNull()
    expect(wizardSampleStepGateReady(state)).toBe(true)
    expect(buildStreamConfigPayload(state)).toMatchObject({ checkpoint_mode: 'SINGLE_COLUMN', checkpoint_column: 'id' })
    state.stream.dbCheckpointColumn = 'missing'
    expect(wizardSampleStepGateReady(state)).toBe(false)
    render(<DatabaseRecordSelection state={state} />)
    expect(screen.getByRole('alert')).toHaveTextContent('absent from the sample')
  })

  it('retains composite order and shows the saved configuration without raw samples', () => {
    const state = sampled()
    state.stream.dbCheckpointMode = 'COMPOSITE_ORDER'
    state.stream.dbCheckpointColumn = 'updated_at'
    state.stream.dbCheckpointOrderColumn = 'id'
    state.apiTest.parsedJson = null
    state.apiTest.rawResponse = null
    expect(databaseCheckpointIssue(state)).toBeNull()
    expect(wizardSampleStepGateReady(state)).toBe(true)
    expect(buildStreamConfigPayload(state)).toMatchObject({ checkpoint_mode: 'COMPOSITE_ORDER', checkpoint_column: 'updated_at', checkpoint_order_column: 'id' })
    render(<DatabaseRecordSelection state={state} />)
    expect(screen.getByTestId('database-record-sync')).toHaveTextContent('updated_at')
    expect(screen.getByText('2 events in saved Union Schema')).toBeInTheDocument()
    state.stream.dbCheckpointOrderColumn = ''
    expect(wizardSampleStepGateReady(state)).toBe(false)
  })
})
