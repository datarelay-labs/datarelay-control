import { ChevronDown } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { routeRateLimitError } from '../../../lib/route-rate-limit'
import { cn } from '../../../lib/utils'
import type { DestinationListItem } from '../../../api/gdcDestinations'
import { StepDataProtection } from '../wizard/step-data-protection'
import { StepMappingCombined } from '../wizard/step-mapping-combined'
import type { WizardEnrichmentRule } from '../wizard/enrichment-rules-model'
import { RouteClassificationOverridesSection } from '../wizard/route-classification-overrides-section'
import { failurePolicyBehaviorLabel, formatWizardRateLimitDraft } from '../wizard/wizard-delivery-helpers'
import {
  buildRouteProtectionOverrideFromGlobal,
  buildRouteTransformOverrideFromGlobal,
  computeWizardRouteProcessingStatuses,
  newWizardRouteClassificationOverrideKey,
  type WizardDataProtectionState,
  type WizardDestinationsState,
  type WizardMappingRow,
  type WizardRouteDraft,
  type WizardState,
} from '../wizard/wizard-state'
import {
  ROUTE_PROCESSING_CONCERN_LABEL,
  ROUTE_PROCESSING_COPY,
  routeDraftUsesSharedProcessing,
  type RouteProcessingConcernKey,
} from './route-processing-labels'
import { RouteProcessingModeSelector, type RouteProcessingMode } from './route-processing-mode-selector'
import { RouteProcessingDetailHeader } from './route-processing-detail-header'

const inputCls =
  'h-8 w-full rounded-md border border-slate-200/90 bg-white px-2 text-[12px] text-slate-900 dark:border-gdc-border dark:bg-gdc-card dark:text-slate-100'

type DetailTab = 'transform' | 'data_protection' | 'delivery'

const TABS: ReadonlyArray<{ key: DetailTab; label: string }> = [
  { key: 'transform', label: 'Transform' },
  { key: 'data_protection', label: 'Data Protection' },
  { key: 'delivery', label: 'Delivery' },
]

function patchRouteDraft(
  drafts: WizardRouteDraft[],
  key: string,
  patch: Partial<WizardRouteDraft>,
): WizardRouteDraft[] {
  return drafts.map((draft) => (draft.key === key ? { ...draft, ...patch } : draft))
}

function buildRouteScopedState(global: WizardState, draft: WizardRouteDraft): WizardState {
  const override = draft.overrides?.transform
  if (!override) return global
  return {
    ...global,
    mapping: override.mapping,
    mappingMode: override.mappingMode,
    fullEventJsonataExpression: override.fullEventJsonataExpression,
    fullEventRegexConfigJson: override.fullEventRegexConfigJson,
    transformRules: override.transformRules,
    enrichment: override.enrichment,
    enrichmentEnabled: override.enrichmentEnabled ?? global.enrichmentEnabled,
    enrichmentOverridePolicy:
      override.enrichmentOverridePolicy ?? global.enrichmentOverridePolicy,
    enrichmentPassthrough:
      override.enrichmentAdvancedPassthrough ?? global.enrichmentPassthrough,
    mappingRawPayloadMode: override.rawPayloadMode ?? global.mappingRawPayloadMode,
    unmappedFieldsPolicy: override.unmappedFieldsPolicy,
  }
}

function buildRouteProtectionState(global: WizardState, draft: WizardRouteDraft): WizardState {
  const override = draft.overrides?.protection
  if (!override) return global
  return {
    ...global,
    dataProtection: {
      ...global.dataProtection,
      intents: override.intents,
      unknownNormalFieldPolicy: override.unknownNormalFieldPolicy,
      unknownSensitiveFieldPolicy: override.unknownSensitiveFieldPolicy,
      routeOverrides: global.dataProtection.routeOverrides.filter((o) => o.routeDraftKey === draft.key),
    },
  }
}


/** Destination types whose runtime paces each event by the Route EPS/Burst (BFS F-702). */
const EVENT_RATE_PACED_DESTINATION_TYPES = new Set(['SYSLOG_UDP', 'SYSLOG_TCP'])

export function WizardRouteProcessingDetailPanel({
  state,
  draft,
  destination,
  onChangeDataProtection,
  onChangeDestinations,
  showOutputAside = true,
  deployStatus,
  deployStatusLabel,
}: {
  state: WizardState
  draft: WizardRouteDraft
  destination: DestinationListItem | undefined
  onChangeMapping: (rows: WizardMappingRow[]) => void
  onChangeMappingMode: (mode: WizardState['mappingMode']) => void
  onChangeFullEventJsonata: (expression: string) => void
  onChangeFullEventRegexConfigJson: (json: string) => void
  onChangeEnrichment: (rules: WizardEnrichmentRule[]) => void
  onChangeUnmappedFieldsPolicy?: (policy: WizardState['unmappedFieldsPolicy']) => void
  onChangeDataProtection: (patch: Partial<WizardDataProtectionState>) => void
  onChangeDestinations: (patch: Partial<WizardDestinationsState>) => void
  dataProtectionDrawerOpen?: boolean
  onDataProtectionDrawerOpenChange?: (open: boolean) => void
  showOutputAside?: boolean
  deployStatus?: 'ready' | 'warning' | 'error'
  deployStatusLabel?: string
}) {
  const [tab, setTab] = useState<DetailTab>('transform')
  const routeLabel = destination?.name?.trim() || `Destination #${draft.destinationId}`
  const destinationMissing = !draft.destinationId || draft.destinationId <= 0 || !destination

  const patchRoute = (patch: Partial<WizardRouteDraft>) => {
    onChangeDestinations({
      routeDrafts: patchRouteDraft(state.destinations.routeDrafts, draft.key, patch),
    })
  }

  // "Override for this Route" only reveals the per-section override toggles; each concern is
  // overridden independently. Keyed by route so the choice does not leak to another Route.
  const [overrideRequestedKey, setOverrideRequestedKey] = useState<string | null>(null)
  // A Classification floor is stored without Route rules, so `inherit` alone does not show it.
  const routeFloors = state.dataProtection.routeClassificationOverrides.filter((o) => o.routeDraftKey === draft.key)
  const isOverridden = (concern: RouteProcessingConcernKey) =>
    draft.inherit[concern] === false || (concern === 'classification' && routeFloors.length > 0)
  const usesShared =
    routeDraftUsesSharedProcessing(draft) && routeFloors.length === 0 && overrideRequestedKey !== draft.key
  const routeMode: RouteProcessingMode = usesShared ? 'shared' : 'override'

  const patchRouteFloors = (floors: WizardDataProtectionState['routeClassificationOverrides']) => {
    onChangeDataProtection({
      routeClassificationOverrides: [
        ...state.dataProtection.routeClassificationOverrides.filter((o) => o.routeDraftKey !== draft.key),
        ...floors,
      ],
    })
    // Without a floor nothing is left of an override that has no Route rules.
    if (floors.length === 0 && draft.inherit.protection !== false && draft.inherit.classification === false) {
      patchRoute({ inherit: { ...draft.inherit, classification: draft.governanceLoad?.classification !== 'hydrated' } })
    }
  }

  const patchRouteMode = (mode: RouteProcessingMode) => {
    if (mode === 'shared') {
      setOverrideRequestedKey(null)
      if (routeFloors.length > 0) patchRouteFloors([])
      patchRoute({
        inherit: { transform: true, protection: true, classification: true, policy: true },
      })
      return
    }
    setOverrideRequestedKey(draft.key)
  }

  const setConcernOverride = (concern: RouteProcessingConcernKey, override: boolean) => {
    const inherit = { ...draft.inherit, [concern]: !override }
    if (!override) {
      setOverrideRequestedKey(draft.key) // stay in this mode until the operator picks the shared one
      if (concern === 'classification' && routeFloors.length > 0) patchRouteFloors([])
      patchRoute({ inherit })
      return
    }
    const nextOverrides = { ...draft.overrides }
    if (concern === 'transform' && !nextOverrides.transform) {
      nextOverrides.transform = buildRouteTransformOverrideFromGlobal(state)
    }
    // With shared Protection the Classification override is a floor for this Route.
    if (concern === 'classification' && draft.inherit.protection !== false && routeFloors.length === 0) {
      patchRouteFloors([
        {
          key: newWizardRouteClassificationOverrideKey(),
          routeDraftKey: draft.key,
          classificationLevel: 'CONFIDENTIAL',
          enabled: true,
        },
      ])
    }
    if (concern === 'protection' && !nextOverrides.protection) {
      nextOverrides.protection = buildRouteProtectionOverrideFromGlobal(state.dataProtection, draft.key)
    }
    if (concern === 'policy' && !nextOverrides.policy) nextOverrides.policy = { deliveryBehavior: 'continue' }
    patchRoute({ inherit, overrides: nextOverrides })
  }

  useEffect(() => {
    if (usesShared && tab !== 'delivery') setTab('delivery')
    if (!usesShared && tab === 'delivery') setTab('transform')
  }, [usesShared]) // eslint-disable-line react-hooks/exhaustive-deps

  const visibleTabs = usesShared ? TABS.filter((item) => item.key === 'delivery') : TABS

  const overrideToggle = (concern: RouteProcessingConcernKey) => (
    <label
      className="flex items-center gap-2 text-[12px] font-medium text-slate-700 dark:text-slate-200"
      data-testid={`route-override-${concern}`}
    >
      <input
        type="checkbox"
        checked={isOverridden(concern)}
        onChange={(e) => setConcernOverride(concern, e.target.checked)}
        className="accent-violet-600"
        data-testid={`route-override-toggle-${concern}`}
      />
      Override {ROUTE_PROCESSING_CONCERN_LABEL[concern]} for this Route
    </label>
  )

  const inheritedNote = (concern: RouteProcessingConcernKey) => (
    <p className="text-[11px] text-slate-600 dark:text-gdc-muted" data-testid={`route-inherits-${concern}`}>
      Uses the shared {ROUTE_PROCESSING_CONCERN_LABEL[concern]}.
    </p>
  )

  const patchRouteTransform = (patch: Partial<WizardState>) => {
    const current = draft.overrides?.transform ?? buildRouteTransformOverrideFromGlobal(state)
    const next = {
      ...current,
      mapping: patch.mapping ?? current.mapping,
      mappingMode: patch.mappingMode ?? current.mappingMode,
      fullEventJsonataExpression: patch.fullEventJsonataExpression ?? current.fullEventJsonataExpression,
      fullEventRegexConfigJson: patch.fullEventRegexConfigJson ?? current.fullEventRegexConfigJson,
      transformRules: patch.transformRules ?? current.transformRules,
      enrichment: patch.enrichment ?? current.enrichment,
      enrichmentEnabled: patch.enrichmentEnabled ?? current.enrichmentEnabled,
      enrichmentOverridePolicy: patch.enrichmentOverridePolicy ?? current.enrichmentOverridePolicy,
      unmappedFieldsPolicy: patch.unmappedFieldsPolicy ?? current.unmappedFieldsPolicy,
    }
    patchRoute({ overrides: { ...draft.overrides, transform: next } })
  }

  const patchRouteProtection = (patch: Partial<WizardDataProtectionState>) => {
    const current = draft.overrides?.protection ?? buildRouteProtectionOverrideFromGlobal(state.dataProtection, draft.key)
    patchRoute({
      overrides: {
        ...draft.overrides,
        protection: {
          intents: patch.intents ?? current.intents,
          unknownNormalFieldPolicy: patch.unknownNormalFieldPolicy ?? current.unknownNormalFieldPolicy,
          unknownSensitiveFieldPolicy: patch.unknownSensitiveFieldPolicy ?? current.unknownSensitiveFieldPolicy,
        },
      },
    })
  }

  const routeTransformState = useMemo(() => buildRouteScopedState(state, draft), [draft, state])
  const routeProtectionState = useMemo(() => buildRouteProtectionState(state, draft), [draft, state])
  const processingStatuses = useMemo(
    () => computeWizardRouteProcessingStatuses(draft, state.dataProtection),
    [draft, state.dataProtection],
  )

  const epsVal = typeof draft.rateLimitJson.per_second === 'number' ? String(draft.rateLimitJson.per_second) : ''
  const burstVal = typeof draft.rateLimitJson.burst_size === 'number' ? String(draft.rateLimitJson.burst_size) : ''
  const rateLimitError = routeRateLimitError(draft.rateLimitJson)

  return (
    <section
      className="rounded-lg border border-slate-200/90 bg-white shadow-sm dark:border-gdc-border dark:bg-gdc-card"
      data-testid="route-processing-detail-panel"
    >
      <RouteProcessingDetailHeader
        routeLabel={routeLabel}
        destinationLabel={destination?.name}
        destinationMissing={destinationMissing}
        processingStatuses={processingStatuses}
        deployStatus={deployStatus}
        deployStatusLabel={deployStatusLabel}
      />

      <div className="space-y-3 border-b border-slate-100 px-3 py-3 dark:border-gdc-border">
        <RouteProcessingModeSelector mode={routeMode} onChange={patchRouteMode} />
        {usesShared ? (
          <p className="text-[11px] text-slate-600 dark:text-gdc-muted" data-testid="route-shared-mode-summary">
            {ROUTE_PROCESSING_COPY.routeUsesShared} {ROUTE_PROCESSING_COPY.routeUsesSharedHint}
            {processingStatuses.protection !== 'Inherited'
              ? ' The shared Data Protection step has Route overrides for this Route.'
              : ''}
          </p>
        ) : null}
      </div>

      <div className="flex flex-wrap gap-1 border-b border-slate-100 px-2 pt-2 dark:border-gdc-border" role="tablist">
        {visibleTabs.map((item) => (
          <button
            key={item.key}
            type="button"
            role="tab"
            aria-selected={tab === item.key}
            onClick={() => setTab(item.key)}
            className={cn(
              '-mb-px border-b-2 px-2.5 pb-2 text-[11px] font-semibold',
              tab === item.key
                ? 'border-violet-600 text-violet-700 dark:border-violet-400 dark:text-violet-300'
                : 'border-transparent text-slate-500 hover:text-slate-700 dark:text-gdc-muted',
            )}
            data-testid={`route-detail-tab-${item.key}`}
          >
            {item.label}
          </button>
        ))}
      </div>

      <div className="space-y-3 p-3">
        {!usesShared && tab === 'transform' ? (
          <div className="space-y-3" data-testid="route-detail-transform">
            {overrideToggle('transform')}
            {draft.inherit.transform !== false ? inheritedNote('transform') : (
            <StepMappingCombined
              state={routeTransformState}
              onChangeMapping={(rows) => patchRouteTransform({ mapping: rows })}
              onChangeMappingMode={(mode) => patchRouteTransform({ mappingMode: mode })}
              onChangeFullEventJsonata={(expr) => patchRouteTransform({ fullEventJsonataExpression: expr })}
              onChangeFullEventRegexConfigJson={(json) => patchRouteTransform({ fullEventRegexConfigJson: json })}
              onChangeTransformRules={(rules) => patchRouteTransform({ transformRules: rules })}
              onChangeEnrichment={(rules) => patchRouteTransform({ enrichment: rules })}
              onEnableEnrichment={() => patchRouteTransform({ enrichmentEnabled: true })}
              onChangeEnrichmentOverridePolicy={(policy) => patchRouteTransform({ enrichmentOverridePolicy: policy })}
              onChangeUnmappedFieldsPolicy={(policy) => patchRouteTransform({ unmappedFieldsPolicy: policy })}
              onChangeDataProtection={() => {}}
              showOutputAside={showOutputAside}
            />
            )}
          </div>
        ) : null}

        {!usesShared && tab === 'data_protection' ? (
          <div className="space-y-4" data-testid="route-detail-data-protection">
            {overrideToggle('protection')}
            {draft.inherit.protection !== false ? (
              inheritedNote('protection')
            ) : (
              <StepDataProtection
                state={routeProtectionState}
                onChange={(patch) => patchRouteProtection(patch)}
                sharedIntents={state.dataProtection.intents}
                showSchemaDriftPolicy={false}
              />
            )}
            {overrideToggle('classification')}
            {!isOverridden('classification') ? (
              inheritedNote('classification')
            ) : (
              <>
              {routeFloors.length === 0 && draft.inherit.protection !== false ? (
                <p className="text-[11px] text-amber-700 dark:text-amber-200" data-testid="route-classification-own-rules">
                  This Route has classification rules of its own from an earlier save. Turn the override off to follow
                  the Stream again.
                </p>
              ) : null}
              <RouteClassificationOverridesSection
                state={{ routeClassificationOverrides: routeFloors }}
                routeDrafts={[draft]}
                allRouteDrafts={state.destinations.routeDrafts}
                onChange={(patch) => patchRouteFloors(patch.routeClassificationOverrides ?? [])}
              />
              </>
            )}
            {overrideToggle('policy')}
            {draft.inherit.policy !== false ? inheritedNote('policy') : (
            <section
              className="rounded-xl border border-slate-200/90 bg-white p-4 shadow-sm dark:border-gdc-border dark:bg-gdc-card"
              data-testid="route-default-delivery-behavior-section"
            >
              <p className="text-[12px] font-semibold text-slate-900 dark:text-slate-100">Default Delivery Behavior</p>
              <p className="mt-0.5 text-[11px] text-slate-600 dark:text-gdc-muted">
                Route-level default when protection rules do not specify delivery behavior.
              </p>
              <label className="mt-3 grid max-w-xs gap-1 text-[11px]">
                <span className="font-semibold text-slate-700 dark:text-slate-200">Delivery behavior</span>
                <div className="relative">
                  <select
                    value={draft.overrides?.policy?.deliveryBehavior ?? 'continue'}
                    onChange={(e) =>
                      patchRoute({
                        overrides: {
                          ...draft.overrides,
                          policy: {
                            deliveryBehavior: e.target.value as WizardState['dataProtection']['intents'][0]['deliveryBehavior'],
                          },
                        },
                      })
                    }
                    className={cn(inputCls, 'appearance-none pr-8')}
                    data-testid="route-policy-delivery-behavior"
                  >
                    <option value="continue">Continue</option>
                    <option value="quarantine">Quarantine</option>
                    <option value="block">Block</option>
                  </select>
                  <ChevronDown className="pointer-events-none absolute right-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" aria-hidden />
                </div>
                <span className="text-[10px] text-slate-500 dark:text-gdc-muted">
                  Block stops the entire event from delivery. Remove (in protection) deletes fields only.
                </span>
              </label>
            </section>
            )}
          </div>
        ) : null}

        {tab === 'delivery' ? (
          <div className="space-y-3" data-testid="route-detail-delivery">
            <p className="text-[11px] text-slate-600 dark:text-gdc-muted">
              Delivery settings are always route-specific — no shared inheritance.
            </p>
            <label className="flex items-center gap-2 text-[12px] font-medium text-slate-700 dark:text-slate-200">
              <input
                type="checkbox"
                checked={draft.enabled}
                onChange={(e) => patchRoute({ enabled: e.target.checked })}
                className="accent-violet-600"
                data-testid={`route-processing-enabled-${draft.key}`}
              />
              Enabled
            </label>
            <div className="space-y-1">
              <label className="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-gdc-muted">Failure policy</label>
              <div className="relative max-w-md">
                <select
                  value={draft.failurePolicy}
                  onChange={(e) => patchRoute({ failurePolicy: e.target.value as WizardRouteDraft['failurePolicy'] })}
                  className={cn(inputCls, 'appearance-none pr-8')}
                  data-testid={`route-processing-failure-policy-${draft.key}`}
                >
                  <option value="LOG_AND_CONTINUE">LOG_AND_CONTINUE</option>
                  <option value="RETRY_AND_BACKOFF">RETRY_AND_BACKOFF</option>
                  <option value="PAUSE_STREAM_ON_FAILURE">PAUSE_STREAM_ON_FAILURE</option>
                  <option value="DISABLE_ROUTE_ON_FAILURE">DISABLE_ROUTE_ON_FAILURE</option>
                </select>
                <ChevronDown className="pointer-events-none absolute right-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" aria-hidden />
              </div>
              <p className="text-[10px] text-slate-500 dark:text-gdc-muted">{failurePolicyBehaviorLabel(draft.failurePolicy)}</p>
              {draft.failurePolicy === 'RETRY_AND_BACKOFF' ? (
                <p className="max-w-xl text-[11px] text-slate-600 dark:text-gdc-muted" data-testid={`route-processing-retry-note-${draft.key}`}>
                  Routes of a Stream deliver one after another. While this Route retries, the Routes behind it wait. If the retries
                  fail, the events are kept in Replay, and a Stream that polls its source reads the same events again until this Route
                  delivers.
                </p>
              ) : null}
            </div>
            <div className="space-y-2">
              <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-500 dark:text-gdc-muted">Rate limit</p>
              <p className="text-[11px] text-slate-600 dark:text-gdc-muted">{formatWizardRateLimitDraft(draft.rateLimitJson)}</p>
              {destination && !EVENT_RATE_PACED_DESTINATION_TYPES.has(String(destination.destination_type ?? '').toUpperCase()) ? (
                <p
                  className="text-[11px] text-amber-700 dark:text-amber-200"
                  data-testid={`route-processing-rate-not-enforced-${draft.key}`}
                >
                  The EPS and Burst values are saved, but only Syslog UDP and Syslog TCP routes are paced by them at runtime.
                </p>
              ) : null}
              <div className="grid gap-2 sm:grid-cols-2">
                <div className="space-y-1">
                  <label className="text-[10px] font-semibold text-slate-500 dark:text-gdc-muted">EPS (optional)</label>
                  <input
                    type="number"
                    min={0}
                    className={inputCls}
                    placeholder="Destination default"
                    value={epsVal}
                    onChange={(e) => {
                      const v = e.target.value
                      const next = { ...draft.rateLimitJson }
                      if (v === '') delete next.per_second
                      else next.per_second = Number(v)
                      // The Route editor keeps a switch beside the values: a limit entered here is on (F-2830).
                      if ('enabled' in next) next.enabled = v !== ''
                      patchRoute({ rateLimitJson: next })
                    }}
                    data-testid={`route-processing-eps-${draft.key}`}
                  />
                </div>
                <div className="space-y-1">
                  <label className="text-[10px] font-semibold text-slate-500 dark:text-gdc-muted">Burst (optional)</label>
                  <input
                    type="number"
                    min={0}
                    className={inputCls}
                    placeholder="Destination default"
                    value={burstVal}
                    onChange={(e) => {
                      const v = e.target.value
                      const next = { ...draft.rateLimitJson }
                      if (v === '') delete next.burst_size
                      else next.burst_size = Number(v)
                      if (v !== '' && next.enabled === false && typeof next.per_second === 'number') next.enabled = true
                      patchRoute({ rateLimitJson: next })
                    }}
                    data-testid={`route-processing-burst-${draft.key}`}
                  />
                </div>
              </div>
              {rateLimitError ? (
                <p role="alert" className="text-[11px] text-red-700 dark:text-red-300">
                  {rateLimitError}
                </p>
              ) : null}
            </div>
          </div>
        ) : null}
      </div>
    </section>
  )
}
