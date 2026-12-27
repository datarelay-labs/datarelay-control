/** Regressions for the Route Processing defects of Browser Feature Scenario run 27. */
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import type { MappingUIConfigResponse } from '../../../api/types/gdcApi'
import { WizardSharedProcessingSection } from '../route-processing/wizard-global-processing-section'
import { EnrichmentRulesEditor } from './enrichment-rules-editor'
import { defaultRuleForType, QUICK_ADD_PRESETS, type WizardEnrichmentRule } from './enrichment-rules-model'
import { RouteClassificationOverridesSection } from './route-classification-overrides-section'
import { computeDeployReadiness } from './wizard-deploy-readiness'
import {
  buildInitialState,
  buildRouteProtectionOverrideFromGlobal,
  computeReviewGateTerms,
  normalizeWizardRouteDraft,
  wizardTransformReady,
} from './wizard-state'
import { wizardMappingStateFromUiConfig } from './wizard-stream-hydrate'

describe('F-2715: pass-through needs no mapping', () => {
  it('is accepted by the review gate and the Deploy checklist for an HTTP source', () => {
    const state = buildInitialState()
    state.enrichment = [{ ...defaultRuleForType('static', 0), fieldName: 'product', staticValue: 'x' }]
    expect(computeReviewGateTerms(state).mappingReady).toBe(true)
    const transform = computeDeployReadiness(state).categories.find((item) => item.key === 'transform')
    expect(transform?.summary).not.toMatch(/Add at least one output field/)
  })

  it('still asks for an output field when unmapped fields are dropped', () => {
    const state = buildInitialState()
    state.unmappedFieldsPolicy = 'drop_unmapped'
    expect(wizardTransformReady(state)).toBe(false)
  })

  it('does not take an empty full-event expression for pass-through', () => {
    const state = buildInitialState()
    state.mappingMode = 'full_event_jsonata'
    expect(wizardTransformReady(state)).toBe(false)
  })
})

describe('F-2736: a Route that switches to its own Protection', () => {
  it('starts with the override the shared step already has for it', () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      { key: 'a', detectedField: '$.email', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
      { key: 'b', detectedField: '$.phone', protectionAction: 'hash', deliveryBehavior: 'continue' },
    ]
    state.dataProtection.routeOverrides = [
      {
        key: 'o',
        fieldPath: 'email',
        routeDraftKey: 'r1',
        protectionAction: 'remove',
        deliveryBehavior: 'block',
        enabled: true,
      },
    ]
    const actions = (routeKey: string) =>
      buildRouteProtectionOverrideFromGlobal(state.dataProtection, routeKey).intents.map((intent) => [
        intent.detectedField,
        intent.protectionAction,
        intent.deliveryBehavior,
      ])
    expect(actions('r1')).toEqual([
      ['$.email', 'remove', 'block'],
      ['$.phone', 'hash', 'continue'],
    ])
    expect(actions('r2')[0]).toEqual(['$.email', 'mask_partial', 'continue'])
  })
})

describe('F-2728: full-event settings', () => {
  it('are not shown as mapping rows after a change of mode', () => {
    const state = wizardMappingStateFromUiConfig({
      mapping: {
        field_mappings: { user: '$.actor.name', jsonata_expression: '{ "a": 1 }', mapping_mode: 'full_event_regex' },
      },
    } as unknown as MappingUIConfigResponse)
    expect(state.mapping.map((row) => row.outputField)).toEqual(['user'])
  })
})

describe('F-2729 / F-2730: guided Transform rules', () => {
  const editor = (rules: WizardEnrichmentRule[], onChange = vi.fn()) => {
    render(<EnrichmentRulesEditor rules={rules} onChange={onChange} hideAddMenu />)
    return onChange
  }

  it('offers the Lookup filter only when a saved Lookup rule exists', () => {
    editor([])
    expect(screen.queryByRole('button', { name: /^Lookup/ })).not.toBeInTheDocument()
  })

  it('keeps a saved Lookup rule reachable', () => {
    editor([defaultRuleForType('lookup', 0)])
    expect(screen.getByRole('button', { name: 'Lookup (1)' })).toBeInTheDocument()
  })

  it('adds a common field without a value of another vendor', async () => {
    const onChange = editor([])
    for (const preset of QUICK_ADD_PRESETS) await userEvent.click(screen.getByRole('button', { name: preset.field }))
    const added = onChange.mock.calls.map(([rules]) => (rules as WizardEnrichmentRule[])[0])
    expect(added.map((rule) => rule.staticValue)).toEqual(QUICK_ADD_PRESETS.map(() => ''))
    expect(defaultRuleForType('calculated', 0).expression).toBe('')
    expect(defaultRuleForType('conditional', 0).conditions.map((c) => [c.when, c.then])).toEqual([['', '']])
  })
})

describe('F-2739: shared Classification and Policy', () => {
  it('says what the shared values are and where to change them', async () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      { key: 'a', detectedField: '$.email', protectionAction: 'mask_partial', deliveryBehavior: 'quarantine' },
    ]
    const onTabChange = vi.fn()
    render(<WizardSharedProcessingSection state={state} activeTab="transform" onTabChange={onTabChange} />)
    const note = screen.getByTestId('shared-classification-policy-note')
    expect(note).toHaveTextContent('Shared Classification:')
    expect(note).toHaveTextContent('$.email')
    await userEvent.click(screen.getByRole('button', { name: 'Data Protection' }))
    expect(onTabChange).toHaveBeenCalledWith('data_protection')
  })

  it('numbers a Route as the other lists do', () => {
    const drafts = [1, 2, 3].map((n) => normalizeWizardRouteDraft({ key: `r${n}`, destinationId: n }))
    render(
      <RouteClassificationOverridesSection
        state={{
          routeClassificationOverrides: [
            { key: 'c', routeDraftKey: 'r3', classificationLevel: 'CONFIDENTIAL', enabled: true },
          ],
        }}
        routeDrafts={[drafts[2]]}
        allRouteDrafts={drafts}
        onChange={vi.fn()}
      />,
    )
    expect(screen.getAllByText(/Route 3 \(/).length).toBeGreaterThan(0)
    expect(screen.queryByText(/Route 1 \(/)).not.toBeInTheDocument()
  })
})
