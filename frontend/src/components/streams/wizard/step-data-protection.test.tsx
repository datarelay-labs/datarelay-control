import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { StepDataProtection } from './step-data-protection'
import { buildInitialState } from './wizard-state'

describe('StepDataProtection', () => {
  it('F-1305 offers no Schema Drift Policy inside a Route override', () => {
    render(<StepDataProtection state={buildInitialState()} onChange={vi.fn()} showSchemaDriftPolicy={false} />)
    expect(screen.queryByTestId('schema-drift-policy-section')).not.toBeInTheDocument()
    expect(screen.getByTestId('schema-drift-policy-stream-scope-note')).toHaveTextContent('whole Stream')
  })

  it('F-1302 removes the Route overrides together with their field', () => {
    const onChange = vi.fn()
    const state = buildInitialState()
    state.dataProtection.intents = [
      { key: 'row-1', detectedField: '$.email', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
    ]
    state.dataProtection.routeOverrides = [
      { key: 'o1', fieldPath: '$.email', routeDraftKey: 'route-3', protectionAction: 'hash', deliveryBehavior: 'continue', enabled: true },
      { key: 'o2', fieldPath: '$.phone', routeDraftKey: 'route-3', protectionAction: 'hash', deliveryBehavior: 'continue', enabled: true },
    ]
    render(<StepDataProtection state={state} onChange={onChange} />)
    fireEvent.click(screen.getByRole('button', { name: /remove (field|row|protection)/i }))
    expect(onChange).toHaveBeenCalledWith({ intents: [], routeOverrides: [state.dataProtection.routeOverrides[1]] })
  })

  it('renders data protection step without engine terminology', () => {
    const state = buildInitialState()
    state.apiTest.analysis = {
      sampleEvent: { email: 'a@b.c' },
      flatPreviewFields: ['$.email'],
      detectedArrays: [],
      detectedCheckpointCandidates: [],
      previewError: null,
    }

    render(<StepDataProtection state={state} onChange={vi.fn()} />)

    expect(screen.getByTestId('wizard-step-data-protection')).toBeInTheDocument()
    expect(screen.getByText(/Detected Fields/i)).toBeInTheDocument()
    expect(screen.getByText(/Protection Action/i)).toBeInTheDocument()
    expect(screen.getByText(/Delivery Behavior/i)).toBeInTheDocument()
    expect(screen.queryByText(/Remove from delivery/i)).not.toBeInTheDocument()
    expect(screen.queryByText(/Protection Engine/i)).not.toBeInTheDocument()
    expect(screen.queryByText(/Policy Engine/i)).not.toBeInTheDocument()
    expect(screen.queryByText(/Classification Engine/i)).not.toBeInTheDocument()
  })

  it('adds protection intent rows', () => {
    const onChange = vi.fn()
    const state = buildInitialState()
    render(<StepDataProtection state={state} onChange={onChange} />)

    fireEvent.click(screen.getByTestId('data-protection-add-row'))
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({
        intents: expect.arrayContaining([
          expect.objectContaining({
            detectedField: '',
            protectionAction: 'mask_partial',
            deliveryBehavior: 'continue',
          }),
        ]),
      }),
    )
  })

  it('lists SoT Remove protection action without Remove from delivery wording', () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      { key: 'row-1', detectedField: '$.email', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
    ]
    render(<StepDataProtection state={state} onChange={vi.fn()} />)

    const select = screen.getByDisplayValue('Mask (partial)')
    const options = Array.from(select.querySelectorAll('option')).map((o) => o.textContent)
    expect(options).toEqual(['Audit only', 'Mask (partial)', 'Mask (full)', 'Tokenize', 'Hash', 'Remove'])
    expect(options).not.toContain('Remove from delivery')
    expect(options).not.toContain('Drop')
  })

  it('shows likely sensitive field suggestions', () => {
    const state = buildInitialState()
    state.apiTest.analysis = {
      sampleEvent: { user: { email: 'a@b.c' } },
      flatPreviewFields: ['$.user.email', '$.count'],
      detectedArrays: [],
      detectedCheckpointCandidates: [],
      previewError: null,
    }

    render(<StepDataProtection state={state} onChange={vi.fn()} />)
    expect(screen.getByTestId('data-protection-suggestions')).toBeInTheDocument()
    expect(screen.getByText('$.user.email')).toBeInTheDocument()
  })

  it('keeps the other suggestions after a rule is added for one (F-FUE1-03)', () => {
    const state = buildInitialState()
    state.apiTest.analysis = {
      sampleEvent: { user: { email: 'a@b.c' }, card_number: '4111111111111111' },
      flatPreviewFields: ['$.user.email', '$.card_number'],
      detectedArrays: [],
      detectedCheckpointCandidates: [],
      previewError: null,
    }
    state.dataProtection.intents = [
      { key: 'row-1', detectedField: '$.user.email', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
    ]
    render(<StepDataProtection state={state} onChange={vi.fn()} />)
    const suggestions = screen.getByTestId('data-protection-suggestions')
    expect(suggestions).toHaveTextContent('$.card_number')
    expect(suggestions).not.toHaveTextContent('$.user.email')
  })

  it('renders schema drift policy section with defaults', () => {
    const state = buildInitialState()
    render(<StepDataProtection state={state} onChange={vi.fn()} />)

    expect(screen.getByTestId('schema-drift-policy-section')).toBeInTheDocument()
    expect(screen.getByTestId('schema-drift-unknown-normal-field-policy-pass_through')).toBeChecked()
    expect(screen.getByTestId('schema-drift-unknown-sensitive-field-policy-auto_protect')).toBeChecked()
  })

  it('orders schema drift policy before protection rules', () => {
    const state = buildInitialState()
    render(<StepDataProtection state={state} onChange={vi.fn()} />)

    const drift = screen.getByTestId('schema-drift-policy-section')
    const rules = screen.getByTestId('protection-rules-section')
    expect(drift.compareDocumentPosition(rules) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('keeps schema drift settings outside protection rules section', () => {
    const state = buildInitialState()
    render(<StepDataProtection state={state} onChange={vi.fn()} />)

    const rules = screen.getByTestId('protection-rules-section')
    expect(rules).not.toContainElement(screen.getByTestId('schema-drift-unknown-normal-field-policy-group'))
    expect(rules).not.toContainElement(screen.getByTestId('schema-drift-unknown-sensitive-field-policy-group'))
  })

  it('persists schema drift policy changes via onChange', () => {
    const onChange = vi.fn()
    const state = buildInitialState()
    render(<StepDataProtection state={state} onChange={onChange} />)

    fireEvent.click(screen.getByTestId('schema-drift-unknown-normal-field-policy-quarantine'))
    expect(onChange).toHaveBeenCalledWith({ unknownNormalFieldPolicy: 'quarantine' })

    fireEvent.click(screen.getByTestId('schema-drift-unknown-sensitive-field-policy-require_review'))
    expect(onChange).toHaveBeenCalledWith({ unknownSensitiveFieldPolicy: 'require_review' })
  })

  it('adds route override for an intent field', () => {
    const onChange = vi.fn()
    const state = buildInitialState()
    state.dataProtection.intents = [
      { key: 'row-1', detectedField: '$.email', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
    ]
    state.destinations.routeDrafts = [
      { key: 'r1', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]

    render(<StepDataProtection state={state} onChange={onChange} />)
    fireEvent.click(screen.getByTestId('route-override-add-row-1'))

    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({
        routeOverrides: expect.arrayContaining([
          expect.objectContaining({
            fieldPath: '$.email',
            routeDraftKey: 'r1',
            protectionAction: 'tokenize',
            enabled: true,
          }),
        ]),
      }),
    )
  })

  it('shows effective preview when overrides exist', () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      { key: 'row-1', detectedField: '$.email', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
    ]
    state.dataProtection.routeOverrides = [
      {
        key: 'o1',
        fieldPath: '$.email',
        routeDraftKey: 'r1',
        protectionAction: 'tokenize',
        deliveryBehavior: 'continue',
        enabled: true,
      },
    ]
    state.destinations.routeDrafts = [
      { key: 'r1', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
      { key: 'r2', destinationId: 20, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]

    render(<StepDataProtection state={state} onChange={vi.fn()} />)
    expect(screen.getByTestId('route-override-effective-preview-row-1')).toBeInTheDocument()
    expect(screen.getByText(/tokenize \(override\)/i)).toBeInTheDocument()
  })

  // C4: on the old code every Route row showed the panel's own intent action ("Mask (full)
  // (default)") for both Routes; Route 1 inherits the shared mask_partial rule.
  it('shows the effective protection of each Route, and no Route list on a Route card', () => {
    const shared = buildInitialState()
    shared.dataProtection.intents = [
      { key: 'shared-1', detectedField: '$.email', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
    ]
    const routeIntents = [
      { key: 'row-1', detectedField: '$.email', protectionAction: 'mask_full' as const, deliveryBehavior: 'continue' as const },
    ]
    shared.destinations.routeDrafts = [
      {
        key: 'r1',
        destinationId: 10,
        enabled: true,
        failurePolicy: 'LOG_AND_CONTINUE',
        rateLimitJson: {},
        inherit: { transform: true, protection: true, classification: true, policy: true },
      },
      {
        key: 'r2',
        destinationId: 20,
        enabled: true,
        failurePolicy: 'LOG_AND_CONTINUE',
        rateLimitJson: {},
        inherit: { transform: true, protection: false, classification: true, policy: true },
        overrides: {
          protection: {
            intents: routeIntents,
            unknownNormalFieldPolicy: 'pass_through',
            unknownSensitiveFieldPolicy: 'auto_protect',
          },
        },
      },
    ]
    // Route 2's panel: state scoped to Route 2's intents, as WizardRouteProcessingDetailPanel does.
    const routeScoped = { ...shared, dataProtection: { ...shared.dataProtection, intents: routeIntents } }

    const view = render(<StepDataProtection state={shared} onChange={vi.fn()} />)
    const preview = screen.getByTestId('route-override-effective-preview-shared-1')
    const items = within(preview).getAllByRole('listitem').map((li) => li.textContent)
    expect(items).toEqual([
      'Route 1 (dest #10): Mask (partial) (default)',
      'Route 2 (dest #20): Mask (full) (route)',
    ])
    view.unmount()

    // A Route card edits one Route: it offers no overrides for other Routes (BFS F-1904).
    const sharedIntents = shared.dataProtection.intents
    const card = render(<StepDataProtection state={routeScoped} onChange={vi.fn()} sharedIntents={sharedIntents} />)
    expect(screen.queryByTestId('route-overrides-row-1')).not.toBeInTheDocument()
    expect(screen.queryByTestId('shared-route-override-note-row-1')).not.toBeInTheDocument()
    card.unmount()

    routeScoped.dataProtection.routeOverrides = [
      { key: 'o', fieldPath: '$.email', routeDraftKey: 'r2', protectionAction: 'hash', deliveryBehavior: 'block', enabled: true },
    ]
    render(<StepDataProtection state={routeScoped} onChange={vi.fn()} sharedIntents={sharedIntents} />)
    expect(screen.getByTestId('shared-route-override-note-row-1')).toHaveTextContent('This rule replaces it when you save.')
  })
})
