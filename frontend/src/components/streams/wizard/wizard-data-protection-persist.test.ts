import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  buildDataProtectionPersistPreview,
  persistWizardDataProtectionIntents,
  protectionActionNeedsFieldRule,
  resolveWizardProtectionIntents,
} from './wizard-data-protection-persist'
import { buildInitialState } from './wizard-state'

vi.mock('../../../api/gdcPolicy', () => ({
  createPolicyRule: vi.fn(async () => ({ rule: { id: 1 } })),
}))

vi.mock('../../../api/gdcClassification', () => ({
  createClassificationRule: vi.fn(async () => ({ rule: { id: 2 } })),
}))

vi.mock('../../../api/gdcProtection', () => ({
  replaceWizardDataProtectionRules: vi.fn(
    async (_streamId: number, body: { policy_rules: unknown[]; classification_rules: unknown[] }) => ({
      stream_id: 42,
      removed: {},
      created: { protection: 1, policy: body.policy_rules.length, classification: body.classification_rules.length },
      skipped: [],
      rule_ids: {},
    }),
  ),
  wizardProtectionActionToMode: (action: string) => {
    if (action === 'mask_partial') return 'partial_mask'
    if (action === 'mask_full') return 'full_mask'
    if (action === 'tokenize') return 'tokenization'
    if (action === 'hash') return 'hash'
    if (action === 'drop_field') return 'drop_field'
    return 'partial_mask'
  },
}))

vi.mock('../../../api/gdcRuntimePreview', () => ({
  runEnrichmentExecPreview: vi.fn(async ({ mapped_event }: { mapped_event: Record<string, unknown> }) => ({
    final_event: mapped_event,
    warnings: [],
    message: 'ok',
  })),
  runTransformPreview: vi.fn(async ({
    sample_event,
    field_mappings,
  }: {
    sample_event: Record<string, unknown>
    field_mappings: Record<string, unknown>
  }) => {
    const transformed: Record<string, unknown> = {}
    for (const [outputField, sourcePath] of Object.entries(field_mappings)) {
      if (typeof sourcePath !== 'string' || outputField === 'transform_rules') continue
      const segments = sourcePath.replace(/^\$\.?/, '').split('.').filter(Boolean)
      let value: unknown = sample_event
      for (const segment of segments) {
        if (value == null || typeof value !== 'object' || Array.isArray(value)) {
          value = undefined
          break
        }
        value = (value as Record<string, unknown>)[segment]
      }
      transformed[outputField] = value
    }
    return {
      transformed_result: transformed,
      message: 'ok',
      save_blocked: false,
      warnings: [],
      errors: [],
      field_results: [],
    }
  }),
}))

import { replaceWizardDataProtectionRules } from '../../../api/gdcProtection'

function replaceBody(index = 0) {
  return vi.mocked(replaceWizardDataProtectionRules).mock.calls[index]?.[1] as {
    protection_rules: Array<{ field_path: string; protection_mode: string }>
    policy_rules: Array<{ action_type: string; condition_json: unknown }>
    classification_rules: unknown[]
  }
}
import { runTransformPreview } from '../../../api/gdcRuntimePreview'

describe('wizard-data-protection-persist', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('does not flag enforcement incomplete for masking intents', () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      {
        key: 'a',
        detectedField: '$.email',
        protectionAction: 'mask_partial',
        deliveryBehavior: 'continue',
      },
    ]
    const preview = buildDataProtectionPersistPreview(state.dataProtection)
    expect(preview.enforcementIncomplete).toBe(false)
    expect(preview.warnings.some((w) => w.includes('runtime detection'))).toBe(false)
  })

  it('does not flag enforcement incomplete for audit-only intents', () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      {
        key: 'a',
        detectedField: '$.user.email',
        protectionAction: 'audit',
        deliveryBehavior: 'continue',
      },
    ]
    const preview = buildDataProtectionPersistPreview(state.dataProtection)
    expect(preview.enforcementIncomplete).toBe(false)
  })

  it('persists policy, classification, and protection rules', async () => {
    const state = buildInitialState()
    state.mapping = [{ id: 'm1', outputField: 'email', sourceJsonPath: '$.user.email' }]
    state.apiTest.extractedEvents = [{ user: { email: 'a@b.c' } }]
    state.dataProtection.intents = [
      {
        key: 'a',
        detectedField: '$.email',
        protectionAction: 'mask_partial',
        deliveryBehavior: 'quarantine',
      },
      {
        key: 'b',
        detectedField: '$.token',
        protectionAction: 'mask_full',
        deliveryBehavior: 'block',
      },
    ]
    state.apiTest.extractedEvents = [{ user: { email: 'a@b.c' }, token: 'secret' }]
    state.mapping = [
      { id: 'm1', outputField: 'email', sourceJsonPath: '$.user.email' },
      { id: 'm2', outputField: 'token', sourceJsonPath: '$.token' },
    ]

    const result = await persistWizardDataProtectionIntents(42, state)
    expect(result.saved).toBe(true)
    expect(result.classificationRulesCreated).toBe(2)
    expect(result.protectionRulesCreated).toBe(1)
    expect(replaceWizardDataProtectionRules).toHaveBeenCalledTimes(1)
    // Two audit rules and one holding rule: Block has none (F-2828).
    expect(replaceBody().policy_rules).toHaveLength(3)
    expect(replaceBody().classification_rules).toHaveLength(2)
    expect(replaceBody().protection_rules).toEqual(
      expect.arrayContaining([expect.objectContaining({ field_path: '$.email', protection_mode: 'partial_mask' })]),
    )
    expect(result.enforcementIncomplete).toBe(false)
  })

  it('resolves mapping rename before persist', async () => {
    const state = buildInitialState()
    state.mapping = [{ id: 'm1', outputField: 'email', sourceJsonPath: '$.user.email' }]
    state.apiTest.extractedEvents = [{ user: { email: 'a@b.c' } }]
    state.dataProtection.intents = [
      {
        key: 'a',
        detectedField: '$.user.email',
        protectionAction: 'mask_partial',
        deliveryBehavior: 'continue',
      },
    ]
    const resolved = await resolveWizardProtectionIntents(state)
    expect(resolved.errors).toEqual([])
    expect(resolved.resolved[0]?.resolvedPath).toBe('$.email')
  })

  it('stores no holding rule for block delivery: blocked events must not be releasable (F-2828)', async () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      {
        key: 'a',
        detectedField: '$.secret',
        protectionAction: 'audit',
        deliveryBehavior: 'block',
      },
    ]
    await persistWizardDataProtectionIntents(7, state)
    expect(replaceBody().policy_rules).toEqual([
      expect.objectContaining({ action_type: 'audit_only', condition_json: { sensitivity_class: 'secret' } }),
    ])
  })

  it('holds only the field whose Delivery Behavior is Quarantine (BFS F-1802)', async () => {
    const state = buildInitialState()
    state.mapping = [
      { id: 'm1', outputField: 'email', sourceJsonPath: '$.email' },
      { id: 'm2', outputField: 'birth', sourceJsonPath: '$.dob' },
    ]
    state.apiTest.extractedEvents = [{ email: 'a@b.c', dob: '1990-01-01' }]
    state.dataProtection.intents = [
      { key: 'a', detectedField: '$.email', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
      { key: 'b', detectedField: '$.dob', protectionAction: 'mask_partial', deliveryBehavior: 'quarantine' },
    ]
    await persistWizardDataProtectionIntents(7, state)
    expect(replaceBody().policy_rules).toEqual([
      {
        name: 'Wizard: personal data delivery',
        enabled: true,
        condition_json: { sensitivity_class: 'pii' },
        action_type: 'audit_only',
      },
      {
        name: 'Wizard: personal data delivery ($.dob)',
        enabled: true,
        condition_json: { sensitivity_class: 'pii', field_paths: ['$.dob', '$.birth'] },
        action_type: 'quarantine',
      },
    ])
  })

  it('keeps the classification of an audit-only field (BFS F-303)', async () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      { key: 'a', detectedField: '$.email', protectionAction: 'audit', deliveryBehavior: 'continue' },
    ]
    await persistWizardDataProtectionIntents(7, state)
    expect(replaceBody().protection_rules).toEqual([])
    expect(replaceBody().classification_rules).toEqual([
      expect.objectContaining({ classification_level: 'CONFIDENTIAL', condition_json: { sensitivity_class: 'pii' } }),
    ])
  })

  it('does not lower the level of a secret when it is protected (BFS F-2738)', async () => {
    const state = buildInitialState()
    state.apiTest.extractedEvents = [{ password: 'x' }]
    state.dataProtection.intents = [
      { key: 'a', detectedField: '$.password', protectionAction: 'mask_full', deliveryBehavior: 'continue' },
    ]
    await persistWizardDataProtectionIntents(7, state)
    expect(replaceBody().classification_rules).toEqual([
      expect.objectContaining({ classification_level: 'RESTRICTED', condition_json: { sensitivity_class: 'secret' } }),
    ])
  })

  it('skips persist when no intents configured', async () => {
    const result = await persistWizardDataProtectionIntents(1, buildInitialState())
    expect(result.saved).toBe(true)
    expect(replaceWizardDataProtectionRules).not.toHaveBeenCalled()
  })

  it('clears the wizard rules with an empty replace when Edit Stream removes every intent', async () => {
    const result = await persistWizardDataProtectionIntents(1, buildInitialState(), { replaceExisting: true })
    expect(result.saved).toBe(true)
    expect(replaceWizardDataProtectionRules).toHaveBeenCalledWith(1, {
      protection_rules: [],
      policy_rules: [],
      classification_rules: [],
    })
  })

  it('reports path resolution errors', async () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      {
        key: 'a',
        detectedField: '$.does_not_exist',
        protectionAction: 'hash',
        deliveryBehavior: 'continue',
      },
    ]
    const result = await persistWizardDataProtectionIntents(5, state)
    expect(result.saved).toBe(false)
    expect(result.errors.some((e) => e.includes('does_not_exist'))).toBe(true)
    expect(replaceWizardDataProtectionRules).not.toHaveBeenCalled()
  })

  describe('save validation and atomicity (F-149 / F-150)', () => {
    function stateWithSample() {
      const state = buildInitialState()
      state.apiTest.extractedEvents = [{ id: 7, card: '4111111111116407', user: { email: 'a@b.c' }, src_ip: '10.0.0.1' }]
      state.mapping = [
        { id: 'm1', outputField: 'id', sourceJsonPath: '$.id' },
        { id: 'm2', outputField: 'card', sourceJsonPath: '$.card' },
      ]
      return state
    }

    it('accepts a path that is present in the loaded sample even when the mapping preview is unavailable', async () => {
      vi.mocked(runTransformPreview).mockRejectedValue(new Error('preview unavailable'))
      const state = stateWithSample()
      state.dataProtection.intents = [
        { key: 'a', detectedField: '$.card', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
        { key: 'b', detectedField: '$.src_ip', protectionAction: 'mask_full', deliveryBehavior: 'continue' },
      ]
      const resolved = await resolveWizardProtectionIntents(state)
      expect(resolved.errors).toEqual([])
      expect(resolved.resolved.map((item) => item.resolvedPath).sort()).toEqual(['$.card', '$.src_ip'])
    })

    it('writes nothing when any protection path cannot be resolved', async () => {
      const state = stateWithSample()
      state.dataProtection.intents = [
        { key: 'a', detectedField: '$.card', protectionAction: 'mask_partial', deliveryBehavior: 'quarantine' },
        { key: 'b', detectedField: '$.not_in_sample', protectionAction: 'hash', deliveryBehavior: 'quarantine' },
      ]
      const result = await persistWizardDataProtectionIntents(9, state)
      expect(result.saved).toBe(false)
      expect(result.errors.join(' ')).toContain('$.not_in_sample')
      expect(replaceWizardDataProtectionRules).not.toHaveBeenCalled()
    })

    it('reports a rejected replace without claiming any rule was saved', async () => {
      vi.mocked(replaceWizardDataProtectionRules).mockRejectedValueOnce(new Error('422: protection rejected'))
      const state = stateWithSample()
      state.dataProtection.intents = [
        { key: 'a', detectedField: '$.card', protectionAction: 'mask_partial', deliveryBehavior: 'quarantine' },
      ]
      const result = await persistWizardDataProtectionIntents(9, state)
      expect(result.saved).toBe(false)
      expect(result.errors.join(' ')).toContain('protection rejected')
      expect(result.policyRulesCreated).toBe(0)
      expect(result.classificationRulesCreated).toBe(0)
    })

    it('keeps a saved rule whose field the loaded sample happens not to contain (BFS F-1403)', async () => {
      const saved = stateWithSample()
      const intent = { key: 'a', detectedField: '$.dob', protectionAction: 'mask_full' as const, deliveryBehavior: 'continue' as const }
      saved.dataProtection.intents = [intent]
      const edited = stateWithSample()
      edited.dataProtection.intents = [{ ...intent, deliveryBehavior: 'quarantine' }]
      const kept = await resolveWizardProtectionIntents(edited, saved)
      expect(kept.errors).toEqual([])
      expect(kept.resolved.map((item) => item.resolvedPath)).toEqual(['$.dob'])
      expect(kept.warnings.join(' ')).toMatch(/not in the loaded sample/)
      // A field that only this draft names is still refused.
      expect((await resolveWizardProtectionIntents(edited, stateWithSample())).errors).toHaveLength(1)
      // So is a field this draft removed from the mapping.
      saved.mapping = [{ id: 'm', outputField: 'dob', sourceJsonPath: '$.user.dob' }]
      expect((await resolveWizardProtectionIntents(edited, saved)).errors).toHaveLength(1)
    })

    it('neither refuses nor moves a saved rule when other fields end in the same name (F-2829)', async () => {
      const intent = { key: 'n', detectedField: '$.news.email', protectionAction: 'hash' as const, deliveryBehavior: 'continue' as const }
      for (const sample of [{ email: 'a@b.c', user: { email: 'a@b.c' }, ts: 1 }, { email: 'a@b.c', ts: 1 }]) {
        const saved = buildInitialState()
        saved.apiTest.extractedEvents = [sample]
        saved.dataProtection.intents = [intent]
        const edited = buildInitialState()
        edited.apiTest.extractedEvents = [sample]
        edited.dataProtection.intents = [
          intent,
          { key: 't', detectedField: '$.ts', protectionAction: 'hash', deliveryBehavior: 'continue' },
        ]
        const result = await resolveWizardProtectionIntents(edited, saved)
        expect(result.errors).toEqual([])
        expect(result.resolved.map((item) => item.resolvedPath)).toEqual(['$.news.email', '$.ts'])
      }
    })

    it('explains that no sample is loaded instead of claiming the path does not exist', async () => {
      const state = buildInitialState()
      state.dataProtection.intents = [
        { key: 'a', detectedField: '$.card', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
      ]
      const result = await resolveWizardProtectionIntents(state)
      expect(result.errors.join(' ')).toMatch(/no sample event is loaded/)
    })
  })

  it('shows protection skip warnings from direct upsert response', async () => {
    vi.mocked(replaceWizardDataProtectionRules).mockResolvedValueOnce({
      stream_id: 42,
      removed: {},
      created: { protection: 0, policy: 1, classification: 0 },
      rule_ids: {},
      skipped: [
        {
          field_path: '$.email',
          reason: '$.email already has a runtime protection rule. Wizard rule was skipped.',
          existing_rule_id: 99,
        },
      ],
    })

    const state = buildInitialState()
    state.mapping = [{ id: 'm1', outputField: 'email', sourceJsonPath: '$.user.email' }]
    state.apiTest.extractedEvents = [{ user: { email: 'a@b.c' } }]
    state.dataProtection.intents = [
      {
        key: 'a',
        detectedField: '$.email',
        protectionAction: 'mask_partial',
        deliveryBehavior: 'continue',
      },
    ]

    const result = await persistWizardDataProtectionIntents(42, state)
    expect(result.saved).toBe(true)
    expect(result.protectionRulesCreated).toBe(0)
    expect(result.warnings).toContain(
      '$.email already has a runtime protection rule. Wizard rule was skipped.',
    )
  })

  it('persists drop_field protection mode without silently masking', async () => {
    const state = buildInitialState()
    state.mapping = [{ id: 'm1', outputField: 'ssn', sourceJsonPath: '$.ssn' }]
    state.apiTest.extractedEvents = [{ ssn: '123-45-6789' }]
    state.dataProtection.intents = [
      {
        key: 'legacy-remove',
        detectedField: '$.ssn',
        protectionAction: 'drop_field',
        deliveryBehavior: 'continue',
      },
    ]

    const result = await persistWizardDataProtectionIntents(42, state)
    expect(result.saved).toBe(true)
    expect(replaceBody().protection_rules).toEqual(
      expect.arrayContaining([expect.objectContaining({ field_path: '$.ssn', protection_mode: 'drop_field' })]),
    )
    expect(replaceBody().protection_rules.every((rule) => rule.protection_mode !== 'partial_mask')).toBe(true)
  })

  it('identifies field-level protection actions', () => {
    expect(protectionActionNeedsFieldRule('audit')).toBe(false)
    expect(protectionActionNeedsFieldRule('mask_partial')).toBe(true)
    expect(protectionActionNeedsFieldRule('drop_field')).toBe(true)
  })
})
