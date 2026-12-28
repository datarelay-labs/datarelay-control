import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { StepConfig } from './step-config'
import { buildInitialState, type WizardConfigState, type WizardState } from './wizard-state'

function withRequestBody(body: string): WizardState {
  const state = buildInitialState()
  return {
    ...state,
    stream: { ...state.stream, requestBody: body },
  }
}

function ControlledStepConfig({ onPatch }: { onPatch?: (patch: Partial<WizardConfigState>) => void }) {
  const [state, setState] = useState<WizardState>(() => buildInitialState())
  return (
    <StepConfig
      state={state}
      onChange={(patch) => {
        setState((prev) => ({ ...prev, stream: { ...prev.stream, ...patch } }))
        onPatch?.(patch)
      }}
    />
  )
}

describe('StepConfig', () => {
  it('says that a changed remote file is read again and points to Deduplication (F-2723)', () => {
    const state = buildInitialState()
    state.connector.sourceType = 'REMOTE_FILE_POLLING'
    render(<StepConfig state={state} section="request" onChange={vi.fn()} />)
    const note = screen.getByTestId('remote-file-reread-note')
    expect(note).toHaveTextContent(/read again from the start/i)
    expect(note).toHaveTextContent(/Deduplication/)
  })

  it('gives the Stream name and Endpoint path inputs programmatic labels (F-007)', () => {
    render(<ControlledStepConfig />)
    expect(screen.getByLabelText('Stream name *')).toBeInstanceOf(HTMLInputElement)
    expect(screen.getByLabelText('Endpoint path *')).toBeInstanceOf(HTMLInputElement)
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  // C7: on the old code the Edit page Request tab analyzed only the base request (limit=20, no body)
  // of a stream whose saved request is incremental, showed "Body: none" and raised a false
  // CHECKPOINT_VARIABLE_MISSING / FULL_FETCH_RISK warning.
  it('E-057 synchronizes a saved incremental query limit on operator edit', async () => {
    const user = userEvent.setup()
    const patches: Array<Partial<WizardConfigState>> = []
    const starting = buildInitialState()
    const initial: WizardState = {
      ...starting,
      stream: {
        ...starting.stream,
        params: [{ id: 'limit-row', key: 'limit', value: '20' }],
        incrementalRequestPattern: 'query_params',
        incrementalRequestDraft: 'after={{checkpoint.value}}\nlimit=20',
      },
    }
    function Editable() {
      const [state, setState] = useState(initial)
      return <StepConfig state={state} onChange={(patch) => {
        patches.push(patch)
        setState((prev) => ({ ...prev, stream: { ...prev.stream, ...patch } }))
      }} />
    }
    const { container } = render(<Editable />)
    const valueField = container.querySelector<HTMLInputElement>('input[placeholder="value"]')
    expect(valueField).not.toBeNull()
    await user.clear(valueField!)
    await user.type(valueField!, '25')
    expect(valueField).toHaveValue('25')
    expect(patches.some((patch) => patch.incrementalRequestDraft?.includes('limit=25'))).toBe(true)
    expect(screen.getByTestId('wizard-connect-incremental-request')).toHaveTextContent('limit=25')
    expect(screen.queryByText(/Incremental request overrides Request Configuration/)).not.toBeInTheDocument()
  })

  it('E-057 exposes a deliberately different advanced override instead of silently claiming a base value', () => {
    const starting = buildInitialState()
    const state: WizardState = {
      ...starting,
      stream: {
        ...starting.stream,
        params: [{ id: 'limit-row', key: 'limit', value: '25' }],
        incrementalRequestPattern: 'query_params',
        incrementalRequestDraft: 'after={{checkpoint.value}}\nlimit=50',
      },
    }
    render(<StepConfig state={state} onChange={vi.fn()} />)
    expect(screen.getByRole('alert')).toHaveTextContent('Incremental request overrides Request Configuration for limit.')
    expect(screen.getByRole('alert')).toHaveTextContent('scheduled polling will use the template values')
  })

  describe('saved incremental request (C7)', () => {
    function incrementalState(pattern: WizardConfigState['incrementalRequestPattern'], draft: string): WizardState {
      const state = buildInitialState()
      return {
        ...state,
        stream: {
          ...state.stream,
          httpMethod: 'POST',
          params: [{ id: 'p1', key: 'limit', value: '20' }],
          requestBody: '',
          checkpointSourcePath: '$.creationTime',
          incrementalRequestPattern: pattern,
          incrementalRequestDraft: draft,
        },
      }
    }

    it('shows the saved incremental request and does not warn about a missing checkpoint variable', () => {
      const draft = '{\n  "from": "{{checkpoint.last_timestamp}}",\n  "to": "{{now}}"\n}'
      render(<StepConfig state={incrementalState('json_body', draft)} onChange={vi.fn()} />)

      expect(screen.getByTestId('wizard-connect-incremental-request')).toHaveTextContent('{{checkpoint.last_timestamp}}')
      expect(screen.getByText('Body: configured')).toBeInTheDocument()
      expect(screen.queryByText('CHECKPOINT_VARIABLE_MISSING')).not.toBeInTheDocument()
      expect(screen.queryByText('FULL_FETCH_RISK')).not.toBeInTheDocument()
    })

    it('still warns when the saved request really lacks a checkpoint variable', () => {
      render(<StepConfig state={incrementalState('custom', '{"from":"2024-01-01T00:00:00Z"}')} onChange={vi.fn()} />)

      expect(screen.getByText('CHECKPOINT_VARIABLE_MISSING')).toBeInTheDocument()
      expect(screen.getByText('FULL_FETCH_RISK')).toBeInTheDocument()
    })
  })

  it('does not ask event array/checkpoint before API test', () => {
    const state = buildInitialState()
    render(<StepConfig state={state} onChange={vi.fn()} />)
    expect(screen.queryByText('Event array path')).not.toBeInTheDocument()
    expect(screen.queryByText('Checkpoint mode')).not.toBeInTheDocument()
    expect(screen.getByText('JSON Request Body (optional)')).toBeInTheDocument()
    expect(screen.queryByText('Use Example Body')).not.toBeInTheDocument()
    expect(screen.queryByText('Insert Sample Payload')).not.toBeInTheDocument()
    expect(screen.queryByText(/Stellar _search body/)).not.toBeInTheDocument()
  })

  it('does not show the incremental fetch templates section on the wizard HTTP Request step', () => {
    const state = buildInitialState()
    render(<StepConfig state={state} onChange={vi.fn()} />)
    expect(screen.queryByText('Incremental fetch templates')).not.toBeInTheDocument()
    expect(
      screen.queryAllByRole('button', { name: 'Use Incremental Fetch Template' }),
    ).toHaveLength(0)
    expect(screen.queryByText('Checkpoint & runtime variables')).not.toBeInTheDocument()
  })

  it('defaults the Body template selector to "None / Empty body" with an empty textarea', () => {
    const state = buildInitialState()
    render(<StepConfig state={state} onChange={vi.fn()} />)
    const select = screen.getByLabelText('Body template') as HTMLSelectElement
    expect(select.value).toBe('none')
    const textarea = screen.getByLabelText('JSON Request Body') as HTMLTextAreaElement
    expect(textarea.value).toBe('')
  })

  it('renders the compact template variables list', () => {
    const state = buildInitialState()
    render(<StepConfig state={state} onChange={vi.fn()} />)
    expect(screen.getByText('{{checkpoint.last_timestamp}}')).toBeInTheDocument()
    expect(screen.getByText('{{checkpoint.cursor}}')).toBeInTheDocument()
    expect(screen.getByText('{{now}}')).toBeInTheDocument()
    expect(screen.getByText('{{start_ts}}')).toBeInTheDocument()
    expect(screen.getByText('{{end_ts}}')).toBeInTheDocument()
  })

  it('fills the textarea with the Elasticsearch / Stellar Search template when selected', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn<[Partial<WizardConfigState>], void>()
    const state = buildInitialState()
    render(<StepConfig state={state} onChange={onChange} />)

    const select = screen.getByLabelText('Body template')
    await user.selectOptions(select, 'elasticsearch_stellar')

    expect(onChange).toHaveBeenCalledTimes(1)
    const patch = onChange.mock.calls[0]![0]
    expect(patch.requestBody).toContain('"size": 100')
    expect(patch.requestBody).toContain('"timestamp": "asc"')
    expect(patch.requestBody).toContain('"_id": "asc"')
    expect(patch.requestBody).toContain('"filter": []')
  })

  it('inserts checkpoint placeholder when Incremental Timestamp Polling is selected', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn<[Partial<WizardConfigState>], void>()
    render(<StepConfig state={buildInitialState()} onChange={onChange} />)

    await user.selectOptions(screen.getByLabelText('Body template'), 'incremental_timestamp')

    const patch = onChange.mock.calls[0]![0]
    expect(patch.requestBody).toContain('{{checkpoint.last_timestamp}}')
    expect(patch.requestBody).toContain('{{now}}')
  })

  it('inserts cursor placeholder when Cursor Pagination is selected', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn<[Partial<WizardConfigState>], void>()
    render(<StepConfig state={buildInitialState()} onChange={onChange} />)

    await user.selectOptions(screen.getByLabelText('Body template'), 'cursor_pagination')

    const patch = onChange.mock.calls[0]![0]
    expect(patch.requestBody).toContain('{{checkpoint.cursor}}')
  })

  it('clears the textarea when None / Empty body is selected after a template', async () => {
    const user = userEvent.setup()
    const patches: Array<Partial<WizardConfigState>> = []
    const confirmSpy = vi.spyOn(window, 'confirm')
    render(<ControlledStepConfig onPatch={(p) => patches.push(p)} />)

    await user.selectOptions(screen.getByLabelText('Body template'), 'empty_json')
    expect(patches[0]?.requestBody).toBe('{}')

    await user.selectOptions(screen.getByLabelText('Body template'), 'none')
    expect(patches[1]?.requestBody).toBe('')
    expect(confirmSpy).not.toHaveBeenCalled()
  })

  it('replaces a non-empty body immediately without asking for confirmation', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn<[Partial<WizardConfigState>], void>()
    const confirmSpy = vi.spyOn(window, 'confirm')
    const state = withRequestBody('{"keep":"me"}')
    render(<StepConfig state={state} onChange={onChange} />)

    await user.selectOptions(screen.getByLabelText('Body template'), 'security_events')

    expect(confirmSpy).not.toHaveBeenCalled()
    expect(onChange).toHaveBeenCalledTimes(1)
    const patch = onChange.mock.calls[0]![0]
    expect(patch.requestBody).toContain('"severity"')
    expect(patch.requestBody).toContain('"high"')
    expect(patch.requestBody).toContain('"critical"')
  })

  it('exposes only checkpoint-driven pagination controls that affect runtime requests', () => {
    const state = buildInitialState()
    state.stream.paginationType = 'Cursor based'
    state.stream.paginationCursorParam = 'cursor'
    render(<StepConfig state={state} section="advanced" onChange={vi.fn()} />)

    expect(screen.getByDisplayValue('Cursor based')).toBeInTheDocument()
    expect(screen.getByPlaceholderText('e.g. cursor, page, or offset')).toHaveValue('cursor')
    expect(screen.getByText(/checkpoint-driven/i)).toBeInTheDocument()
    expect(screen.getByText('{{checkpoint.next_cursor}}')).toBeInTheDocument()
    expect(screen.queryByText('Page size (limit)')).not.toBeInTheDocument()
    expect(screen.queryByText('Max pages (optional)')).not.toBeInTheDocument()
  })
})
