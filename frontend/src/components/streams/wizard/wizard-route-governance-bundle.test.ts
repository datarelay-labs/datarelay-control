import { beforeEach, describe, expect, it, vi } from 'vitest'
import { inferWizardSensitivityClass } from './wizard-data-protection-fields'
import { buildInitialState, DEFAULT_ROUTE_PROCESSING_INHERIT, type WizardRouteDraft } from './wizard-state'

const fetchRouteProtectionRules = vi.fn()
const replaceRouteProtectionRules = vi.fn()
const fetchRouteProtectionEffective = vi.fn()
const fetchRouteClassificationRules = vi.fn()
const replaceRouteClassificationRules = vi.fn()
const fetchRouteClassificationEffective = vi.fn()
const fetchRoutePolicyRules = vi.fn()
const fetchRoutePolicyEffective = vi.fn()
const fetchStreamGovernance = vi.fn()

vi.mock('../../../api/gdcRouteProtection', () => ({
  fetchRouteProtectionRules: (...args: unknown[]) => fetchRouteProtectionRules(...args),
  replaceRouteProtectionRules: (...args: unknown[]) => replaceRouteProtectionRules(...args),
  fetchRouteProtectionEffective: (...args: unknown[]) => fetchRouteProtectionEffective(...args),
}))

vi.mock('../../../api/gdcRouteClassification', () => ({
  fetchRouteClassificationRules: (...args: unknown[]) => fetchRouteClassificationRules(...args),
  replaceRouteClassificationRules: (...args: unknown[]) => replaceRouteClassificationRules(...args),
  fetchRouteClassificationEffective: (...args: unknown[]) => fetchRouteClassificationEffective(...args),
}))

vi.mock('../../../api/gdcRoutePolicy', () => ({
  fetchRoutePolicyRules: (...args: unknown[]) => fetchRoutePolicyRules(...args),
  fetchRoutePolicyEffective: (...args: unknown[]) => fetchRoutePolicyEffective(...args),
}))

vi.mock('../../../api/gdcStreamGovernance', () => ({
  fetchStreamGovernance: (...args: unknown[]) => fetchStreamGovernance(...args),
}))

import {
  applyRouteGovernanceHydration,
  expectedRouteGovernanceProcessingStatus,
  hydrateRouteGovernanceDrafts,
  routeClassificationOverridePersistPayload,
  persistWizardRouteGovernanceBundles,
  routeGovernanceConcernDisposition,
  sharedDeliveryByField,
  verifyWizardRouteGovernanceEffective,
} from './wizard-route-governance-bundle'

function draft(partial: Partial<WizardRouteDraft> & Pick<WizardRouteDraft, 'key'>): WizardRouteDraft {
  return {
    destinationId: 10,
    enabled: true,
    failurePolicy: 'LOG_AND_CONTINUE',
    rateLimitJson: {},
    inherit: { ...DEFAULT_ROUTE_PROCESSING_INHERIT },
    ...partial,
  }
}

const emailIntent = {
  key: 'i1',
  detectedField: '$.email',
  protectionAction: 'mask_partial' as const,
  deliveryBehavior: 'quarantine' as const,
}

function protectionBundleDraft(key: string): WizardRouteDraft {
  return draft({
    key,
    inherit: { transform: true, protection: false, classification: true, policy: true },
    overrides: {
      protection: {
        intents: [emailIntent],
        unknownNormalFieldPolicy: 'pass_through',
        unknownSensitiveFieldPolicy: 'auto_protect',
      },
    },
  })
}

function classificationBundleDraft(key: string): WizardRouteDraft {
  return draft({
    key,
    inherit: { transform: true, protection: false, classification: false, policy: true },
    overrides: {
      protection: {
        intents: [{ ...emailIntent, deliveryBehavior: 'continue' }],
        unknownNormalFieldPolicy: 'pass_through',
        unknownSensitiveFieldPolicy: 'auto_protect',
      },
    },
  })
}

function policyBundleDraft(key: string, behavior: 'continue' | 'quarantine' | 'block' = 'block'): WizardRouteDraft {
  return draft({
    key,
    inherit: { transform: true, protection: true, classification: true, policy: false },
    overrides: { policy: { deliveryBehavior: behavior } },
  })
}

function emptyRules(routeId: number) {
  return { route_id: routeId, stream_id: 100, rules: [], rule_count: 0, protection_enabled: true }
}

function effective(routeId: number, processing_status: 'Inherited' | 'Overridden' | 'Mixed') {
  return {
    route_id: routeId,
    stream_id: 100,
    persisted_source: processing_status === 'Inherited' ? 'stream' : 'route',
    fallback_used: processing_status === 'Inherited',
    rule_count: processing_status === 'Inherited' ? 0 : 1,
    processing_status,
    message: 'ok',
  }
}

describe('wizard route governance bundles', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    const protectionByRoute = new Map<number, unknown[]>()
    const classificationByRoute = new Map<number, unknown[]>()
    replaceRouteProtectionRules.mockImplementation(async (routeId: number, rules: unknown[]) => {
      protectionByRoute.set(routeId, rules)
      return { ...emptyRules(routeId), rules, rule_count: rules.length }
    })
    replaceRouteClassificationRules.mockImplementation(async (routeId: number, rules: unknown[]) => {
      classificationByRoute.set(routeId, rules)
      return { ...emptyRules(routeId), rules, rule_count: rules.length }
    })
    fetchRouteProtectionRules.mockImplementation(async (routeId: number) => ({
      ...emptyRules(routeId),
      rules: protectionByRoute.get(routeId) ?? [],
      rule_count: (protectionByRoute.get(routeId) ?? []).length,
    }))
    fetchRouteClassificationRules.mockImplementation(async (routeId: number) => ({
      ...emptyRules(routeId),
      rules: classificationByRoute.get(routeId) ?? [],
      rule_count: (classificationByRoute.get(routeId) ?? []).length,
    }))
    fetchRoutePolicyRules.mockImplementation(async (routeId: number) => emptyRules(routeId))
    fetchRouteProtectionEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Inherited'))
    fetchRouteClassificationEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Inherited'))
    fetchRoutePolicyEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Inherited'))
    fetchStreamGovernance.mockResolvedValue({ stream_id: 100, enabled: false, rules: [], route_overrides: [] })
  })

  it('persists protection, reads rules back, and matches Effective Overridden', async () => {
    const errors = await persistWizardRouteGovernanceBundles([protectionBundleDraft('wr-b')], { 'wr-b': 22 })
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).toHaveBeenCalledWith(22, [
      {
        field_path: '$.email',
        sensitivity_class: 'pii',
        protection_mode: 'partial_mask',
        enabled: true,
      },
    ])
    expect(fetchRouteProtectionRules).toHaveBeenCalledWith(22)

    fetchRouteProtectionEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Overridden'))
    fetchRoutePolicyEffective.mockResolvedValue(effective(22, 'Mixed'))
    const verifyErrors = await verifyWizardRouteGovernanceEffective(
      [protectionBundleDraft('wr-b')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(verifyErrors).toEqual([])
    expect(fetchRouteProtectionEffective).toHaveBeenCalledWith(22)
  })

  it('persists classification from route protection intents and matches Effective', async () => {
    fetchRouteProtectionEffective.mockResolvedValue(effective(22, 'Overridden'))
    const errors = await persistWizardRouteGovernanceBundles([classificationBundleDraft('wr-b')], { 'wr-b': 22 })
    expect(errors).toEqual([])
    expect(replaceRouteClassificationRules).toHaveBeenCalledWith(
      22,
      expect.arrayContaining([
        expect.objectContaining({
          condition_json: { sensitivity_class: 'pii' },
          classification_level: 'CONFIDENTIAL',
        }),
      ]),
    )
    fetchRouteClassificationEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Overridden'))
    const verifyErrors = await verifyWizardRouteGovernanceEffective(
      [classificationBundleDraft('wr-b')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(verifyErrors).toEqual([])
  })

  it('does not translate policy block into a route policy rule', async () => {
    const errors = await persistWizardRouteGovernanceBundles([policyBundleDraft('wr-b', 'block')], { 'wr-b': 22 })
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).toHaveBeenCalledWith(22, [])
    expect(replaceRouteClassificationRules).toHaveBeenCalledWith(22, [])
    fetchRoutePolicyEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Overridden'))
    const verifyErrors = await verifyWizardRouteGovernanceEffective(
      [policyBundleDraft('wr-b', 'block')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(verifyErrors).toEqual([])
  })

  it('accepts Mixed when a saved policy delivery override coexists with inherited stream policy rules', async () => {
    fetchRoutePolicyRules.mockImplementation(async (routeId: number) => emptyRules(routeId))
    fetchRoutePolicyEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Mixed'))

    const errors = await verifyWizardRouteGovernanceEffective(
      [policyBundleDraft('wr-b', 'block')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )

    expect(errors).toEqual([])
  })

  it('expects Mixed when governance policy override coexists with route policy rules', async () => {
    fetchRoutePolicyRules.mockImplementation(async (routeId: number) => ({
      ...emptyRules(routeId),
      rules: [{ id: 5, enabled: true, action_type: 'quarantine' }],
      rule_count: 1,
    }))
    fetchRoutePolicyEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Mixed'))
    const matched = await verifyWizardRouteGovernanceEffective(
      [policyBundleDraft('wr-b', 'block')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(matched).toEqual([])

    fetchRoutePolicyEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Overridden'))
    const mismatch = await verifyWizardRouteGovernanceEffective(
      [policyBundleDraft('wr-b', 'block')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(mismatch).toEqual(['route 22 policy: expected Mixed after save, Effective API returned Overridden'])
  })

  it('reports protection replace failure without a follow-up clear', async () => {
    replaceRouteProtectionRules.mockRejectedValue(new Error('conflict'))
    const errors = await persistWizardRouteGovernanceBundles([protectionBundleDraft('wr-b')], { 'wr-b': 22 })
    expect(errors).toEqual(['route 22 protection: conflict'])
    expect(fetchRouteProtectionRules).not.toHaveBeenCalled()
  })

  it('reports classification replace failure', async () => {
    replaceRouteClassificationRules.mockRejectedValue(new Error('invalid level'))
    const errors = await persistWizardRouteGovernanceBundles([classificationBundleDraft('wr-b')], { 'wr-b': 22 })
    expect(errors).toEqual(['route 22 classification: invalid level'])
  })

  it('fails closed when protection Effective mismatches or is missing', async () => {
    fetchRouteProtectionEffective.mockResolvedValue(effective(22, 'Inherited'))
    fetchRoutePolicyEffective.mockResolvedValue(effective(22, 'Mixed'))
    const mismatch = await verifyWizardRouteGovernanceEffective(
      [protectionBundleDraft('wr-b')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(mismatch).toEqual([
      'route 22 protection: expected Overridden after save, Effective API returned Inherited',
    ])

    fetchRouteProtectionEffective.mockResolvedValue(null)
    const missing = await verifyWizardRouteGovernanceEffective(
      [protectionBundleDraft('wr-b')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(missing).toEqual(['route 22 protection: Effective API returned no result (expected Overridden)'])
  })

  it('fails closed when classification Effective mismatches or is missing', async () => {
    fetchRouteProtectionEffective.mockResolvedValue(effective(22, 'Overridden'))
    fetchRouteClassificationEffective.mockRejectedValue(new Error('network down'))
    const failed = await verifyWizardRouteGovernanceEffective(
      [classificationBundleDraft('wr-b')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(failed).toEqual(['route 22 classification effective: network down'])

    fetchRouteClassificationEffective.mockResolvedValue(null)
    const missing = await verifyWizardRouteGovernanceEffective(
      [classificationBundleDraft('wr-b')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(missing).toEqual([
      'route 22 classification: Effective API returned no result (expected Overridden)',
    ])
  })

  it('fails closed when policy Effective mismatches or is missing', async () => {
    fetchRoutePolicyEffective.mockResolvedValue(effective(22, 'Inherited'))
    const mismatch = await verifyWizardRouteGovernanceEffective(
      [policyBundleDraft('wr-b', 'quarantine')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(mismatch).toEqual([
      'route 22 policy: expected Mixed or Overridden after save, Effective API returned Inherited',
    ])

    fetchRoutePolicyEffective.mockResolvedValue(null)
    const missing = await verifyWizardRouteGovernanceEffective(
      [policyBundleDraft('wr-b', 'quarantine')],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(missing).toEqual([
      'route 22 policy: Effective API returned no result (expected Mixed or Overridden)',
    ])
  })

  it('binds bundles to draft keys when an earlier route create failed', async () => {
    const errors = await persistWizardRouteGovernanceBundles(
      [protectionBundleDraft('wr-a'), protectionBundleDraft('wr-b')],
      { 'wr-b': 22 },
    )
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).toHaveBeenCalledTimes(1)
    expect(replaceRouteProtectionRules).toHaveBeenCalledWith(
      22,
      expect.arrayContaining([expect.objectContaining({ field_path: '$.email' })]),
    )
  })

  it('clears loaded inherited protection and classification without deleting policy rules', async () => {
    const inherited = draft({
      key: 'route-22',
      governanceLoad: { protection: 'inherited', classification: 'inherited', policy: 'inherited' },
    })
    const errors = await persistWizardRouteGovernanceBundles([inherited], { 'route-22': 22 })
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).toHaveBeenCalledWith(22, [])
    expect(replaceRouteClassificationRules).toHaveBeenCalledWith(22, [])

    const verifyErrors = await verifyWizardRouteGovernanceEffective(
      [inherited],
      { 'route-22': 22 },
      buildInitialState().dataProtection,
    )
    expect(verifyErrors).toEqual([])
  })

  it('does not mutate a concern that failed to load', async () => {
    const unavailable = draft({
      key: 'route-22',
      governanceLoad: { protection: 'unavailable', classification: 'unavailable', policy: 'unavailable' },
    })
    const errors = await persistWizardRouteGovernanceBundles([unavailable], { 'route-22': 22 })
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).not.toHaveBeenCalled()
    expect(replaceRouteClassificationRules).not.toHaveBeenCalled()
    const verifyErrors = await verifyWizardRouteGovernanceEffective(
      [unavailable],
      { 'route-22': 22 },
      buildInitialState().dataProtection,
    )
    expect(verifyErrors).toEqual([])
    expect(fetchRouteProtectionEffective).not.toHaveBeenCalled()
  })

  it('distinguishes persisted inherited from unavailable', () => {
    const inherited = draft({
      key: 'route-22',
      governanceLoad: { protection: 'inherited', classification: 'inherited', policy: 'inherited' },
    })
    const unavailable = draft({
      key: 'route-22',
      governanceLoad: { protection: 'unavailable', classification: 'passthrough', policy: 'unloaded' },
    })
    expect(routeGovernanceConcernDisposition(inherited, 'protection')).toBe('clear')
    expect(routeGovernanceConcernDisposition(unavailable, 'protection')).toBe('skip')
    expect(routeGovernanceConcernDisposition(unavailable, 'classification')).toBe('skip')
    expect(routeGovernanceConcernDisposition(unavailable, 'policy')).toBe('skip')
  })

  it('does not persist an empty protection or policy override', async () => {
    const empty = draft({
      key: 'wr-b',
      inherit: { transform: true, protection: false, classification: false, policy: false },
    })
    const errors = await persistWizardRouteGovernanceBundles([empty], { 'wr-b': 22 })
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).not.toHaveBeenCalled()
    expect(replaceRouteClassificationRules).not.toHaveBeenCalled()

    const verifyErrors = await verifyWizardRouteGovernanceEffective(
      [empty],
      { 'wr-b': 22 },
      buildInitialState().dataProtection,
    )
    expect(verifyErrors).toEqual([])
    expect(fetchRouteProtectionEffective).not.toHaveBeenCalled()
    expect(fetchRouteClassificationEffective).not.toHaveBeenCalled()
    expect(fetchRoutePolicyEffective).not.toHaveBeenCalled()
  })

  it('expects Mixed when a persistable bundle also has a field-level governance override', async () => {
    const state = buildInitialState()
    state.dataProtection.routeOverrides = [
      {
        key: 'o1',
        routeDraftKey: 'wr-b',
        fieldPath: '$.email',
        protectionAction: 'mask_full',
        deliveryBehavior: 'continue',
        enabled: true,
      },
    ]
    fetchRouteProtectionEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Mixed'))
    fetchRoutePolicyEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Mixed'))
    const matched = await verifyWizardRouteGovernanceEffective(
      [protectionBundleDraft('wr-b')],
      { 'wr-b': 22 },
      state.dataProtection,
    )
    expect(matched).toEqual([])

    fetchRouteProtectionEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Overridden'))
    const mismatch = await verifyWizardRouteGovernanceEffective(
      [protectionBundleDraft('wr-b')],
      { 'wr-b': 22 },
      state.dataProtection,
    )
    expect(mismatch).toEqual(['route 22 protection: expected Mixed after save, Effective API returned Overridden'])
  })

  it('accepts Mixed or Overridden after clearing route rules when governance overrides remain', async () => {
    const state = buildInitialState()
    state.dataProtection.routeClassificationOverrides = [
      {
        key: 'c1',
        routeDraftKey: 'route-22',
        classificationLevel: 'RESTRICTED',
        enabled: true,
      },
    ]
    const inherited = draft({
      key: 'route-22',
      governanceLoad: { protection: 'inherited', classification: 'inherited', policy: 'inherited' },
    })
    fetchRouteClassificationEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Overridden'))
    const kept = await verifyWizardRouteGovernanceEffective([inherited], { 'route-22': 22 }, state.dataProtection)
    expect(kept.filter((error) => error.includes('classification'))).toEqual([])

    fetchRouteClassificationEffective.mockImplementation(async (routeId: number) => effective(routeId, 'Inherited'))
    const lost = await verifyWizardRouteGovernanceEffective([inherited], { 'route-22': 22 }, state.dataProtection)
    expect(lost).toContain(
      'route 22 classification: expected Mixed or Overridden after save, Effective API returned Inherited',
    )
  })

  it('hydrates existing protection, classification, and policy block for an unrelated edit', async () => {
    fetchRouteProtectionRules.mockResolvedValue({
      ...emptyRules(22),
      rules: [
        {
          id: 8,
          route_id: 22,
          stream_id: 100,
          field_path: '$.email',
          sensitivity_class: 'pii',
          protection_mode: 'partial_mask',
          enabled: true,
          source_finding_id: null,
          created_by: 'operator',
          created_at: '',
          updated_at: '',
        },
      ],
      rule_count: 1,
    })
    fetchRouteClassificationRules.mockResolvedValue({
      ...emptyRules(22),
      rules: [
        {
          id: 4,
          route_id: 22,
          stream_id: 100,
          name: 'Wizard route: personal data classification',
          enabled: true,
          condition_json: { sensitivity_class: 'pii' },
          classification_level: 'CONFIDENTIAL',
          created_at: '',
          updated_at: '',
        },
      ],
      rule_count: 1,
    })
    fetchStreamGovernance.mockResolvedValue({
      stream_id: 100,
      enabled: true,
      rules: [],
      route_overrides: [
        {
          field_path: '$.ssn',
          route_id: 22,
          protection_action: 'hash',
          delivery_behavior: 'continue',
          enabled: true,
        },
        { field_path: null, route_id: 22, delivery_behavior: 'block', enabled: true },
      ],
    })

    const [hydrated] = await hydrateRouteGovernanceDrafts(100, [draft({ key: 'route-22' })])
    expect(hydrated.governanceLoad).toEqual({
      protection: 'hydrated',
      classification: 'hydrated',
      policy: 'hydrated',
    })
    expect(hydrated.inherit.protection).toBe(false)
    expect(hydrated.inherit.classification).toBe(false)
    expect(hydrated.overrides?.policy?.deliveryBehavior).toBe('block')

    const errors = await persistWizardRouteGovernanceBundles([hydrated], { 'route-22': 22 })
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).toHaveBeenCalledWith(
      22,
      expect.arrayContaining([expect.objectContaining({ field_path: '$.email', protection_mode: 'partial_mask' })]),
    )
    expect(replaceRouteClassificationRules).toHaveBeenCalledWith(
      22,
      expect.arrayContaining([
        expect.objectContaining({
          name: 'Wizard route: personal data classification',
          classification_level: 'CONFIDENTIAL',
        }),
      ]),
    )
  })

  it('restores the delivery behavior of each Route rule from Governance (BFS F-1904)', () => {
    const rule = (id: number, field_path: string) => ({
      id, route_id: 22, stream_id: 100, field_path, sensitivity_class: inferWizardSensitivityClass(field_path),
      protection_mode: 'hash' as const, enabled: true, source_finding_id: null,
    })
    const input = {
      routeId: 22,
      protectionReadOk: true,
      protectionRules: [rule(1, '$.dob'), rule(2, '$.email'), rule(3, '$.phone')] as never,
      classificationReadOk: true,
      classificationRules: [],
      policyReadOk: true,
      policyOverrides: [
        { field_path: '$.dob', route_id: 22, delivery_behavior: 'block', enabled: true },
        { field_path: '$.dob', route_id: 23, delivery_behavior: 'continue', enabled: true },
        { field_path: '$.note', route_id: 22, protection_action: 'audit', delivery_behavior: 'quarantine', enabled: true },
      ],
      sharedDelivery: sharedDeliveryByField([{ fieldPath: '$.email', behavior: 'quarantine' }]),
    }
    const hydrated = applyRouteGovernanceHydration(draft({ key: 'route-22' }), input)
    expect(
      hydrated.overrides?.protection?.intents.map((i) => [i.detectedField, i.protectionAction, i.deliveryBehavior]),
    ).toEqual([
      ['$.dob', 'hash', 'block'],
      ['$.email', 'hash', 'quarantine'],
      ['$.phone', 'hash', 'continue'],
      ['$.note', 'audit', 'quarantine'],
    ])
    // A row for a field without a Route rule was not written by this card: keep it untouched.
    const foreign = applyRouteGovernanceHydration(draft({ key: 'route-22' }), { ...input, protectionRules: [] })
    expect(foreign.governanceLoad?.protection).toBe('passthrough')
    expect(routeGovernanceConcernDisposition(foreign, 'protection')).toBe('skip')
  })

  it('restores the delivery behavior from a shared-step row of the same Route (BFS F-2301)', () => {
    const hydrated = applyRouteGovernanceHydration(draft({ key: 'route-22' }), {
      routeId: 22,
      protectionReadOk: true,
      protectionRules: [
        {
          id: 1, route_id: 22, stream_id: 100, field_path: '$.email', sensitivity_class: inferWizardSensitivityClass('$.email'),
          protection_mode: 'full_mask', enabled: true, source_finding_id: null,
        },
      ] as never,
      classificationReadOk: true,
      classificationRules: [],
      policyReadOk: true,
      policyOverrides: [
        { field_path: '$.email', route_id: 22, protection_action: 'mask_full', delivery_behavior: 'block', enabled: true },
        // The shared step may have rows for fields that this card does not override.
        { field_path: '$.dob', route_id: 22, protection_action: 'hash', delivery_behavior: 'quarantine', enabled: true },
      ],
      sharedDelivery: new Map(),
    })
    expect(hydrated.governanceLoad?.protection).toBe('hydrated')
    expect(
      hydrated.overrides?.protection?.intents.map((i) => [i.detectedField, i.protectionAction, i.deliveryBehavior]),
    ).toEqual([['$.email', 'mask_full', 'block']])
  })

  it('expects a policy override after a Route rule with its own delivery behavior', () => {
    const state = buildInitialState()
    const card = protectionBundleDraft('r1') // Quarantine on $.email
    expect(expectedRouteGovernanceProcessingStatus('policy', card, state.dataProtection)).toBe('governance_retained')
    expect(expectedRouteGovernanceProcessingStatus('protection', card, state.dataProtection)).toBe('Overridden')
    card.overrides!.protection!.intents = [{ ...emailIntent, deliveryBehavior: 'continue' }]
    expect(expectedRouteGovernanceProcessingStatus('policy', card, state.dataProtection)).toBe('Inherited')
    state.dataProtection.intents = [emailIntent]
    expect(expectedRouteGovernanceProcessingStatus('policy', card, state.dataProtection)).toBe('governance_retained')
  })

  it('stores no classification rules when only the Classification floor is overridden (BFS F-2001)', () => {
    const floorOnly = {
      ...classificationBundleDraft('r1'),
      inherit: { transform: true, protection: true, classification: false, policy: true },
    }
    expect(routeClassificationOverridePersistPayload(floorOnly)).toBeNull()
    expect(routeGovernanceConcernDisposition(floorOnly, 'classification')).toBe('skip')
    // The rules of a Protection override that this edit dropped go with it.
    const dropped = {
      ...floorOnly,
      governanceLoad: { protection: 'hydrated' as const, classification: 'hydrated' as const, policy: 'inherited' as const },
    }
    expect(routeGovernanceConcernDisposition(dropped, 'classification')).toBe('clear')
  })

  it('lets the operator turn off classification rules that were stored without a Protection override', () => {
    const input = {
      routeId: 22,
      protectionReadOk: true,
      protectionRules: [],
      classificationReadOk: true,
      classificationRules: [
        {
          id: 1, route_id: 22, stream_id: 100, enabled: true, name: 'Wizard route: personal data classification',
          condition_json: { sensitivity_class: 'pii' }, classification_level: 'CONFIDENTIAL',
        },
      ] as never,
      policyReadOk: true,
      policyOverrides: [],
    }
    const hydrated = applyRouteGovernanceHydration(draft({ key: 'route-22' }), input)
    expect(hydrated.inherit.classification).toBe(false)
    expect(routeGovernanceConcernDisposition(hydrated, 'classification')).toBe('skip')
    const off = { ...hydrated, inherit: { ...hydrated.inherit, classification: true } }
    expect(routeGovernanceConcernDisposition(off, 'classification')).toBe('clear')
    const foreign = { ...input, classificationRules: [{ ...(input.classificationRules as never[])[0], name: 'by api' }] as never }
    expect(applyRouteGovernanceHydration(draft({ key: 'route-22' }), foreign).governanceLoad?.classification).toBe('passthrough')
  })

  it('keeps an unreadable concern unchanged and does not treat a read failure as inherited', async () => {
    fetchRouteProtectionRules.mockResolvedValue(null)
    fetchRouteClassificationRules.mockResolvedValue({ ...emptyRules(22), rules: [], rule_count: 0 })
    fetchStreamGovernance.mockResolvedValue(null)

    const [hydrated] = await hydrateRouteGovernanceDrafts(100, [draft({ key: 'route-22' })])
    expect(hydrated.governanceLoad?.protection).toBe('unavailable')
    expect(hydrated.governanceLoad?.classification).toBe('inherited')
    expect(hydrated.governanceLoad?.policy).toBe('unavailable')
    expect(routeGovernanceConcernDisposition(hydrated, 'protection')).toBe('skip')
    expect(routeGovernanceConcernDisposition(hydrated, 'classification')).toBe('clear')
    expect(routeGovernanceConcernDisposition(hydrated, 'policy')).toBe('skip')

    const errors = await persistWizardRouteGovernanceBundles([hydrated], { 'route-22': 22 })
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).not.toHaveBeenCalled()
    expect(replaceRouteClassificationRules).toHaveBeenCalledWith(22, [])
  })

  it('passes through a protection bundle that cannot be reconstructed', () => {
    const hydrated = applyRouteGovernanceHydration(draft({ key: 'route-22' }), {
      routeId: 22,
      protectionReadOk: true,
      protectionRules: [
        {
          id: 1,
          route_id: 22,
          stream_id: 100,
          field_path: '$.email',
          sensitivity_class: 'pii',
          protection_mode: 'partial_mask',
          enabled: false,
          source_finding_id: null,
          created_by: 'operator',
          created_at: '',
          updated_at: '',
        },
      ],
      classificationReadOk: true,
      classificationRules: [],
      policyReadOk: true,
      policyOverrides: [],
    })
    expect(hydrated.governanceLoad?.protection).toBe('passthrough')
    expect(routeGovernanceConcernDisposition(hydrated, 'protection')).toBe('skip')
  })

  it('saves an explicitly authored Webhook Route #2 full email mask after an initially unavailable governance read', async () => {
    const webhook = protectionBundleDraft('route-2')
    webhook.overrides!.protection!.intents = [{
      ...emailIntent, protectionAction: 'mask_full', deliveryBehavior: 'continue',
    }]
    webhook.governanceLoad = { protection: 'unavailable', classification: 'inherited', policy: 'inherited' }
    const other = draft({
      key: 'route-1',
      governanceLoad: { protection: 'inherited', classification: 'inherited', policy: 'inherited' },
    })
    expect(routeGovernanceConcernDisposition(webhook, 'protection')).toBe('replace')
    const errors = await persistWizardRouteGovernanceBundles(
      [other, webhook],
      { 'route-1': 1, 'route-2': 2 },
    )
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).toHaveBeenCalledWith(2, [{
      field_path: '$.email',
      sensitivity_class: 'pii',
      protection_mode: 'full_mask',
      enabled: true,
    }])
    expect(replaceRouteProtectionRules).not.toHaveBeenCalledWith(
      1, expect.arrayContaining([expect.objectContaining({ field_path: '$.email' })]),
    )
    fetchRouteProtectionEffective.mockImplementation(async (routeId: number) =>
      effective(routeId, routeId === 2 ? 'Overridden' : 'Inherited'),
    )
    expect(await verifyWizardRouteGovernanceEffective(
      [other, webhook],
      { 'route-1': 1, 'route-2': 2 },
      buildInitialState().dataProtection,
    )).toEqual([])
  })

  it('rejects a route protection save when existing rules still cannot be read', async () => {
    const webhook = protectionBundleDraft('route-2')
    webhook.governanceLoad = { protection: 'unavailable', classification: 'inherited', policy: 'inherited' }
    fetchRouteProtectionRules.mockResolvedValue(null)
    const errors = await persistWizardRouteGovernanceBundles([webhook], { 'route-2': 2 })
    expect(errors.some((error) => error.includes('route 2 protection') && error.includes('read'))).toBe(true)
    expect(replaceRouteProtectionRules).not.toHaveBeenCalled()
  })

  it('rejects overwriting route protection rules that cannot be reconstructed', async () => {
    const webhook = protectionBundleDraft('route-2')
    webhook.governanceLoad = { protection: 'passthrough', classification: 'inherited', policy: 'inherited' }
    const errors = await persistWizardRouteGovernanceBundles([webhook], { 'route-2': 2 })
    expect(errors.some((error) => error.includes('route 2 protection') && error.includes('unmanaged'))).toBe(true)
    expect(replaceRouteProtectionRules).not.toHaveBeenCalled()
  })


  it('does not overwrite previously unseen route rules after a failed initial read', async () => {
    const webhook = protectionBundleDraft('route-2')
    webhook.overrides!.protection!.intents = [{
      ...emailIntent, protectionAction: 'mask_full',
    }]
    webhook.governanceLoad = { protection: 'unavailable', classification: 'inherited', policy: 'inherited' }
    fetchRouteProtectionRules.mockResolvedValue({
      ...emptyRules(2),
      rules: [{
        id: 17, field_path: '$.email', sensitivity_class: 'pii',
        protection_mode: 'partial_mask', enabled: true, source_finding_id: null,
      }],
      rule_count: 1,
    })
    const errors = await persistWizardRouteGovernanceBundles([webhook], { 'route-2': 2 })
    expect(errors.some((error) => error.includes('existing rules differ'))).toBe(true)
    expect(replaceRouteProtectionRules).not.toHaveBeenCalled()
  })

  it('persists removing the last rule of a loaded route protection override (BFS F-304)', async () => {
    const emptied = protectionBundleDraft('route-1')
    emptied.overrides!.protection!.intents = []
    emptied.governanceLoad = { protection: 'hydrated', classification: 'inherited', policy: 'inherited' }
    expect(routeGovernanceConcernDisposition(emptied, 'protection')).toBe('replace')

    const errors = await persistWizardRouteGovernanceBundles([emptied], { 'route-1': 1 })
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).toHaveBeenCalledWith(1, [])
  })

  it('clears stored route field rules when the override changes to Audit only', async () => {
    const audit = protectionBundleDraft('route-1')
    audit.overrides!.protection!.intents = [{ ...emailIntent, protectionAction: 'audit' }]
    audit.governanceLoad = { protection: 'hydrated', classification: 'inherited', policy: 'inherited' }
    expect(routeGovernanceConcernDisposition(audit, 'protection')).toBe('replace')
    const errors = await persistWizardRouteGovernanceBundles([audit], { 'route-1': 1 })
    expect(errors).toEqual([])
    expect(replaceRouteProtectionRules).toHaveBeenCalledWith(1, [])
  })

  it('hydrates a route Audit only override from Governance route overrides (BFS F-402)', () => {
    const hydrated = applyRouteGovernanceHydration(draft({ key: 'route-22' }), {
      routeId: 22,
      protectionReadOk: true,
      protectionRules: [],
      classificationReadOk: true,
      classificationRules: [],
      policyReadOk: true,
      policyOverrides: [
        { field_path: '$.email_like', route_id: 22, protection_action: 'audit', enabled: true },
        { field_path: '$.email_like', route_id: 23, protection_action: 'audit', enabled: true },
      ],
    })
    expect(hydrated.inherit.protection).toBe(false)
    expect(hydrated.governanceLoad?.protection).toBe('hydrated')
    expect(hydrated.overrides?.protection?.intents).toEqual([
      expect.objectContaining({ detectedField: '$.email_like', protectionAction: 'audit' }),
    ])
    expect(routeGovernanceConcernDisposition(hydrated, 'protection')).toBe('replace')
  })

  it('treats a new Audit only route override as something to save', () => {
    const audit = protectionBundleDraft('route-1')
    audit.overrides!.protection!.intents = [{ ...emailIntent, protectionAction: 'audit' }]
    expect(routeGovernanceConcernDisposition(audit, 'protection')).toBe('replace')
  })

  it('keeps saved route protection rules while an override row is still incomplete', () => {
    const halfEdited = protectionBundleDraft('route-1')
    halfEdited.overrides!.protection!.intents = [{ ...emailIntent, detectedField: '' }]
    halfEdited.governanceLoad = { protection: 'hydrated', classification: 'inherited', policy: 'inherited' }
    expect(routeGovernanceConcernDisposition(halfEdited, 'protection')).toBe('skip')
  })

})
