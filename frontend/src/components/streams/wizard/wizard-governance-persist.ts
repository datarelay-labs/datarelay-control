import {
  fetchStreamGovernance,
  putStreamGovernance,
  type GovernanceRouteOverride,
  type StreamGovernanceDocument,
} from '../../../api/gdcStreamGovernance'
import { inferWizardSensitivityClass } from './wizard-data-protection-fields'
import { normalizeWizardDetectedField } from './wizard-data-protection-fields'
import {
  isRouteCardOverride,
  isWizardOwnedPolicyRouteOverride,
  routeAuditOnlyFieldPaths,
  routeCardFieldChoices,
  routeCardGovernanceRows,
  routeGovernanceConcernDisposition,
  routePolicyDeliveryBehavior,
  sharedDeliveryByField,
  type SharedDeliveryByField,
} from './wizard-route-governance-bundle'
import {
  resolveWizardRouteDraftId,
  wizardDataProtectionIntentReady,
  type WizardDataProtectionState,
  type WizardRouteDraft,
  type WizardRouteClassificationOverride,
  type WizardRouteProtectionOverride,
  type WizardState,
} from './wizard-state'
import { formatApiErrorMessage } from '../../../lib/api-error-message'

export type RouteDraftKeyToIdMap = Map<string, number>

export type GovernancePersistResult = {
  saved: boolean
  errors: string[]
  warnings: string[]
  streamUpdatedAt?: string | null
}

/**
 * Bind draft keys to route ids from an explicit map.
 * Missing ids are omitted so a failed earlier create cannot shift later bindings.
 */
export function buildRouteDraftKeyToIdMap(
  routeDrafts: readonly WizardRouteDraft[],
  routeIdsByDraftKey: Record<string, number>,
): RouteDraftKeyToIdMap {
  const map = new Map<string, number>()
  for (const draft of routeDrafts) {
    const routeId = routeIdsByDraftKey[draft.key]
    if (typeof routeId === 'number' && Number.isFinite(routeId) && routeId > 0) {
      map.set(draft.key, routeId)
    }
  }
  return map
}

export function normalizeOverrideFieldPath(path: string): string {
  const normalized = normalizeWizardDetectedField(path)
  return normalized || path.trim()
}

export function isDuplicateRouteOverride(
  overrides: readonly WizardRouteProtectionOverride[],
  fieldPath: string,
  routeDraftKey: string,
  excludeKey?: string,
): boolean {
  const normalizedField = normalizeOverrideFieldPath(fieldPath)
  return overrides.some(
    (o) =>
      o.key !== excludeKey &&
      normalizeOverrideFieldPath(o.fieldPath) === normalizedField &&
      o.routeDraftKey === routeDraftKey,
  )
}

export function isDuplicateRouteClassificationOverride(
  overrides: readonly WizardRouteClassificationOverride[],
  routeDraftKey: string,
  excludeKey?: string,
): boolean {
  return overrides.some(
    (o) => o.key !== excludeKey && o.routeDraftKey === routeDraftKey,
  )
}

export function buildStreamGovernancePayload(
  dataProtection: WizardDataProtectionState,
  routeDraftKeyToId: RouteDraftKeyToIdMap,
): StreamGovernanceDocument {
  const validIntents = dataProtection.intents.filter(wizardDataProtectionIntentReady)

  const rules = validIntents.map((intent) => {
    const fieldPath = normalizeOverrideFieldPath(intent.detectedField)
    return {
      field_path: fieldPath,
      sensitivity_type: inferWizardSensitivityClass(fieldPath),
      default_protection_action: intent.protectionAction,
      default_delivery_behavior: intent.deliveryBehavior,
      enabled: true,
    }
  })

  const protectionOverrides = dataProtection.routeOverrides
    .filter((o) => o.enabled)
    .map((override) => {
      const routeId = routeDraftKeyToId.get(override.routeDraftKey)
      if (routeId == null) return null
      return {
        field_path: normalizeOverrideFieldPath(override.fieldPath),
        route_id: routeId,
        protection_action: override.protectionAction,
        delivery_behavior: override.deliveryBehavior,
        enabled: true,
      }
    })
    .filter((o): o is NonNullable<typeof o> => o != null)

  const classificationOverrides = dataProtection.routeClassificationOverrides
    .filter((o) => o.enabled && o.routeDraftKey)
    .map((override) => {
      const routeId = routeDraftKeyToId.get(override.routeDraftKey)
      if (routeId == null) return null
      return {
        route_id: routeId,
        classification_level: override.classificationLevel,
        enabled: true,
      }
    })
    .filter((o): o is NonNullable<typeof o> => o != null)

  const route_overrides = [...protectionOverrides, ...classificationOverrides]

  return {
    enabled: validIntents.length > 0 || route_overrides.length > 0,
    rules,
    route_overrides,
  }
}

export function governancePayloadHasContent(payload: StreamGovernanceDocument): boolean {
  return payload.rules.length > 0 || payload.route_overrides.length > 0
}

export function wizardPolicyRouteOverrides(
  routeDrafts: readonly WizardRouteDraft[],
  routeDraftKeyToId: RouteDraftKeyToIdMap,
): GovernanceRouteOverride[] {
  const overrides: GovernanceRouteOverride[] = []
  for (const draft of routeDrafts) {
    if (routeGovernanceConcernDisposition(draft, 'policy') !== 'replace') continue
    const routeId = routeDraftKeyToId.get(draft.key)
    const behavior = routePolicyDeliveryBehavior(draft)
    if (routeId == null || behavior == null) continue
    overrides.push({
      field_path: null,
      route_id: routeId,
      delivery_behavior: behavior,
      enabled: true,
    })
  }
  return overrides
}

function managedPolicyRouteIds(
  routeDrafts: readonly WizardRouteDraft[],
  routeIdsByDraftKey: Record<string, number>,
): Set<number> {
  const ids = new Set<number>()
  for (const draft of routeDrafts) {
    if (routeGovernanceConcernDisposition(draft, 'policy') === 'skip') continue
    const routeId = resolveWizardRouteDraftId(draft, routeIdsByDraftKey)
    if (routeId != null) ids.add(routeId)
  }
  return ids
}

/** Routes whose Route Protection concern this save owns (loaded or authored). */
function managedProtectionRouteIds(
  routeDrafts: readonly WizardRouteDraft[],
  routeIdsByDraftKey: Record<string, number>,
): Set<number> {
  const ids = new Set<number>()
  for (const draft of routeDrafts) {
    if (routeGovernanceConcernDisposition(draft, 'protection') === 'skip') continue
    const routeId = resolveWizardRouteDraftId(draft, routeIdsByDraftKey)
    if (routeId != null) ids.add(routeId)
  }
  return ids
}

/** Governance route overrides of the Route Protection overrides (BFS F-402, F-1904). */
export function wizardRouteCardOverrides(
  routeDrafts: readonly WizardRouteDraft[],
  routeIdsByDraftKey: Record<string, number>,
  shared: SharedDeliveryByField,
): GovernanceRouteOverride[] {
  const overrides: GovernanceRouteOverride[] = []
  for (const draft of routeDrafts) {
    if (routeGovernanceConcernDisposition(draft, 'protection') === 'skip') continue
    const routeId = resolveWizardRouteDraftId(draft, routeIdsByDraftKey)
    if (routeId == null) continue
    for (const row of routeCardGovernanceRows(draft, shared)) {
      overrides.push({
        field_path: normalizeOverrideFieldPath(row.fieldPath),
        route_id: routeId,
        ...(row.audit ? { protection_action: 'audit' } : {}),
        ...(row.delivery ? { delivery_behavior: row.delivery } : {}),
        enabled: true,
      })
    }
  }
  return overrides
}

function wizardRouteCardChoices(
  routeDrafts: readonly WizardRouteDraft[],
  routeIdsByDraftKey: Record<string, number>,
): Map<string, { action: string; delivery: string }> {
  const choices = new Map<string, { action: string; delivery: string }>()
  for (const draft of routeDrafts) {
    if (routeGovernanceConcernDisposition(draft, 'protection') === 'skip') continue
    const routeId = resolveWizardRouteDraftId(draft, routeIdsByDraftKey)
    if (routeId == null) continue
    for (const [fieldPath, choice] of routeCardFieldChoices(draft)) {
      choices.set(`${routeId}:${normalizeOverrideFieldPath(fieldPath)}`, choice)
    }
  }
  return choices
}

function routeFieldKey(override: GovernanceRouteOverride): string {
  return `${override.route_id}:${normalizeOverrideFieldPath(override.field_path ?? '')}`
}

/** True for a stored row that the operator removed; an empty field stands for the Route floor. */
function isRemovedRouteOverride(override: GovernanceRouteOverride, removedKeys: ReadonlySet<string>): boolean {
  if (!removedKeys.has(routeFieldKey(override))) return false
  if ((override.field_path ?? '').trim() !== '') return true
  return (
    (override.classification_level ?? '').trim() !== '' &&
    (override.protection_action ?? '').trim() === '' &&
    (override.delivery_behavior ?? '').trim() === ''
  )
}

function routeCardReadBackErrors(
  readBack: StreamGovernanceDocument,
  managed: ReadonlySet<number>,
  writtenOverrides: readonly GovernanceRouteOverride[],
): string[] {
  // Rows can come from a Route Protection override (route card) or from the Stream Data
  // Protection route overrides; both are in the written document (BFS F-903).
  const rowsOf = (overrides: readonly GovernanceRouteOverride[]) =>
    new Map(
      overrides
        .filter((override) => override.enabled !== false && isRouteCardOverride(override) && managed.has(override.route_id))
        .map((override) => [routeFieldKey(override), override]),
    )
  const kind = (override: GovernanceRouteOverride) =>
    (override.protection_action ?? '').trim() === '' ? 'Delivery Behavior' : 'Audit only'
  const desired = rowsOf(writtenOverrides)
  const actual = rowsOf(readBack.route_overrides ?? [])
  const errors: string[] = []
  for (const [key, override] of desired) {
    const stored = actual.get(key)
    if (stored == null || kind(stored) !== kind(override)) {
      errors.push(`route ${override.route_id} protection: governance read-back is missing the ${kind(override)} override`)
    } else if ((stored.delivery_behavior ?? '') !== (override.delivery_behavior ?? '')) {
      errors.push(
        `route ${override.route_id} protection: governance read-back delivery_behavior=${stored.delivery_behavior ?? 'missing'} for ${override.field_path}, expected ${override.delivery_behavior ?? 'none'}`,
      )
    }
  }
  for (const [key, override] of actual) {
    if (!desired.has(key)) {
      errors.push(`route ${override.route_id} protection: governance read-back still has a removed ${kind(override)} override`)
    }
  }
  return errors
}

function governanceRuleKey(rule: StreamGovernanceDocument['rules'][number]): string {
  return normalizeOverrideFieldPath(rule.field_path)
}

/**
 * Field-level identity. Action and classification values are payload, not identity,
 * so an edit replaces the same route/field row instead of appending a second one.
 * Absent keys stay untouched: edit does not hydrate field-level governance, so an
 * omitted row means unchanged rather than cleared.
 */
function fieldLevelOverrideKey(override: GovernanceRouteOverride): string | null {
  if (isWizardOwnedPolicyRouteOverride(override)) return null
  const classification = (override.classification_level ?? '').trim()
  const field = (override.field_path ?? '').trim()
  if (classification && !field) return `classification:${override.route_id}`
  if (field) return `protection:${override.route_id}:${normalizeOverrideFieldPath(field)}`
  const protection = (override.protection_action ?? '').trim()
  const delivery = (override.delivery_behavior ?? '').trim()
  return `other:${override.route_id}:${protection}:${delivery}:${classification}`
}

function mergeByStableKey<T>(
  current: readonly T[],
  incoming: readonly T[],
  keyOf: (item: T) => string,
): T[] {
  const incomingByKey = new Map(incoming.map((item) => [keyOf(item), item]))
  const seen = new Set<string>()
  const merged: T[] = []
  for (const item of current) {
    const key = keyOf(item)
    if (seen.has(key)) continue
    seen.add(key)
    const replacement = incomingByKey.get(key)
    if (replacement) {
      // Preserve persisted override identity and non-Wizard facets (e.g.
      // classification on a field protection row, delivery on a Route floor).
      merged.push({ ...item, ...replacement })
      incomingByKey.delete(key)
    } else {
      merged.push(item)
    }
  }
  for (const item of incoming) {
    const key = keyOf(item)
    if (!incomingByKey.has(key)) continue
    merged.push(item)
    incomingByKey.delete(key)
  }
  return merged
}

/**
 * Overlay Wizard field-level rules and overrides onto current governance by stable
 * key. Unrelated persisted rows stay. Wizard-owned Policy delivery overrides are
 * still replaced only for routes whose Policy concern is loaded or authored.
 */
export function mergeStreamGovernanceDocument(
  current: StreamGovernanceDocument | null,
  wizard: StreamGovernanceDocument,
  routeDrafts: readonly WizardRouteDraft[],
  routeIdsByDraftKey: Record<string, number>,
  removedRuleFieldPaths: readonly string[] = [],
  removedRouteOverrideKeys: ReadonlySet<string> = new Set(),
): StreamGovernanceDocument {
  const managed = managedPolicyRouteIds(routeDrafts, routeIdsByDraftKey)
  const policyOverrides = wizardPolicyRouteOverrides(
    routeDrafts,
    buildRouteDraftKeyToIdMap(routeDrafts, routeIdsByDraftKey),
  )
  const currentOverrides = current?.route_overrides ?? []
  const keptPolicy = currentOverrides.filter(
    (override) => isWizardOwnedPolicyRouteOverride(override) && !managed.has(override.route_id),
  )
  // The rows of a Route Protection override this save owns are replaced as a set.
  const managedProtection = managedProtectionRouteIds(routeDrafts, routeIdsByDraftKey)
  const currentField = currentOverrides
    .filter(
      (override) =>
        !isWizardOwnedPolicyRouteOverride(override) &&
        !(isRouteCardOverride(override) && managedProtection.has(override.route_id)) &&
        !isRemovedRouteOverride(override, removedRouteOverrideKeys),
    )
  const sharedOverrides = wizard.route_overrides.filter((override) => !isWizardOwnedPolicyRouteOverride(override))
  const sharedKeys = new Set(sharedOverrides.map(routeFieldKey))
  const cardOverrides = wizardRouteCardOverrides(
    routeDrafts,
    routeIdsByDraftKey,
    sharedDeliveryByField(
      wizard.rules.map((rule) => ({
        fieldPath: rule.field_path,
        behavior: rule.default_delivery_behavior,
        enabled: rule.enabled !== false,
      })),
    ),
  )
  const cardChoices = wizardRouteCardChoices(routeDrafts, routeIdsByDraftKey)
  const wizardField = [
    // One row per Route and field. A Protection override on the Route itself is the closer choice,
    // so its action and delivery replace those of the shared Data Protection step (BFS F-2301).
    ...sharedOverrides.map((override) => {
      const choice = cardChoices.get(routeFieldKey(override))
      if (choice == null || (override.field_path ?? '').trim() === '') return override
      return { ...override, protection_action: choice.action, delivery_behavior: choice.delivery }
    }),
    ...cardOverrides.filter((override) => !sharedKeys.has(routeFieldKey(override))),
  ]
  const fieldOverrides = mergeByStableKey(currentField, wizardField, (override) => {
    return fieldLevelOverrideKey(override) ?? `policy:${override.route_id}`
  })
  // Rules the operator removed in Edit Stream (they were in the saved intents and are
  // not in the draft any more) leave the document too; other persisted rows stay.
  const removed = new Set(removedRuleFieldPaths.map((path) => normalizeOverrideFieldPath(path)))
  const keptRules = (current?.rules ?? []).filter((rule) => !removed.has(governanceRuleKey(rule)))
  const rules = mergeByStableKey(keptRules, wizard.rules, governanceRuleKey)
  const route_overrides = [...fieldOverrides, ...keptPolicy, ...policyOverrides]
  const enabled =
    wizard.enabled ||
    rules.length > 0 ||
    route_overrides.length > 0 ||
    (removed.size === 0 && Boolean(current?.enabled))
  return { enabled, rules, route_overrides }
}

function policyReadBackErrors(
  readBack: StreamGovernanceDocument,
  routeDrafts: readonly WizardRouteDraft[],
  routeIdsByDraftKey: Record<string, number>,
): string[] {
  const errors: string[] = []
  for (const draft of routeDrafts) {
    const disposition = routeGovernanceConcernDisposition(draft, 'policy')
    if (disposition === 'skip') continue
    const routeId = resolveWizardRouteDraftId(draft, routeIdsByDraftKey)
    if (routeId == null) continue
    const actual = readBack.route_overrides.find(
      (override) =>
        override.route_id === routeId &&
        override.enabled !== false &&
        isWizardOwnedPolicyRouteOverride(override),
    )
    if (disposition === 'clear') {
      if (actual) {
        errors.push(
          `route ${routeId} policy: governance read-back still has delivery_behavior=${actual.delivery_behavior ?? 'unknown'}`,
        )
      }
      continue
    }
    const expected = routePolicyDeliveryBehavior(draft)
    if (expected == null || actual?.delivery_behavior !== expected) {
      errors.push(
        `route ${routeId} policy: governance read-back delivery_behavior=${actual?.delivery_behavior ?? 'missing'}, expected ${expected ?? 'missing'}`,
      )
    }
  }
  return errors
}

export async function persistWizardStreamGovernance(
  streamId: number,
  state: WizardState,
  routeIdsByDraftKey: Record<string, number>,
  options: {
    removedRuleFieldPaths?: readonly string[]
    /**
     * Route overrides that were loaded into this editor and that the operator removed.
     * An empty field path stands for the Classification floor of the Route (BFS F-1907).
     */
    removedRouteOverrides?: ReadonlyArray<{ routeDraftKey: string; fieldPath: string }>
  } = {},
): Promise<GovernancePersistResult> {
  const removedRuleFieldPaths = options.removedRuleFieldPaths ?? []
  const routeDrafts = state.destinations.routeDrafts
  const routeDraftKeyToId = buildRouteDraftKeyToIdMap(routeDrafts, routeIdsByDraftKey)
  const wizardPayload = buildStreamGovernancePayload(state.dataProtection, routeDraftKeyToId)
  const removedRouteOverrideKeys = new Set(
    (options.removedRouteOverrides ?? []).flatMap(({ routeDraftKey, fieldPath }) => {
      const routeId = routeDraftKeyToId.get(routeDraftKey)
      return routeId == null ? [] : [`${routeId}:${normalizeOverrideFieldPath(fieldPath)}`]
    }),
  )
  const policyTouchesDraft = routeDrafts.some(
    (draft) => routeGovernanceConcernDisposition(draft, 'policy') !== 'skip',
  )
  const protectionTouchesDraft = routeDrafts.some(
    (draft) =>
      routeGovernanceConcernDisposition(draft, 'protection') !== 'skip' &&
      (routeCardGovernanceRows(draft, new Map()).length > 0 ||
        routeAuditOnlyFieldPaths(draft).length > 0 ||
        draft.governanceLoad?.protection === 'hydrated'),
  )

  if (
    !governancePayloadHasContent(wizardPayload) &&
    !policyTouchesDraft &&
    !protectionTouchesDraft &&
    removedRouteOverrideKeys.size === 0 &&
    removedRuleFieldPaths.length === 0
  ) {
    return { saved: true, errors: [], warnings: [] }
  }

  const warnings: string[] = []
  const skippedProtection = state.dataProtection.routeOverrides.filter(
    (o) => o.enabled && !routeDraftKeyToId.has(o.routeDraftKey),
  )
  const skippedClassification = state.dataProtection.routeClassificationOverrides.filter(
    (o) => o.enabled && !routeDraftKeyToId.has(o.routeDraftKey),
  )
  const skippedPolicy = routeDrafts.filter((draft) => {
    if (routeGovernanceConcernDisposition(draft, 'policy') !== 'replace') return false
    return resolveWizardRouteDraftId(draft, routeIdsByDraftKey) == null
  })
  const skippedCount = skippedProtection.length + skippedClassification.length + skippedPolicy.length
  if (skippedCount > 0) {
    warnings.push(`${skippedCount} route override(s) skipped — route was not created.`)
  }

  let current: Awaited<ReturnType<typeof fetchStreamGovernance>>
  try {
    current = await fetchStreamGovernance(streamId)
  } catch (err) {
    return {
      saved: false,
      errors: [`governance: could not read current governance; refusing to replace (${formatApiErrorMessage(err)})`],
      warnings,
    }
  }
  if (current == null) {
    return {
      saved: false,
      errors: ['governance: could not read current governance; refusing to replace'],
      warnings,
    }
  }
  if (!current.updated_at) {
    return {
      saved: false,
      errors: ['governance: concurrency token is missing, so this draft was not written.'],
      warnings,
    }
  }

  const payload = mergeStreamGovernanceDocument(
    current,
    wizardPayload,
    routeDrafts,
    routeIdsByDraftKey,
    removedRuleFieldPaths,
    removedRouteOverrideKeys,
  )
  const removedSet = new Set(removedRuleFieldPaths.map((path) => normalizeOverrideFieldPath(path)))
  const removesExistingRule = (current.rules ?? []).some((rule) => removedSet.has(governanceRuleKey(rule)))
  const policyOverrides = wizardPolicyRouteOverrides(routeDrafts, routeDraftKeyToId)
  const managedPolicyIds = new Set(
    routeDrafts.flatMap((draft) => {
      if (routeGovernanceConcernDisposition(draft, 'policy') === 'skip') return []
      const routeId = resolveWizardRouteDraftId(draft, routeIdsByDraftKey)
      return routeId == null ? [] : [routeId]
    }),
  )
  const removesExistingPolicy = (current.route_overrides ?? []).some(
    (override) => isWizardOwnedPolicyRouteOverride(override) && managedPolicyIds.has(override.route_id),
  )
  const managedProtectionIds = managedProtectionRouteIds(routeDrafts, routeIdsByDraftKey)
  const isManagedCardRow = (override: GovernanceRouteOverride) =>
    isRouteCardOverride(override) && managedProtectionIds.has(override.route_id)
  const writesCardRows = payload.route_overrides.some(isManagedCardRow)
  const removesExistingCardRows = (current.route_overrides ?? []).some(isManagedCardRow)
  if (
    !governancePayloadHasContent(wizardPayload) &&
    policyOverrides.length === 0 &&
    !writesCardRows &&
    !removesExistingPolicy &&
    !removesExistingCardRows &&
    removedRouteOverrideKeys.size === 0 &&
    !removesExistingRule
  ) {
    return { saved: true, errors: [], warnings }
  }

  let governanceWrittenAt: string | null = null
  try {
    const written = await putStreamGovernance(streamId, { ...payload, expected_updated_at: current.updated_at })
    governanceWrittenAt = written.updated_at ?? null
  } catch (err) {
    return {
      saved: false,
      errors: [`governance: ${formatApiErrorMessage(err)}`],
      warnings,
    }
  }

  let readBack: Awaited<ReturnType<typeof fetchStreamGovernance>>
  try {
    readBack = await fetchStreamGovernance(streamId)
  } catch (err) {
    return {
      saved: false,
      errors: [`governance: read-back failed (${formatApiErrorMessage(err)})`],
      warnings,
      streamUpdatedAt: governanceWrittenAt,
    }
  }
  if (readBack == null) {
    return {
      saved: false,
      errors: ['governance: read-back returned no result'],
      warnings,
      streamUpdatedAt: governanceWrittenAt,
    }
  }
  const readBackErrors = [
    ...policyReadBackErrors(readBack, routeDrafts, routeIdsByDraftKey),
    ...routeCardReadBackErrors(readBack, managedProtectionIds, payload.route_overrides),
    ...(readBack.route_overrides ?? [])
      .filter(
        (override) =>
          isRemovedRouteOverride(override, removedRouteOverrideKeys) &&
          !payload.route_overrides.some((written) => fieldLevelOverrideKey(written) === fieldLevelOverrideKey(override)),
      )
      .map((override) => `route ${override.route_id}: governance read-back still has a removed override`),
  ]
  const keptWizardPaths = new Set(wizardPayload.rules.map((rule) => governanceRuleKey(rule)))
  for (const rule of readBack.rules ?? []) {
    const key = governanceRuleKey(rule)
    if (removedSet.has(key) && !keptWizardPaths.has(key)) {
      readBackErrors.push(`governance read-back still has the removed Data Protection rule for ${key}`)
    }
  }
  if (readBackErrors.length > 0) {
    return { saved: false, errors: readBackErrors, warnings, streamUpdatedAt: governanceWrittenAt }
  }
  return { saved: true, errors: [], warnings, streamUpdatedAt: governanceWrittenAt }
}
