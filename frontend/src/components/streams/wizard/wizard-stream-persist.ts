import { fetchStreamClassificationRules } from '../../../api/gdcClassification'
import { fetchStreamPolicyRules } from '../../../api/gdcPolicy'
import { fetchStreamProtectionRules } from '../../../api/gdcProtection'
import { createRoute, deleteRoute, fetchRouteByIdFresh, updateRoute, updateRouteWithFreshToken } from '../../../api/gdcRoutes'
import { fetchStreamGovernance } from '../../../api/gdcStreamGovernance'
import {
  fetchRouteTransformEffective,
  saveRouteEnrichmentUiConfig,
  saveRouteMappingUiConfig,
} from '../../../api/gdcRouteTransform'
import { saveStreamMappingUiConfigStrict } from '../../../api/gdcRuntimeUi'
import { fetchStreamByIdFresh, updateStream } from '../../../api/gdcStreams'
import {
  applyExplicitCheckpointClear,
  applyExplicitEventPathClear,
  buildAdvancedStreamConfigJsonPatch,
  mergeStreamConfigJson,
} from './wizard-stream-config-sync'
import {
  buildRouteCreatePayloads,
  buildRouteTransformPersistPlans,
  buildPersistedStreamConfigPayload,
  buildStreamCreatePayload,
  buildWizardFieldMappingsPayload,
  enrichmentDictFromRows,
  expectedRouteTransformProcessingStatus,
  routeTransformOverridePersistPayload,
  wizardFieldMappingsReady,
  wizardTransformReady,
  type WizardRouteDraft,
  type WizardState,
} from './wizard-state'
import { persistWizardDataProtectionIntents, resolveWizardProtectionIntents, unusableProtectionRowsError } from './wizard-data-protection-persist'
import { precheckWizardProtectionPaths } from './wizard-data-protection-path-resolve'
import { mergeSchemaDriftPolicyIntoConfigJson } from './wizard-schema-drift-policy-persist'
import { persistWizardStreamGovernance } from './wizard-governance-persist'
import { normalizeWizardDetectedField } from './wizard-data-protection-fields'
import {
  persistWizardRouteGovernanceBundles,
  verifyWizardRouteGovernanceEffective,
} from './wizard-route-governance-bundle'
import { formatApiErrorMessage, parseApiError } from '../../../lib/api-error-message'
import { UNMAPPED_FIELDS_POLICY_KEY } from '../../../utils/advancedTransformConfig'

export type WizardStreamPersistResult = {
  ok: boolean
  errors: string[]
  /** Client draft key to server route id for creates/updates that succeeded. */
  routeIdsByDraftKey: Record<string, number>
  /** Present when the stream update used the merge-read token and the server accepted it. */
  streamUpdatedAt?: string | null
  /** New Route.updated_at for drafts whose broad update succeeded. */
  routeUpdatedAtByDraftKey?: Record<string, string>
  /** True when this call created Data Protection rules that must become the confirmed concern. */
  dataProtectionPersisted?: boolean
  /** Server-acknowledged objects before an eventual later failure. */
  persistedObjects: string[]
  /** Objects or concerns that were not confirmed by this save attempt. */
  notPersistedObjects: string[]
}

export type SyncRoutesResult = {
  errors: string[]
  /** Server route id keyed by draft key (existing `route-N` or newly created). */
  routeIdsByDraftKey: Record<string, number>
  routeUpdatedAtByDraftKey: Record<string, string>
  persistedObjects: string[]
  notPersistedObjects: string[]
}

export type ReviewedRevisionPreflightResult = {
  errors: string[]
  stream: Awaited<ReturnType<typeof fetchStreamByIdFresh>>
}

function routeKeyToId(key: string): number | null {
  const match = /^route-(\d+)$/.exec(key)
  if (!match) return null
  const id = Number(match[1])
  return Number.isFinite(id) ? id : null
}

function normalizedRevision(value: string | null | undefined): string | null {
  const revision = typeof value === 'string' ? value.trim() : ''
  return revision || null
}

/**
 * Validate every reviewed server-owned revision before the first write.
 * This closes the gap where a fresh GET token could silently turn an old browser
 * draft into a current write and catches stale multi-Route edits before an earlier
 * object has already been persisted. Server-side row locks remain authoritative
 * for races that occur after this preflight.
 */
export async function preflightWizardReviewedRevision(
  streamId: number,
  state: WizardState,
  confirmedState?: WizardState | null,
): Promise<ReviewedRevisionPreflightResult> {
  const errors: string[] = []
  const reviewedStreamToken = normalizedRevision(state.streamUpdatedAt)
  let stream: Awaited<ReturnType<typeof fetchStreamByIdFresh>> = null
  try {
    stream = await fetchStreamByIdFresh(streamId)
  } catch {
    // An unavailable revision read is not authorization to write against stale state.
  }
  if (stream == null) {
    errors.push(`stream ${streamId}: current server revision could not be read; reviewed configuration was not applied.`)
  } else if (!reviewedStreamToken) {
    errors.push(`stream ${streamId}: reviewed revision token is missing; reviewed configuration was not applied.`)
  } else if (normalizedRevision(stream.updated_at) !== reviewedStreamToken) {
    errors.push(
      `Someone else saved this Stream after you opened it, so nothing was saved. Your changes are still in this browser: choose Discard local changes to load the saved version, then make your change again. (stream ${streamId}: STREAM_STALE_WRITE)`,
    )
  }

  const reviewedRoutes = new Map<number, WizardRouteDraft>()
  for (const draft of [...(confirmedState?.destinations.routeDrafts ?? []), ...state.destinations.routeDrafts]) {
    const routeId = routeKeyToId(draft.key)
    if (routeId != null) reviewedRoutes.set(routeId, draft)
  }
  for (const [routeId, draft] of reviewedRoutes) {
    const reviewedToken = normalizedRevision(draft.updatedAt)
    if (!reviewedToken) {
      errors.push(`route ${routeId}: reviewed concurrency token is missing; no configuration was written.`)
      continue
    }
    let current: Awaited<ReturnType<typeof fetchRouteByIdFresh>> = null
    try {
      current = await fetchRouteByIdFresh(routeId)
    } catch {
      // A failed Route preflight must preserve all reviewed configuration without writes.
    }
    if (current == null) {
      errors.push(`route ${routeId}: current server revision could not be read; no configuration was written.`)
      continue
    }
    if (
      (current.stream_id != null && current.stream_id !== streamId) ||
      (current.destination_id != null && current.destination_id !== draft.destinationId)
    ) {
      errors.push(
        `route ${routeId}: reviewed dependency changed (Stream/Destination mismatch); refresh before applying.`,
      )
      continue
    }
    if (normalizedRevision(current.updated_at) !== reviewedToken) {
      errors.push(
        `Route ${routeId} was also changed after you opened this page. (route ${routeId}: ROUTE_STALE_WRITE)`,
      )
    }
  }
  return { errors, stream }
}

export async function syncRoutes(
  streamId: number,
  state: WizardState,
  options?: { confirmedState?: WizardState | null },
): Promise<SyncRoutesResult> {
  const errors: string[] = []
  const persistedObjects: string[] = []
  const notPersistedObjects: string[] = []
  const routeIdsByDraftKey: Record<string, number> = {}
  const routeUpdatedAtByDraftKey: Record<string, string> = {}
  const payloads = buildRouteCreatePayloads(streamId, state.destinations)

  for (const [index, draft] of state.destinations.routeDrafts.entries()) {
    const routeId = routeKeyToId(draft.key)
    const payload = payloads[index]
    if (!payload || payload.destination_id !== draft.destinationId) {
      errors.push(`route ${draft.key}: could not match a payload for this draft`)
      continue
    }

    try {
      if (routeId != null) {
        if (!draft.updatedAt) {
          errors.push(`route ${routeId}: concurrency token is missing, so this draft was not written.`)
          continue
        }
        const updated = await updateRoute(routeId, {
          stream_id: streamId,
          enabled: payload.enabled,
          failure_policy: payload.failure_policy,
          status: payload.status,
          rate_limit_json: payload.rate_limit_json,
          formatter_config_json: payload.formatter_config_json,
          expected_updated_at: draft.updatedAt,
        })
        routeIdsByDraftKey[draft.key] = routeId
        persistedObjects.push(`Route #${routeId}`)
        if (updated.updated_at) routeUpdatedAtByDraftKey[draft.key] = updated.updated_at
      } else {
        const created = await createRoute(payload)
        routeIdsByDraftKey[draft.key] = created.id
        // Callers remap the local draft key to route-{id} before applying
        // server revisions, so the new Route token must use that final key.
        if (created.updated_at) routeUpdatedAtByDraftKey[`route-${created.id}`] = created.updated_at
        persistedObjects.push(`Route #${created.id}`)
      }
    } catch (err) {
      errors.push(`route ${draft.destinationId}: ${formatApiErrorMessage(err)}`)
      notPersistedObjects.push(routeId == null ? `Route for Destination #${draft.destinationId}` : `Route #${routeId}`)
    }
  }

  const protectedIds = new Set<number>()
  for (const draft of state.destinations.routeDrafts) {
    const existingId = routeKeyToId(draft.key)
    if (existingId != null) protectedIds.add(existingId)
  }
  const keptIds = new Set(Object.values(routeIdsByDraftKey))
  const priorRouteIds = options?.confirmedState != null
    ? options.confirmedState.destinations.routeDrafts
        .map((draft) => routeKeyToId(draft.key))
        .filter((routeId): routeId is number => routeId != null)
    : (state.outcome?.routeIds ?? [])
  for (const priorId of priorRouteIds) {
    if (keptIds.has(priorId) || protectedIds.has(priorId)) continue
    const reviewedPrior = options?.confirmedState?.destinations.routeDrafts.find(
      (candidate) => routeKeyToId(candidate.key) === priorId,
    )
    try {
      if (reviewedPrior?.updatedAt) {
        await updateRoute(priorId, {
          stream_id: streamId,
          enabled: false,
          status: 'DISABLED',
          expected_updated_at: reviewedPrior.updatedAt,
        })
      } else if (options?.confirmedState != null) {
        throw new Error(`reviewed concurrency token is missing for Route #${priorId}`)
      } else {
        // Standalone/create compatibility path. Stream Edit always supplies confirmedState
        // and therefore never upgrades a reviewed deletion to a fresh-token write.
        await updateRouteWithFreshToken(priorId, {
          stream_id: streamId,
          enabled: false,
          status: 'DISABLED',
        })
      }
    } catch (err) {
      errors.push(`disable route ${priorId}: ${formatApiErrorMessage(err)}`)
      notPersistedObjects.push(`Route #${priorId} removal`)
      continue
    }
    try {
      await deleteRoute(priorId)
      persistedObjects.push(`Route #${priorId} removal`)
    } catch (err) {
      errors.push(`delete route ${priorId}: ${formatApiErrorMessage(err)}`)
      notPersistedObjects.push(`Route #${priorId} removal`)
    }
  }

  return { errors, routeIdsByDraftKey, routeUpdatedAtByDraftKey, persistedObjects, notPersistedObjects }
}

export function applyPersistedRevisions(
  state: WizardState,
  revisions: { streamUpdatedAt?: string | null; routeUpdatedAtByDraftKey?: Record<string, string> },
): WizardState {
  const routeUpdatedAtByDraftKey = revisions.routeUpdatedAtByDraftKey ?? {}
  const routeDrafts = state.destinations.routeDrafts.map((draft) => {
    const nextToken = routeUpdatedAtByDraftKey[draft.key]
    return nextToken ? { ...draft, updatedAt: nextToken } : draft
  })
  return {
    ...state,
    streamUpdatedAt: revisions.streamUpdatedAt ?? state.streamUpdatedAt,
    destinations: { ...state.destinations, routeDrafts },
  }
}

/** Keep a newly created server id on the current draft without copying the rest of the saved snapshot. */
export function applyCreatedRouteIdentity(
  state: WizardState,
  routeIdsByDraftKey: Record<string, number>,
): WizardState {
  let changed = false
  const keyRemap = new Map<string, string>()
  const routeDrafts = state.destinations.routeDrafts.map((draft) => {
    const serverId = routeIdsByDraftKey[draft.key]
    if (serverId == null) return draft
    const nextKey = `route-${serverId}`
    if (draft.key === nextKey) return draft
    changed = true
    keyRemap.set(draft.key, nextKey)
    return { ...draft, key: nextKey }
  })
  const remapRouteDraftKey = <T extends { routeDraftKey: string }>(row: T): T => {
    const nextKey = keyRemap.get(row.routeDraftKey)
    return nextKey == null ? row : { ...row, routeDraftKey: nextKey }
  }
  const nextIds = [...(state.outcome?.routeIds ?? [])]
  for (const id of Object.values(routeIdsByDraftKey)) {
    if (!nextIds.includes(id)) {
      nextIds.push(id)
      changed = true
    }
  }
  if (!changed) return state
  const dataProtection =
    keyRemap.size === 0
      ? state.dataProtection
      : {
          ...state.dataProtection,
          routeOverrides: state.dataProtection.routeOverrides.map(remapRouteDraftKey),
          routeClassificationOverrides: state.dataProtection.routeClassificationOverrides.map(remapRouteDraftKey),
        }
  return {
    ...state,
    destinations: { ...state.destinations, routeDrafts },
    dataProtection,
    outcome: state.outcome
      ? { ...state.outcome, routeIds: nextIds, routeId: state.outcome.routeId ?? nextIds[0] ?? null }
      : state.outcome,
  }
}

export async function persistWizardRouteTransformOverrides(
  drafts: WizardRouteDraft[],
  routeIdsByDraftKey: Record<string, number>,
): Promise<string[]> {
  const errors: string[] = []
  for (const plan of buildRouteTransformPersistPlans(drafts, routeIdsByDraftKey)) {
    try {
      const mappingAction = plan.mapping
      if (mappingAction.inherit === true) {
        await saveRouteMappingUiConfig(plan.routeId, { inherit: true })
      } else {
        const mappingBody: {
          field_mappings: Record<string, unknown>
          raw_payload_mode?: string | null
        } = { field_mappings: mappingAction.fieldMappings }
        if (mappingAction.rawPayloadMode !== undefined) {
          mappingBody.raw_payload_mode = mappingAction.rawPayloadMode
        }
        await saveRouteMappingUiConfig(plan.routeId, {
          inherit: false,
          mapping: mappingBody,
        })
      }
    } catch (err) {
      errors.push(
        `route ${plan.routeId} mapping: ${formatApiErrorMessage(err)}`,
      )
    }
    try {
      const enrichmentAction = plan.enrichment
      if (enrichmentAction.inherit === true) {
        await saveRouteEnrichmentUiConfig(plan.routeId, { inherit: true })
      } else {
        await saveRouteEnrichmentUiConfig(plan.routeId, {
          inherit: false,
          enrichment: {
            enabled: enrichmentAction.enabled,
            enrichment: enrichmentAction.enrichment,
            override_policy: enrichmentAction.override_policy,
          },
        })
      }
    } catch (err) {
      errors.push(
        `route ${plan.routeId} enrichment: ${formatApiErrorMessage(err)}`,
      )
    }
  }
  return errors
}

/**
 * Read back Transform Effective for routes with known ids and fail closed on mismatch.
 * Inherited routes must stay Inherited. Complete overrides must match Overridden/Mixed.
 * Incomplete (Intent only) overrides are not claimed as persisted — skipped here.
 */
export async function verifyWizardRouteTransformEffective(
  drafts: WizardRouteDraft[],
  routeIdsByDraftKey: Record<string, number>,
): Promise<string[]> {
  const errors: string[] = []

  for (const draft of drafts) {
    const routeId = routeIdsByDraftKey[draft.key] ?? routeKeyToId(draft.key)
    if (routeId == null || routeId <= 0) continue

    const inheritTransform = draft.inherit.transform !== false
    const payload = inheritTransform
      ? null
      : routeTransformOverridePersistPayload(draft.overrides?.transform)

    // Intent-only empty override: do not claim persisted/effective success.
    if (!inheritTransform && payload == null) continue

    const expectedStatus = inheritTransform
      ? ('Inherited' as const)
      : expectedRouteTransformProcessingStatus(payload!.fieldMappings, payload!.enrichment, {
          enrichmentRowPresent: payload!.enrichmentRowPresent,
          mappingRowPresent: payload!.mappingRowPresent,
        })

    let effective
    try {
      effective = await fetchRouteTransformEffective(routeId)
    } catch (err) {
      errors.push(
        `route ${routeId} transform effective: ${formatApiErrorMessage(err)}`,
      )
      continue
    }

    if (effective == null) {
      errors.push(
        `route ${routeId} transform: Effective API returned no result (expected ${expectedStatus})`,
      )
      continue
    }

    if (effective.processing_status !== expectedStatus) {
      errors.push(
        `route ${routeId} transform: expected ${expectedStatus} after save, Effective API returned ${effective.processing_status}`,
      )
    }
  }

  return errors
}

export type WizardStreamEditPersistOptions = {
  /** Last confirmed edit state. Required to tell a real clear from an unchanged empty draft. */
  confirmedState?: WizardState | null
}

export async function persistWizardStreamEdits(
  streamId: number,
  state: WizardState,
  options?: WizardStreamEditPersistOptions,
): Promise<WizardStreamPersistResult> {
  const errors: string[] = []
  const payload = buildStreamCreatePayload(state)
  if (payload == null) {
    return {
      ok: false,
      errors: ['Connector and source are required before saving.'],
      routeIdsByDraftKey: {},
      routeUpdatedAtByDraftKey: {},
      dataProtectionPersisted: false,
      persistedObjects: [],
      notPersistedObjects: ['Stream configuration'],
    }
  }

  const confirmed = options?.confirmedState ?? null
  const persistedObjects: string[] = []
  const notPersistedObjects: string[] = []
  const preflight = await preflightWizardReviewedRevision(streamId, state, confirmed)
  if (preflight.errors.length > 0) {
    return {
      ok: false,
      errors: preflight.errors,
      routeIdsByDraftKey: {},
      routeUpdatedAtByDraftKey: {},
      streamUpdatedAt: state.streamUpdatedAt ?? null,
      dataProtectionPersisted: false,
      persistedObjects: [],
      notPersistedObjects: ['Reviewed Stream/Route configuration'],
    }
  }

  // Atomic start: a Data Protection path that cannot be resolved must fail the whole save before the
  // first write, otherwise the stream/mapping/governance are persisted while the banner says the
  // save failed (F-149).
  const unusableRows = unusableProtectionRows(state, confirmed)
  const protectionPrecheck =
    unusableRows.length > 0 ? unusableRows : await precheckEditDataProtectionPaths(state, confirmed)
  if (protectionPrecheck.length > 0) {
    return {
      ok: false,
      errors: protectionPrecheck,
      routeIdsByDraftKey: {},
      routeUpdatedAtByDraftKey: {},
      streamUpdatedAt: state.streamUpdatedAt ?? null,
      dataProtectionPersisted: false,
      persistedObjects: [],
      notPersistedObjects: ['Data Protection', 'Nothing was written: fix the Data Protection rows and save again'],
    }
  }

  // Check the changed Data Protection paths before anything of that tab is written: a refused
  // change leaves every protection rule (BFS F-503) and the saved Schema Drift Policy, which
  // travels in the Stream config, as they were (BFS F-1405).
  const preflightError = await preflightEditDataProtection(state, confirmed)

  let streamUpdatedAt: string | null = null
  try {
    const existing = preflight.stream
    const token = normalizedRevision(state.streamUpdatedAt)
    if (existing == null || !token) {
      errors.push('stream: reviewed concurrency token is missing, so this draft was not written.')
      notPersistedObjects.push(`Stream #${streamId}`)
    } else {
      const existingConfig =
        existing?.config_json && typeof existing.config_json === 'object' && !Array.isArray(existing.config_json)
          ? (existing.config_json as Record<string, unknown>)
          : {}
      const sourcePayload =
        state.connector.sourceType === 'S3_OBJECT_POLLING' ? payload.config_json : buildPersistedStreamConfigPayload(state)
      const mergedConfig = mergeStreamConfigJson(
        existingConfig,
        sourcePayload,
        state.connector.sourceType === 'DATABASE_QUERY' ? {} : applyExplicitCheckpointClear(
          buildAdvancedStreamConfigJsonPatch(state.stream),
          confirmed?.stream,
          state.stream,
        ),
      )
      if (state.connector.sourceType === 'DATABASE_QUERY') {
        if (state.stream.dbCheckpointMode === 'NONE') delete mergedConfig.checkpoint_column
        if (state.stream.dbCheckpointMode !== 'COMPOSITE_ORDER') delete mergedConfig.checkpoint_order_column
      }
      const eventPaths = applyExplicitEventPathClear(mergedConfig, confirmed?.stream, state.stream)
      const config_json = mergeSchemaDriftPolicyIntoConfigJson(
        eventPaths.config,
        (preflightError == null ? state : (confirmed ?? state)).dataProtection,
      )
      if (
        (eventPaths.clearArray || eventPaths.clearRoot) &&
        !wizardFieldMappingsReady(state) &&
        ((eventPaths.clearArray && typeof existingConfig.event_array_path !== 'string') ||
          (eventPaths.clearRoot && typeof existingConfig.event_root_path !== 'string'))
      ) {
        errors.push(
          'stream: clearing an extraction path stored only on mapping, without field mappings, is not confirmed. Existing server mapping paths were not changed.',
        )
      }
      const updated = await updateStream(streamId, {
        name: payload.name,
        polling_interval: payload.polling_interval,
        stream_type: payload.stream_type,
        config_json,
        rate_limit_json: payload.rate_limit_json,
        expected_updated_at: token,
      })
      streamUpdatedAt = updated.updated_at ?? token
      persistedObjects.push(`Stream #${streamId}`)
    }
  } catch (err) {
    errors.push(`stream: ${formatApiErrorMessage(err)}`)
    notPersistedObjects.push(`Stream #${streamId}`)
  }

  // A Stream CAS can fail after the preflight GET if another writer advances
  // its revision. Without a confirmed Stream save, do not persist Mapping,
  // Route or Governance fragments of this now-stale draft.
  if (streamUpdatedAt == null) {
    return {
      ok: false,
      errors,
      routeIdsByDraftKey: {},
      routeUpdatedAtByDraftKey: {},
      streamUpdatedAt: state.streamUpdatedAt ?? null,
      dataProtectionPersisted: false,
      persistedObjects,
      notPersistedObjects,
    }
  }

  const fieldMappings = buildWizardFieldMappingsPayload(state)
  const enrichmentDict = enrichmentDictFromRows(state.enrichment, {
    advancedPassthrough: state.enrichmentPassthrough,
  })
  const hasMapping = wizardFieldMappingsReady(state)
  const hasEnrichment = Object.keys(enrichmentDict).length > 0

  const priorHadMapping = confirmed != null && wizardFieldMappingsReady(confirmed)
  const priorHadEnrichment = confirmed != null && Object.keys(enrichmentDictFromRows(confirmed.enrichment, {
    advancedPassthrough: confirmed.enrichmentPassthrough,
  })).length > 0
  // Without mapped fields only pass-through still delivers something, so only that can be saved.
  const clearsMapping = confirmed != null && !hasMapping && priorHadMapping
  const canClearMapping = wizardTransformReady(state)
  const clearMapping = clearsMapping && canClearMapping
  const mappingToSave = clearMapping ? { [UNMAPPED_FIELDS_POLICY_KEY]: 'pass_through' } : fieldMappings
  const clearEnrichment = confirmed != null && !hasEnrichment && priorHadEnrichment
  const enrichmentSignature = (candidate: WizardState) =>
    JSON.stringify({
      rules: candidate.enrichment,
      enabled: candidate.enrichmentEnabled ?? true,
      policy: candidate.enrichmentOverridePolicy ?? 'KEEP_EXISTING',
      passthrough: candidate.enrichmentPassthrough ?? {},
    })
  const enrichmentUnchanged = confirmed != null && enrichmentSignature(confirmed) === enrichmentSignature(state)
  if (clearsMapping && !canClearMapping) {
    errors.push(
      'Transform not saved: nothing would be delivered, because no field is mapped and unmapped fields are dropped. The saved mapping is still in use. Map at least one field or set Unmapped fields to Pass Through.',
    )
  }
  // An empty rule list is a valid choice and has to reach the server (BFS F-2741).
  const sendEnrichment = clearEnrichment || (hasEnrichment && !enrichmentUnchanged)
  if (hasMapping || clearMapping || sendEnrichment) {
    try {
      await saveStreamMappingUiConfigStrict(streamId, {
        mapping:
          hasMapping || clearMapping
            ? {
                field_mappings: mappingToSave,
                raw_payload_mode: state.mappingRawPayloadMode ?? null,
                event_array_path:
                  state.stream.useWholeResponseAsEvent || !state.stream.eventArrayPath.trim()
                    ? null
                    : state.stream.eventArrayPath.trim().startsWith('$')
                      ? state.stream.eventArrayPath.trim()
                      : `$.${state.stream.eventArrayPath.trim()}`,
                event_root_path: state.stream.eventRootPath.trim()
                  ? state.stream.eventRootPath.trim().startsWith('$')
                    ? state.stream.eventRootPath.trim()
                    : `$.${state.stream.eventRootPath.trim()}`
                  : null,
              }
            : null,
        enrichment:
          sendEnrichment
            ? {
                enabled: state.enrichmentEnabled ?? true,
                enrichment: enrichmentDictFromRows(state.enrichment, {
                  advancedPassthrough: state.enrichmentPassthrough,
                }),
                override_policy: state.enrichmentOverridePolicy ?? 'KEEP_EXISTING',
              }
            : null,
      })
      persistedObjects.push(`Stream #${streamId} Mapping/Enrichment`)
    } catch (err) {
      // A rule the server refuses stays in the draft, so that it can be corrected (BFS F-2727).
      const refused = parseApiError(err)
      errors.push(
        refused.code === 'TRANSFORM_CONFIG_INVALID'
          ? `Transform not saved: ${refused.message}`
          : `mapping-ui: ${formatApiErrorMessage(err)}`,
      )
      notPersistedObjects.push(`Stream #${streamId} Mapping/Enrichment`)
    }
  }

  const synced = await syncRoutes(streamId, state, { confirmedState: confirmed })
  errors.push(...synced.errors)
  persistedObjects.push(...synced.persistedObjects)
  notPersistedObjects.push(...synced.notPersistedObjects)
  // Only routes whose broad reviewed-revision sync succeeded may receive downstream
  // Transform/Governance writes. Helpers intentionally support `route-N` fallback for
  // create/standalone callers, so the reviewed edit flow filters failed routes first.
  const routeIdsByDraftKey: Record<string, number> = { ...synced.routeIdsByDraftKey }
  const persistedRouteDrafts = state.destinations.routeDrafts.filter(
    (draft) => routeIdsByDraftKey[draft.key] != null,
  )
  const routeSafeState: WizardState = {
    ...state,
    destinations: { ...state.destinations, routeDrafts: persistedRouteDrafts },
  }
  errors.push(
    ...(await persistWizardRouteTransformOverrides(persistedRouteDrafts, routeIdsByDraftKey)),
  )
  errors.push(
    ...(await verifyWizardRouteTransformEffective(persistedRouteDrafts, routeIdsByDraftKey)),
  )
  if (preflightError == null) {
    errors.push(
      ...(await persistWizardRouteGovernanceBundles(persistedRouteDrafts, routeIdsByDraftKey)),
    )
  }

  const protection =
    preflightError != null
      ? { error: preflightError, persisted: false }
      : await persistEditDataProtection(streamId, state, confirmed)
  if (protection.error) {
    // The Stream governance document is derived from the same Data Protection intents.
    // Writing it after the rules were refused would store an intent (for example a new
    // delivery behaviour) that the enforced rules do not have, and Discard could not
    // undo it. Keep the saved document on the rules that are actually in force.
    errors.push(protection.error)
  } else {
    try {
      const governanceResult = await persistWizardStreamGovernance(streamId, routeSafeState, routeIdsByDraftKey, {
        removedRuleFieldPaths: removedDataProtectionFieldPaths(confirmed, state),
        removedRouteOverrides: removedDataProtectionRouteOverrides(confirmed, state),
      })
      if (!governanceResult.saved) errors.push(...governanceResult.errors)
      if (governanceResult.streamUpdatedAt) streamUpdatedAt = governanceResult.streamUpdatedAt
    } catch (err) {
      errors.push(`governance: ${formatApiErrorMessage(err)}`)
    }
    errors.push(
      ...(await verifyWizardRouteGovernanceEffective(
        persistedRouteDrafts,
        routeIdsByDraftKey,
        state.dataProtection,
      )),
    )
  }

  if (errors.length > 0) {
    for (const error of errors) {
      const label = error.split(':', 1)[0]?.trim()
      if (label && !notPersistedObjects.includes(label)) notPersistedObjects.push(label)
    }
    // This save already wrote the Stream (and possibly governance), which moved the Stream
    // revision. Adopt the server's current revision so retrying the save, or discarding
    // the draft, is not refused as STREAM_STALE_WRITE (BFS F-903).
    try {
      const fresh = await fetchStreamByIdFresh(streamId)
      const freshToken = typeof fresh?.updated_at === 'string' ? fresh.updated_at.trim() : ''
      if (freshToken) streamUpdatedAt = freshToken
    } catch {
      // Keep the last acknowledged revision; the next preflight reports a real conflict.
    }
  }
  return {
    ok: errors.length === 0,
    errors,
    routeIdsByDraftKey,
    routeUpdatedAtByDraftKey: synced.routeUpdatedAtByDraftKey,
    streamUpdatedAt,
    dataProtectionPersisted: protection.persisted,
    persistedObjects: [...new Set(persistedObjects)],
    notPersistedObjects: [...new Set(notPersistedObjects)],
  }
}

function dataProtectionIntentKey(state: WizardState | null): string {
  return JSON.stringify(state?.dataProtection.intents ?? [])
}

/** Changed protection rows, shared or of one Route, that could not be stored as a rule (BFS F-2910). */
function unusableProtectionRows(state: WizardState, confirmed: WizardState | null): string[] {
  const errors: string[] = []
  if (confirmed == null || dataProtectionIntentKey(state) !== dataProtectionIntentKey(confirmed)) {
    const shared = unusableProtectionRowsError(state.dataProtection.intents)
    if (shared) errors.push(`data-protection: ${shared}`)
  }
  for (const draft of state.destinations.routeDrafts) {
    if (draft.inherit?.protection !== false) continue
    const intents = draft.overrides?.protection?.intents ?? []
    const before = confirmed?.destinations.routeDrafts.find((saved) => saved.key === draft.key)
    if (before && JSON.stringify(before.overrides?.protection?.intents ?? []) === JSON.stringify(intents)) continue
    const own = unusableProtectionRowsError(intents)
    if (own) errors.push(`Route protection: ${own}`)
  }
  return errors
}

/** Path errors for a Data Protection create that would run in this save (empty when nothing to create). */
async function precheckEditDataProtectionPaths(state: WizardState, confirmed: WizardState | null): Promise<string[]> {
  if (state.dataProtection.intents.length === 0) return []
  if (confirmed != null && dataProtectionIntentKey(state) === dataProtectionIntentKey(confirmed)) return []
  // Clear / replace are rejected later with their own message; only a first-time create is checked here.
  if (confirmed != null && confirmed.dataProtection.intents.length > 0) return []
  try {
    return await precheckWizardProtectionPaths(state)
  } catch {
    return []
  }
}

/**
 * Edit-mode Data Protection must not blindly create rules.
 * Unchanged intent is skipped. A first-time create refuses when the Stream already has rules;
 * a change or clear of saved intents is an owned replace (see persistEditDataProtection).
 */
async function existingDataProtectionBlocksCreate(streamId: number): Promise<string | null> {
  let policy: Awaited<ReturnType<typeof fetchStreamPolicyRules>>
  let classification: Awaited<ReturnType<typeof fetchStreamClassificationRules>>
  let protection: Awaited<ReturnType<typeof fetchStreamProtectionRules>>
  let governance: Awaited<ReturnType<typeof fetchStreamGovernance>>
  try {
    ;[policy, classification, protection, governance] = await Promise.all([
      fetchStreamPolicyRules(streamId),
      fetchStreamClassificationRules(streamId),
      fetchStreamProtectionRules(streamId),
      fetchStreamGovernance(streamId),
    ])
  } catch {
    return 'data-protection: existing Data Protection state could not be read, so no rules were created.'
  }
  if (!policy || !classification || !protection || !governance) {
    return 'data-protection: existing Data Protection state could not be read, so no rules were created.'
  }
  if (
    policy.rules.length > 0 ||
    classification.rules.length > 0 ||
    protection.rules.length > 0 ||
    governance.rules.length > 0
  ) {
    return (
      `data-protection: existing rules are already present (policy ${policy.rules.length}, classification ` +
      `${classification.rules.length}, field protection ${protection.rules.length}, governance ${governance.rules.length}) ` +
      'and cannot be claimed by this draft. No rules were created or deleted. ' +
      'Use "Discard Data Protection changes" to keep the saved rules and save the rest of this draft, or review the existing rules under Governance.'
    )
  }
  return null
}

/**
 * Every Data Protection failure carries the "data-protection:" prefix, which is how the Edit
 * page knows to offer "Discard Data Protection changes". Path-check errors are prefixed by the
 * field path instead, so without this the page named a control it did not show (BFS F-202).
 */
function dataProtectionErrors(errors: readonly string[]): string {
  return errors
    .map((error) => (/^\s*data-protection\b/i.test(error) ? error : `data-protection: ${error}`))
    .join(' · ')
}

/** Field paths of saved Data Protection intents that the draft no longer has. */
export function removedDataProtectionFieldPaths(
  confirmed: WizardState | null,
  state: WizardState,
): string[] {
  if (confirmed == null) return []
  const normalize = (path: string) => normalizeWizardDetectedField(path) || path.trim()
  const kept = new Set(state.dataProtection.intents.map((intent) => normalize(intent.detectedField)))
  const removed = new Set<string>()
  for (const intent of confirmed.dataProtection.intents) {
    const path = normalize(intent.detectedField)
    if (path && !kept.has(path)) removed.add(path)
  }
  return [...removed]
}

/**
 * Route overrides shown in this editor that the operator removed or moved to another Route.
 * A removed Classification floor has an empty field path (BFS F-1907).
 */
export function removedDataProtectionRouteOverrides(
  confirmed: WizardState | null,
  state: WizardState,
): Array<{ routeDraftKey: string; fieldPath: string }> {
  if (confirmed == null) return []
  const identity = (o: { routeDraftKey: string; fieldPath: string }) =>
    `${o.routeDraftKey}:${normalizeWizardDetectedField(o.fieldPath) || o.fieldPath.trim()}`
  const kept = new Set(state.dataProtection.routeOverrides.filter((o) => o.enabled).map(identity))
  const keptFloors = new Set(
    state.dataProtection.routeClassificationOverrides.filter((o) => o.enabled).map((o) => o.routeDraftKey),
  )
  return [
    ...confirmed.dataProtection.routeOverrides
      .filter((o) => o.enabled && !kept.has(identity(o)))
      .map(({ routeDraftKey, fieldPath }) => ({ routeDraftKey, fieldPath })),
    ...confirmed.dataProtection.routeClassificationOverrides
      .filter((o) => o.enabled && !keptFloors.has(o.routeDraftKey))
      .map(({ routeDraftKey }) => ({ routeDraftKey, fieldPath: '' })),
  ]
}

async function preflightEditDataProtection(
  state: WizardState,
  confirmed: WizardState | null,
): Promise<string | null> {
  if (confirmed != null && dataProtectionIntentKey(state) === dataProtectionIntentKey(confirmed)) return null
  if (state.dataProtection.intents.length === 0) return null
  const resolution = await resolveWizardProtectionIntents(state, confirmed)
  if (resolution.errors.length === 0) return null
  return (
    dataProtectionErrors(resolution.errors) +
    ' Nothing in Data Protection was saved, route protection included. Use "Discard Data Protection changes" to keep the saved rules and save the rest of this draft.'
  )
}

async function persistEditDataProtection(
  streamId: number,
  state: WizardState,
  confirmed: WizardState | null,
): Promise<{ error: string | null; persisted: boolean }> {
  const currentKey = dataProtectionIntentKey(state)
  const confirmedKey = dataProtectionIntentKey(confirmed)
  if (confirmed != null && currentKey === confirmedKey) return { error: null, persisted: false }
  // A change or clear of saved intents replaces the rules the wizard wrote, in one server
  // transaction. The server refuses (and changes nothing) when the Stream has rules the
  // wizard did not write (BFS F-003).
  const hadSavedIntents = confirmed != null && confirmed.dataProtection.intents.length > 0
  if (hadSavedIntents) {
    const replaced = await persistWizardDataProtectionIntents(streamId, state, { replaceExisting: true, saved: confirmed })
    if (!replaced.saved) {
      return {
        error:
          (dataProtectionErrors(replaced.errors) || 'data-protection: save failed.') +
          ' The saved Data Protection rules were left as they are; a changed Schema Drift Policy was saved. Use "Discard Data Protection changes" to keep them and save the rest of this draft.',
        persisted: false,
      }
    }
    return { error: null, persisted: true }
  }
  if (state.dataProtection.intents.length === 0) return { error: null, persisted: false }
  const blocked = await existingDataProtectionBlocksCreate(streamId)
  if (blocked) return { error: blocked, persisted: false }
  const protectionResult = await persistWizardDataProtectionIntents(streamId, state)
  if (!protectionResult.saved) {
    return { error: dataProtectionErrors(protectionResult.errors) || 'data-protection: save failed.', persisted: false }
  }
  return { error: null, persisted: true }
}
