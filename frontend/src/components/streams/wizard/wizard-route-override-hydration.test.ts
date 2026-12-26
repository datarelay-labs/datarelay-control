import { describe, expect, it } from 'vitest'
import type { StreamGovernanceResponse } from '../../../api/gdcStreamGovernance'
import { expectedRouteGovernanceProcessingStatus } from './wizard-route-governance-bundle'
import { hydrateStreamRouteProtectionOverrides } from './wizard-stream-hydrate'
import { removedDataProtectionRouteOverrides } from './wizard-stream-persist'
import { buildInitialState, type WizardRouteDraft } from './wizard-state'

const draft = (id: number): WizardRouteDraft => ({
  key: `route-${id}`,
  destinationId: id,
  enabled: true,
  failurePolicy: 'LOG_AND_CONTINUE',
  rateLimitJson: {},
  inherit: { transform: true, protection: true, classification: true, policy: true },
  governanceLoad: { protection: 'inherited', classification: 'inherited', policy: 'inherited' },
})

const governance = (route_overrides: StreamGovernanceResponse['route_overrides']): StreamGovernanceResponse => ({
  stream_id: 2,
  enabled: true,
  rules: [],
  route_overrides,
  updated_at: 'g1',
})

describe('BFS F-1302 Route overrides in Edit Stream', () => {
  it('restores every field action that the Data Protection editor can store', () => {
    const restored = hydrateStreamRouteProtectionOverrides(
      governance([
        { field_path: '$.email', route_id: 1, protection_action: 'tokenize', delivery_behavior: 'continue', enabled: true },
        { field_path: '$.email', route_id: 2, protection_action: 'drop_field', delivery_behavior: 'quarantine', enabled: true },
        // Audit only belongs to the Route card; these rows are not editable here and stay on the server.
        { field_path: '$.email', route_id: 3, protection_action: 'audit', enabled: true },
        { field_path: '$.email', route_id: 1, protection_action: 'hash', enabled: false },
        { field_path: '$.email', route_id: 99, protection_action: 'hash', enabled: true },
        { field_path: null, route_id: 1, delivery_behavior: 'block', enabled: true },
      ]),
      [draft(1), draft(2), draft(3)],
    )
    expect(restored.map((o) => [o.routeDraftKey, o.fieldPath, o.protectionAction, o.deliveryBehavior])).toEqual([
      ['route-1', '$.email', 'tokenize', 'continue'],
      ['route-2', '$.email', 'drop_field', 'quarantine'],
    ])
  })

  it('no longer expects an overridden Route to read back as Inherited', () => {
    const state = buildInitialState()
    const route = draft(1)
    expect(expectedRouteGovernanceProcessingStatus('protection', route, state.dataProtection)).toBe('Inherited')
    state.dataProtection.routeOverrides = hydrateStreamRouteProtectionOverrides(
      governance([{ field_path: '$.email', route_id: 1, protection_action: 'hash', enabled: true }]),
      [route],
    )
    expect(expectedRouteGovernanceProcessingStatus('protection', route, state.dataProtection)).toBe('governance_retained')
  })

  it('reports removed and moved overrides', () => {
    const confirmed = buildInitialState()
    confirmed.dataProtection.routeOverrides = hydrateStreamRouteProtectionOverrides(
      governance([
        { field_path: '$.email', route_id: 1, protection_action: 'hash', enabled: true },
        { field_path: '$.phone', route_id: 1, protection_action: 'hash', enabled: true },
      ]),
      [draft(1), draft(2)],
    )
    const next = buildInitialState()
    next.dataProtection.routeOverrides = [{ ...confirmed.dataProtection.routeOverrides[1], routeDraftKey: 'route-2' }]
    expect(removedDataProtectionRouteOverrides(confirmed, next)).toEqual([
      { routeDraftKey: 'route-1', fieldPath: '$.email' },
      { routeDraftKey: 'route-1', fieldPath: '$.phone' },
    ])
    expect(removedDataProtectionRouteOverrides(null, next)).toEqual([])
  })

  it('reports a removed Classification floor with an empty field path (BFS F-1907)', () => {
    const floor = { key: 'f', routeDraftKey: 'route-1', classificationLevel: 'RESTRICTED' as const, enabled: true }
    const confirmed = buildInitialState()
    confirmed.dataProtection.routeClassificationOverrides = [floor]
    const next = buildInitialState()
    expect(removedDataProtectionRouteOverrides(confirmed, next)).toEqual([{ routeDraftKey: 'route-1', fieldPath: '' }])
    next.dataProtection.routeClassificationOverrides = [{ ...floor, classificationLevel: 'CONFIDENTIAL' }]
    expect(removedDataProtectionRouteOverrides(confirmed, next)).toEqual([])
  })
})
