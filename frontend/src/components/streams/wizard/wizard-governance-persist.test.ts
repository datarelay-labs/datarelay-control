import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  buildRouteDraftKeyToIdMap,
  buildStreamGovernancePayload,
  isDuplicateRouteClassificationOverride,
  isDuplicateRouteOverride,
  mergeStreamGovernanceDocument,
  persistWizardStreamGovernance,
} from './wizard-governance-persist'
import { buildInitialState } from './wizard-state'

const fetchStreamGovernance = vi.fn()
const putStreamGovernance = vi.fn()

vi.mock('../../../api/gdcStreamGovernance', () => ({
  fetchStreamGovernance: (...args: unknown[]) => fetchStreamGovernance(...args),
  putStreamGovernance: (...args: unknown[]) => putStreamGovernance(...args),
}))

describe('wizard-governance-persist', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    let stored = {
      stream_id: 42,
      updated_at: 'gov-1',
      enabled: false,
      rules: [] as Array<Record<string, unknown>>,
      route_overrides: [] as Array<Record<string, unknown>>,
    }
    fetchStreamGovernance.mockImplementation(async () => stored)
    putStreamGovernance.mockImplementation(async (_streamId: number, body: typeof stored) => {
      stored = { stream_id: 42, ...body }
      return stored
    })
  })

  it('maps routeDraftKey to route_id without shifting when an earlier route is missing', () => {
    const drafts = [
      { key: 'r1', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE' as const, rateLimitJson: {} },
      { key: 'r2', destinationId: 20, enabled: true, failurePolicy: 'LOG_AND_CONTINUE' as const, rateLimitJson: {} },
    ]
    const map = buildRouteDraftKeyToIdMap(drafts, { r1: 101, r2: 102 })
    expect(map.get('r1')).toBe(101)
    expect(map.get('r2')).toBe(102)

    const partial = buildRouteDraftKeyToIdMap(drafts, { r2: 202 })
    expect(partial.has('r1')).toBe(false)
    expect(partial.get('r2')).toBe(202)
  })

  it('detects duplicate field + route override', () => {
    const overrides = [
      {
        key: 'o1',
        fieldPath: '$.email',
        routeDraftKey: 'r1',
        protectionAction: 'tokenize' as const,
        deliveryBehavior: 'continue' as const,
        enabled: true,
      },
    ]
    expect(isDuplicateRouteOverride(overrides, '$.email', 'r1')).toBe(true)
    expect(isDuplicateRouteOverride(overrides, '$.email', 'r2')).toBe(false)
    expect(isDuplicateRouteOverride(overrides, '$.email', 'r1', 'o1')).toBe(false)
  })

  it('builds PUT governance payload from intents and overrides', () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      {
        key: 'i1',
        detectedField: '$.email',
        protectionAction: 'mask_partial',
        deliveryBehavior: 'continue',
      },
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
      {
        key: 'o2',
        fieldPath: '$.email',
        routeDraftKey: 'r2',
        protectionAction: 'mask_full',
        deliveryBehavior: 'continue',
        enabled: true,
      },
    ]
    state.destinations.routeDrafts = [
      { key: 'r1', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
      { key: 'r2', destinationId: 20, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]

    const payload = buildStreamGovernancePayload(
      state.dataProtection,
      buildRouteDraftKeyToIdMap(state.destinations.routeDrafts, { r1: 501, r2: 502 }),
    )

    expect(payload.enabled).toBe(true)
    expect(payload.rules).toHaveLength(1)
    expect(payload.rules[0]).toMatchObject({
      field_path: '$.email',
      default_protection_action: 'mask_partial',
      default_delivery_behavior: 'continue',
    })
    expect(payload.route_overrides).toEqual([
      {
        field_path: '$.email',
        route_id: 501,
        protection_action: 'tokenize',
        delivery_behavior: 'continue',
        enabled: true,
      },
      {
        field_path: '$.email',
        route_id: 502,
        protection_action: 'mask_full',
        delivery_behavior: 'continue',
        enabled: true,
      },
    ])
  })

  it('keeps field-level overrides on the surviving draft key when an earlier route is missing', () => {
    const state = buildInitialState()
    state.dataProtection.routeOverrides = [
      {
        key: 'o1',
        fieldPath: '$.email',
        routeDraftKey: 'r1',
        protectionAction: 'tokenize',
        deliveryBehavior: 'continue',
        enabled: true,
      },
      {
        key: 'o2',
        fieldPath: '$.ssn',
        routeDraftKey: 'r2',
        protectionAction: 'mask_full',
        deliveryBehavior: 'quarantine',
        enabled: true,
      },
    ]
    state.dataProtection.routeClassificationOverrides = [
      {
        key: 'c2',
        routeDraftKey: 'r2',
        classificationLevel: 'RESTRICTED',
        enabled: true,
      },
    ]
    state.destinations.routeDrafts = [
      { key: 'r1', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
      { key: 'r2', destinationId: 20, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]

    const payload = buildStreamGovernancePayload(
      state.dataProtection,
      buildRouteDraftKeyToIdMap(state.destinations.routeDrafts, { r2: 202 }),
    )

    expect(payload.route_overrides).toEqual([
      {
        field_path: '$.ssn',
        route_id: 202,
        protection_action: 'mask_full',
        delivery_behavior: 'quarantine',
        enabled: true,
      },
      { route_id: 202, classification_level: 'RESTRICTED', enabled: true },
    ])
  })

  it('builds classification-only route overrides in governance payload', () => {
    const state = buildInitialState()
    state.dataProtection.routeClassificationOverrides = [
      {
        key: 'c1',
        routeDraftKey: 'r1',
        classificationLevel: 'INTERNAL',
        enabled: true,
      },
      {
        key: 'c2',
        routeDraftKey: 'r2',
        classificationLevel: 'RESTRICTED',
        enabled: true,
      },
    ]
    state.destinations.routeDrafts = [
      { key: 'r1', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
      { key: 'r2', destinationId: 20, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]

    const payload = buildStreamGovernancePayload(
      state.dataProtection,
      buildRouteDraftKeyToIdMap(state.destinations.routeDrafts, { r1: 701, r2: 702 }),
    )

    expect(payload.enabled).toBe(true)
    expect(payload.route_overrides).toEqual([
      { route_id: 701, classification_level: 'INTERNAL', enabled: true },
      { route_id: 702, classification_level: 'RESTRICTED', enabled: true },
    ])
  })

  it('detects duplicate route classification override', () => {
    const overrides = [
      {
        key: 'c1',
        routeDraftKey: 'r1',
        classificationLevel: 'INTERNAL' as const,
        enabled: true,
      },
    ]
    expect(isDuplicateRouteClassificationOverride(overrides, 'r1')).toBe(true)
    expect(isDuplicateRouteClassificationOverride(overrides, 'r2')).toBe(false)
    expect(isDuplicateRouteClassificationOverride(overrides, 'r1', 'c1')).toBe(false)
  })

  it('persists governance via PUT after route mapping', async () => {
    putStreamGovernance.mockResolvedValueOnce({ updated_at: 'gov-2' })
    const state = buildInitialState()
    state.dataProtection.intents = [
      {
        key: 'i1',
        detectedField: '$.email',
        protectionAction: 'mask_partial',
        deliveryBehavior: 'continue',
      },
    ]
    state.destinations.routeDrafts = [
      { key: 'r1', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]

    const result = await persistWizardStreamGovernance(42, state, { r1: 900 })

    expect(result.saved).toBe(true)
    expect(result.streamUpdatedAt).toBe('gov-2')
    expect(putStreamGovernance).toHaveBeenCalledWith(
      42,
      expect.objectContaining({
        expected_updated_at: 'gov-1',
        rules: expect.arrayContaining([
          expect.objectContaining({ field_path: '$.email', default_protection_action: 'mask_partial' }),
        ]),
      }),
    )
  })

  it('sends the merge-read governance token and does not replay after a stale write', async () => {
    fetchStreamGovernance.mockResolvedValue({
      stream_id: 42,
      updated_at: 'gov-baseline',
      enabled: true,
      rules: [],
      route_overrides: [],
    })
    putStreamGovernance.mockRejectedValue(new Error('GOVERNANCE_STALE_WRITE'))
    const state = buildInitialState()
    state.dataProtection.intents = [
      { key: 'i1', detectedField: '$.email', protectionAction: 'mask_partial', deliveryBehavior: 'continue' },
    ]
    state.destinations.routeDrafts = [
      { key: 'r1', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]
    const stale = await persistWizardStreamGovernance(42, state, { r1: 900 })
    expect(stale.saved).toBe(false)
    expect(stale.errors.join(' ')).toMatch(/GOVERNANCE_STALE_WRITE/)
    expect(fetchStreamGovernance).toHaveBeenCalledTimes(1)
    expect(putStreamGovernance).toHaveBeenCalledTimes(1)
    expect(putStreamGovernance).toHaveBeenCalledWith(
      42,
      expect.objectContaining({ expected_updated_at: 'gov-baseline' }),
    )
  })

  it('skips PUT when no governance content', async () => {
    const state = buildInitialState()
    const result = await persistWizardStreamGovernance(42, state, {})
    expect(result.saved).toBe(true)
    expect(putStreamGovernance).not.toHaveBeenCalled()
  })

  it('persists policy block exactly and keeps unrelated field overrides', async () => {
    fetchStreamGovernance.mockReset()
    putStreamGovernance.mockReset()
    let stored = {
      stream_id: 42,
      updated_at: 'gov-1',
      enabled: true,
      rules: [],
      route_overrides: [
        {
          field_path: '$.email',
          route_id: 900,
          protection_action: 'mask_full',
          delivery_behavior: 'continue',
          enabled: true,
        },
      ],
    }
    fetchStreamGovernance.mockImplementation(async () => stored)
    putStreamGovernance.mockImplementation(async (_streamId: number, body: typeof stored) => {
      stored = { stream_id: 42, enabled: body.enabled, rules: body.rules, route_overrides: body.route_overrides }
      return stored
    })

    const state = buildInitialState()
    state.destinations.routeDrafts = [
      {
        key: 'r1',
        destinationId: 10,
        enabled: true,
        failurePolicy: 'LOG_AND_CONTINUE',
        rateLimitJson: {},
        inherit: { transform: true, protection: true, classification: true, policy: false },
        overrides: { policy: { deliveryBehavior: 'block' } },
      },
    ]

    const result = await persistWizardStreamGovernance(42, state, { r1: 900 })
    expect(result.saved).toBe(true)
    expect(result.errors).toEqual([])
    expect(stored.route_overrides).toEqual([
      {
        field_path: '$.email',
        route_id: 900,
        protection_action: 'mask_full',
        delivery_behavior: 'continue',
        enabled: true,
      },
      {
        field_path: null,
        route_id: 900,
        delivery_behavior: 'block',
        enabled: true,
      },
    ])
  })

  it('leaves prior governance intact when PUT fails', async () => {
    fetchStreamGovernance.mockReset()
    putStreamGovernance.mockReset()
    const prior = {
      stream_id: 42,
      updated_at: 'gov-1',
      enabled: true,
      rules: [],
      route_overrides: [
        { field_path: null, route_id: 900, delivery_behavior: 'quarantine', enabled: true },
      ],
    }
    fetchStreamGovernance.mockResolvedValue(prior)
    putStreamGovernance.mockRejectedValue(new Error('governance unavailable'))

    const state = buildInitialState()
    state.destinations.routeDrafts = [
      {
        key: 'r1',
        destinationId: 10,
        enabled: true,
        failurePolicy: 'LOG_AND_CONTINUE',
        rateLimitJson: {},
        inherit: { transform: true, protection: true, classification: true, policy: false },
        overrides: { policy: { deliveryBehavior: 'block' } },
      },
    ]
    const result = await persistWizardStreamGovernance(42, state, { r1: 900 })
    expect(result.saved).toBe(false)
    expect(result.errors).toEqual(['governance: governance unavailable'])
    expect(fetchStreamGovernance).toHaveBeenCalledTimes(1)
  })

  it('removes a wizard policy override on inherit without dropping field overrides', () => {
    const state = buildInitialState()
    state.destinations.routeDrafts = [
      {
        key: 'r1',
        destinationId: 10,
        enabled: true,
        failurePolicy: 'LOG_AND_CONTINUE',
        rateLimitJson: {},
        inherit: { transform: true, protection: true, classification: true, policy: true },
        governanceLoad: { protection: 'inherited', classification: 'inherited', policy: 'inherited' },
      },
    ]
    const merged = mergeStreamGovernanceDocument(
      {
        enabled: true,
        rules: [{ field_path: '$.email', default_protection_action: 'mask_partial', default_delivery_behavior: 'continue', enabled: true }],
        route_overrides: [
          {
            field_path: '$.email',
            route_id: 900,
            protection_action: 'hash',
            delivery_behavior: 'continue',
            enabled: true,
          },
          { field_path: null, route_id: 900, delivery_behavior: 'block', enabled: true },
        ],
      },
      buildStreamGovernancePayload(state.dataProtection, buildRouteDraftKeyToIdMap(state.destinations.routeDrafts, { r1: 900 })),
      state.destinations.routeDrafts,
      { r1: 900 },
    )
    expect(merged.rules).toHaveLength(1)
    expect(merged.route_overrides).toEqual([
      {
        field_path: '$.email',
        route_id: 900,
        protection_action: 'hash',
        delivery_behavior: 'continue',
        enabled: true,
      },
    ])
  })

  it('stores Audit only rows of a Route Protection override as Governance route overrides (BFS F-402)', () => {
    const auditDraft = {
      key: 'r1',
      destinationId: 10,
      enabled: true,
      failurePolicy: 'LOG_AND_CONTINUE' as const,
      rateLimitJson: {},
      inherit: { transform: true, protection: false, classification: true, policy: true },
      overrides: {
        protection: {
          intents: [{ key: 'a', detectedField: '$.email_like', protectionAction: 'audit' as const, deliveryBehavior: 'continue' as const }],
          unknownNormalFieldPolicy: 'pass_through' as const,
          unknownSensitiveFieldPolicy: 'auto_protect' as const,
        },
      },
      governanceLoad: { protection: 'hydrated' as const, classification: 'inherited' as const, policy: 'inherited' as const },
    }
    const current = {
      enabled: true,
      rules: [],
      route_overrides: [
        { field_path: '$.stale_field', route_id: 900, protection_action: 'audit', enabled: true },
        { field_path: '$.other_route', route_id: 901, protection_action: 'audit', enabled: true },
      ],
    }
    const state = buildInitialState()
    const payload = buildStreamGovernancePayload(state.dataProtection, new Map())
    const merged = mergeStreamGovernanceDocument(current, payload, [auditDraft], { r1: 900 })
    expect(merged.route_overrides).toEqual([
      { field_path: '$.other_route', route_id: 901, protection_action: 'audit', enabled: true },
      { field_path: '$.email_like', route_id: 900, protection_action: 'audit', enabled: true },
    ])

    const shared = { ...auditDraft, inherit: { ...auditDraft.inherit, protection: true }, overrides: undefined }
    const cleared = mergeStreamGovernanceDocument(current, payload, [shared], { r1: 900 })
    expect(cleared.route_overrides).toEqual([
      { field_path: '$.other_route', route_id: 901, protection_action: 'audit', enabled: true },
    ])
  })

  it('accepts an Audit only Data Protection route override in the governance read-back (BFS F-903)', async () => {
    const state = buildInitialState()
    state.destinations.routeDrafts = [
      {
        key: 'r1',
        destinationId: 10,
        enabled: true,
        failurePolicy: 'LOG_AND_CONTINUE',
        rateLimitJson: {},
        inherit: { transform: true, protection: true, classification: true, policy: true },
        governanceLoad: { protection: 'hydrated', classification: 'inherited', policy: 'inherited' },
      },
    ]
    state.dataProtection.routeOverrides = [
      {
        key: 'o1',
        fieldPath: '$.email',
        routeDraftKey: 'r1',
        protectionAction: 'audit',
        deliveryBehavior: 'continue',
        enabled: true,
      },
    ] as typeof state.dataProtection.routeOverrides

    const result = await persistWizardStreamGovernance(42, state, { r1: 900 })
    expect(result.errors).toEqual([])
    expect(result.saved).toBe(true)
  })

  const cardDraft = (deliveryBehavior: 'continue' | 'quarantine' | 'block') => ({
    key: 'r1',
    destinationId: 10,
    enabled: true,
    failurePolicy: 'LOG_AND_CONTINUE' as const,
    rateLimitJson: {},
    inherit: { transform: true, protection: false, classification: true, policy: true },
    overrides: {
      protection: {
        intents: [{ key: 'a', detectedField: '$.dob', protectionAction: 'hash' as const, deliveryBehavior }],
        unknownNormalFieldPolicy: 'pass_through' as const,
        unknownSensitiveFieldPolicy: 'auto_protect' as const,
      },
    },
  })
  const memoryGovernance = (route_overrides: Array<Record<string, unknown>> = []) => {
    let stored = { stream_id: 42, updated_at: 'gov-1', enabled: true, rules: [] as unknown[], route_overrides }
    fetchStreamGovernance.mockImplementation(async () => stored)
    putStreamGovernance.mockImplementation(async (_id: number, body: typeof stored) => {
      stored = { ...stored, updated_at: 'gov-2', rules: body.rules, route_overrides: body.route_overrides }
      return stored
    })
    return () => stored.route_overrides
  }

  it('stores the delivery behavior of a Route Protection override (BFS F-1904)', async () => {
    const stored = memoryGovernance()
    const state = buildInitialState()
    state.destinations.routeDrafts = [cardDraft('block')]
    expect(await persistWizardStreamGovernance(42, state, { r1: 900 })).toMatchObject({ saved: true, errors: [] })
    expect(stored()).toEqual([{ field_path: '$.dob', route_id: 900, delivery_behavior: 'block', enabled: true }])

    // "Continue" is a choice of its own when the shared rule holds the event.
    state.dataProtection.intents = [
      { key: 's', detectedField: '$.dob', protectionAction: 'mask_full', deliveryBehavior: 'quarantine' },
    ]
    state.destinations.routeDrafts = [cardDraft('continue')]
    expect(await persistWizardStreamGovernance(42, state, { r1: 900 })).toMatchObject({ saved: true, errors: [] })
    expect(stored()).toEqual([{ field_path: '$.dob', route_id: 900, delivery_behavior: 'continue', enabled: true }])
  })

  it('lets the Protection override of a Route replace the shared-step row of that Route (BFS F-2301)', async () => {
    const stored = memoryGovernance()
    const state = buildInitialState()
    state.dataProtection.intents = [
      { key: 's', detectedField: '$.dob', protectionAction: 'drop_field', deliveryBehavior: 'continue' },
    ]
    state.dataProtection.routeOverrides = [
      { key: 'o1', fieldPath: '$.dob', routeDraftKey: 'r1', protectionAction: 'tokenize', deliveryBehavior: 'continue', enabled: true },
    ]
    const card = cardDraft('block')
    state.destinations.routeDrafts = [card]
    expect(await persistWizardStreamGovernance(42, state, { r1: 900 })).toMatchObject({ saved: true, errors: [] })
    const action = card.overrides!.protection!.intents[0].protectionAction
    expect(action).not.toBe('tokenize')
    expect(stored()).toEqual([
      { field_path: '$.dob', route_id: 900, protection_action: action, delivery_behavior: 'block', enabled: true },
    ])

    // Without the Route override the row of the shared step counts again.
    state.destinations.routeDrafts = [
      { ...card, inherit: { transform: true, protection: true, classification: true, policy: true }, overrides: undefined },
    ]
    expect(await persistWizardStreamGovernance(42, state, { r1: 900 })).toMatchObject({ saved: true, errors: [] })
    expect(stored()).toEqual([
      { field_path: '$.dob', route_id: 900, protection_action: 'tokenize', delivery_behavior: 'continue', enabled: true },
    ])
  })

  it('reports a delivery behavior that the server did not store', async () => {
    memoryGovernance()
    putStreamGovernance.mockImplementation(async () => ({ updated_at: 'gov-2' }))
    const state = buildInitialState()
    state.destinations.routeDrafts = [cardDraft('block')]
    const result = await persistWizardStreamGovernance(42, state, { r1: 900 })
    expect(result.saved).toBe(false)
    expect(result.errors.join(' ')).toContain('missing the Delivery Behavior override')
  })

  it('removes the Classification floor of a Route (BFS F-1907)', async () => {
    const stored = memoryGovernance([
      { field_path: null, route_id: 900, classification_level: 'RESTRICTED', enabled: true },
      { field_path: null, route_id: 900, delivery_behavior: 'block', enabled: true },
      { field_path: null, route_id: 901, classification_level: 'RESTRICTED', enabled: true },
    ])
    const state = buildInitialState()
    state.destinations.routeDrafts = [
      {
        ...cardDraft('continue'),
        inherit: { transform: true, protection: true, classification: true, policy: false },
        overrides: { policy: { deliveryBehavior: 'block' } },
      },
    ]
    const result = await persistWizardStreamGovernance(42, state, { r1: 900 }, {
      removedRouteOverrides: [{ routeDraftKey: 'r1', fieldPath: '' }],
    })
    expect(result).toMatchObject({ saved: true, errors: [] })
    expect(stored()).toEqual([
      { field_path: null, route_id: 901, classification_level: 'RESTRICTED', enabled: true },
      { field_path: null, route_id: 900, delivery_behavior: 'block', enabled: true },
    ])
  })

  it('returns the written Stream revision when the governance read-back check fails (BFS F-903)', async () => {
    let stored = {
      stream_id: 42,
      updated_at: 'gov-1',
      enabled: true,
      rules: [] as Array<Record<string, unknown>>,
      route_overrides: [] as Array<Record<string, unknown>>,
    }
    fetchStreamGovernance.mockImplementation(async () => stored)
    putStreamGovernance.mockImplementation(async (_streamId: number, body: typeof stored) => {
      // The server drops the Audit only row, so the read-back check fails after the write.
      stored = { stream_id: 42, updated_at: 'gov-2', enabled: body.enabled, rules: body.rules, route_overrides: [] }
      return stored
    })
    const state = buildInitialState()
    state.destinations.routeDrafts = [
      {
        key: 'r1',
        destinationId: 10,
        enabled: true,
        failurePolicy: 'LOG_AND_CONTINUE',
        rateLimitJson: {},
        inherit: { transform: true, protection: false, classification: true, policy: true },
        overrides: {
          protection: {
            intents: [{ key: 'a', detectedField: '$.email', protectionAction: 'audit', deliveryBehavior: 'continue' }],
            unknownNormalFieldPolicy: 'pass_through',
            unknownSensitiveFieldPolicy: 'auto_protect',
          },
        },
        governanceLoad: { protection: 'hydrated', classification: 'inherited', policy: 'inherited' },
      },
    ] as typeof state.destinations.routeDrafts

    const result = await persistWizardStreamGovernance(42, state, { r1: 900 })
    expect(result.saved).toBe(false)
    expect(result.errors.join(' ')).toContain('missing the Audit only override')
    expect(result.streamUpdatedAt).toBe('gov-2')
  })

  it('drops the governance rules of Data Protection intents removed in Edit Stream (BFS F-103)', () => {
    const state = buildInitialState()
    state.dataProtection.intents = []
    const current = {
      enabled: true,
      rules: [
        { field_path: '$.email_like', default_protection_action: 'mask_full', default_delivery_behavior: 'continue', enabled: true },
        { field_path: '$.other', default_protection_action: 'hash', default_delivery_behavior: 'continue', enabled: true },
      ],
      route_overrides: [],
    }
    const payload = buildStreamGovernancePayload(state.dataProtection, new Map())
    const kept = mergeStreamGovernanceDocument(current, payload, [], {})
    expect(kept.rules).toHaveLength(2)

    const cleared = mergeStreamGovernanceDocument(current, payload, [], {}, ['$.email_like'])
    expect(cleared.rules.map((rule) => rule.field_path)).toEqual(['$.other'])

    const all = mergeStreamGovernanceDocument(current, payload, [], {}, ['$.email_like', '$.other'])
    expect(all.rules).toEqual([])
    expect(all.enabled).toBe(false)
  })

  it('does not move a policy override onto a later route when an earlier route id is missing', () => {
    const state = buildInitialState()
    state.destinations.routeDrafts = [
      {
        key: 'r1',
        destinationId: 10,
        enabled: true,
        failurePolicy: 'LOG_AND_CONTINUE',
        rateLimitJson: {},
        inherit: { transform: true, protection: true, classification: true, policy: false },
        overrides: { policy: { deliveryBehavior: 'block' } },
      },
      {
        key: 'r2',
        destinationId: 20,
        enabled: true,
        failurePolicy: 'LOG_AND_CONTINUE',
        rateLimitJson: {},
        inherit: { transform: true, protection: true, classification: true, policy: false },
        overrides: { policy: { deliveryBehavior: 'quarantine' } },
      },
    ]
    const merged = mergeStreamGovernanceDocument(
      { enabled: false, rules: [], route_overrides: [] },
      buildStreamGovernancePayload(state.dataProtection, buildRouteDraftKeyToIdMap(state.destinations.routeDrafts, { r2: 202 })),
      state.destinations.routeDrafts,
      { r2: 202 },
    )
    expect(merged.route_overrides).toEqual([
      { field_path: null, route_id: 202, delivery_behavior: 'quarantine', enabled: true },
    ])
  })

  it('keeps an unrelated field override when one wizard field override is added', () => {
    const state = buildInitialState()
    state.dataProtection.routeOverrides = [
      {
        key: 'o-new',
        fieldPath: '$.email',
        routeDraftKey: 'r1',
        protectionAction: 'tokenize',
        deliveryBehavior: 'continue',
        enabled: true,
      },
    ]
    state.destinations.routeDrafts = [
      { key: 'r1', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]
    const merged = mergeStreamGovernanceDocument(
      {
        enabled: true,
        rules: [],
        route_overrides: [
          {
            field_path: '$.phone',
            route_id: 800,
            protection_action: 'hash',
            delivery_behavior: 'continue',
            enabled: true,
          },
        ],
      },
      buildStreamGovernancePayload(
        state.dataProtection,
        buildRouteDraftKeyToIdMap(state.destinations.routeDrafts, { r1: 900 }),
      ),
      state.destinations.routeDrafts,
      { r1: 900 },
    )
    expect(merged.route_overrides).toEqual([
      {
        field_path: '$.phone',
        route_id: 800,
        protection_action: 'hash',
        delivery_behavior: 'continue',
        enabled: true,
      },
      {
        field_path: '$.email',
        route_id: 900,
        protection_action: 'tokenize',
        delivery_behavior: 'continue',
        enabled: true,
      },
    ])
  })

  it('keeps an unrelated governance rule when one wizard rule is added', () => {
    const state = buildInitialState()
    state.dataProtection.intents = [
      {
        key: 'i-new',
        detectedField: '$.email',
        protectionAction: 'mask_partial',
        deliveryBehavior: 'continue',
      },
    ]
    const merged = mergeStreamGovernanceDocument(
      {
        enabled: true,
        rules: [
          {
            field_path: '$.phone',
            sensitivity_type: 'pii',
            default_protection_action: 'hash',
            default_delivery_behavior: 'continue',
            enabled: true,
          },
        ],
        route_overrides: [],
      },
      buildStreamGovernancePayload(state.dataProtection, new Map()),
      [],
      {},
    )
    expect(merged.rules).toEqual([
      {
        field_path: '$.phone',
        sensitivity_type: 'pii',
        default_protection_action: 'hash',
        default_delivery_behavior: 'continue',
        enabled: true,
      },
      expect.objectContaining({
        field_path: '$.email',
        default_protection_action: 'mask_partial',
        default_delivery_behavior: 'continue',
      }),
    ])
  })

  it('clears only a wizard-owned policy override and keeps unrelated rules and field overrides', () => {
    const state = buildInitialState()
    state.dataProtection.routeOverrides = [
      {
        key: 'o-new',
        fieldPath: '$.ssn',
        routeDraftKey: 'r1',
        protectionAction: 'mask_full',
        deliveryBehavior: 'quarantine',
        enabled: true,
      },
    ]
    state.destinations.routeDrafts = [
      {
        key: 'r1',
        destinationId: 10,
        enabled: true,
        failurePolicy: 'LOG_AND_CONTINUE',
        rateLimitJson: {},
        inherit: { transform: true, protection: true, classification: true, policy: true },
        governanceLoad: { protection: 'inherited', classification: 'inherited', policy: 'inherited' },
      },
    ]
    const merged = mergeStreamGovernanceDocument(
      {
        enabled: true,
        rules: [
          {
            field_path: '$.phone',
            sensitivity_type: 'pii',
            default_protection_action: 'hash',
            default_delivery_behavior: 'continue',
            enabled: true,
          },
        ],
        route_overrides: [
          {
            field_path: '$.phone',
            route_id: 800,
            protection_action: 'hash',
            delivery_behavior: 'continue',
            enabled: true,
          },
          { field_path: null, route_id: 900, delivery_behavior: 'block', enabled: true },
        ],
      },
      buildStreamGovernancePayload(
        state.dataProtection,
        buildRouteDraftKeyToIdMap(state.destinations.routeDrafts, { r1: 900 }),
      ),
      state.destinations.routeDrafts,
      { r1: 900 },
    )
    expect(merged.rules.map((rule) => rule.field_path)).toEqual(['$.phone'])
    expect(merged.route_overrides).toEqual([
      {
        field_path: '$.phone',
        route_id: 800,
        protection_action: 'hash',
        delivery_behavior: 'continue',
        enabled: true,
      },
      {
        field_path: '$.ssn',
        route_id: 900,
        protection_action: 'mask_full',
        delivery_behavior: 'quarantine',
        enabled: true,
      },
    ])
  })

  it('replaces one matching field override without dropping an unrelated classification override', () => {
    const state = buildInitialState()
    state.dataProtection.routeOverrides = [
      {
        key: 'o-edit',
        fieldPath: '$.email',
        routeDraftKey: 'r1',
        protectionAction: 'mask_full',
        deliveryBehavior: 'quarantine',
        enabled: true,
      },
    ]
    state.destinations.routeDrafts = [
      { key: 'r1', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]
    const merged = mergeStreamGovernanceDocument(
      {
        enabled: true,
        rules: [],
        route_overrides: [
          {
            field_path: '$.email',
            route_id: 900,
            protection_action: 'tokenize',
            delivery_behavior: 'continue',
            enabled: true,
          },
          { route_id: 800, classification_level: 'RESTRICTED', enabled: true },
        ],
      },
      buildStreamGovernancePayload(
        state.dataProtection,
        buildRouteDraftKeyToIdMap(state.destinations.routeDrafts, { r1: 900 }),
      ),
      state.destinations.routeDrafts,
      { r1: 900 },
    )
    expect(merged.route_overrides).toEqual([
      {
        field_path: '$.email',
        route_id: 900,
        protection_action: 'mask_full',
        delivery_behavior: 'quarantine',
        enabled: true,
      },
      { route_id: 800, classification_level: 'RESTRICTED', enabled: true },
    ])
  })

  it('preserves existing classification delivery semantics when the Wizard changes a Route floor', () => {
    const state = buildInitialState()
    state.dataProtection.routeClassificationOverrides = [
      { key: 'floor-3', routeDraftKey: 'r3', classificationLevel: 'RESTRICTED', enabled: true },
    ]
    state.destinations.routeDrafts = [
      { key: 'r3', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]
    const merged = mergeStreamGovernanceDocument(
      {
        enabled: true,
        rules: [],
        route_overrides: [{
          override_key: 'foreign-classification-3',
          field_path: null,
          route_id: 3,
          protection_action: null,
          classification_level: 'INTERNAL',
          delivery_behavior: 'continue',
          enabled: true,
        }],
      },
      buildStreamGovernancePayload(
        state.dataProtection,
        buildRouteDraftKeyToIdMap(state.destinations.routeDrafts, { r3: 3 }),
      ),
      state.destinations.routeDrafts,
      { r3: 3 },
    )
    expect(merged.route_overrides).toEqual([{
      override_key: 'foreign-classification-3',
      field_path: null,
      route_id: 3,
      protection_action: null,
      classification_level: 'RESTRICTED',
      delivery_behavior: 'continue',
      enabled: true,
    }])
  })

  it('preserves foreign field classification and override identity when a field protection action changes', () => {
    const state = buildInitialState()
    state.dataProtection.routeOverrides = [
      {
        key: 'email-protection',
        fieldPath: '$.email',
        routeDraftKey: 'r3',
        protectionAction: 'mask_full',
        deliveryBehavior: 'quarantine',
        enabled: true,
      },
    ]
    state.destinations.routeDrafts = [
      { key: 'r3', destinationId: 10, enabled: true, failurePolicy: 'LOG_AND_CONTINUE', rateLimitJson: {} },
    ]
    const merged = mergeStreamGovernanceDocument(
      {
        enabled: true,
        rules: [],
        route_overrides: [{
          override_key: 'foreign-field-3-email',
          field_path: '$.email',
          route_id: 3,
          classification_level: 'RESTRICTED',
          protection_action: 'mask_partial',
          delivery_behavior: 'continue',
          enabled: true,
        }],
      },
      buildStreamGovernancePayload(
        state.dataProtection,
        buildRouteDraftKeyToIdMap(state.destinations.routeDrafts, { r3: 3 }),
      ),
      state.destinations.routeDrafts,
      { r3: 3 },
    )
    expect(merged.route_overrides).toEqual([{
      override_key: 'foreign-field-3-email',
      field_path: '$.email',
      route_id: 3,
      classification_level: 'RESTRICTED',
      protection_action: 'mask_full',
      delivery_behavior: 'quarantine',
      enabled: true,
    }])
  })


  it('F-1302 removes a stored Route override only when the operator removed it', () => {
    const current = {
      enabled: true,
      rules: [],
      route_overrides: [
        { field_path: '$.email', route_id: 900, protection_action: 'hash', enabled: true },
        { field_path: '$.phone', route_id: 900, protection_action: 'tokenize', enabled: true },
      ],
    }
    const payload = buildStreamGovernancePayload(buildInitialState().dataProtection, new Map())
    expect(mergeStreamGovernanceDocument(current, payload, [], {}).route_overrides).toHaveLength(2)
    const merged = mergeStreamGovernanceDocument(current, payload, [], {}, [], new Set(['900:$.email']))
    expect(merged.route_overrides.map((o) => o.field_path)).toEqual(['$.phone'])
  })
})
