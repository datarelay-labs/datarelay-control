import { type ClassificationLevel } from '../../../api/gdcClassification'
import { type PolicyActionType } from '../../../api/gdcPolicy'
import {
  replaceWizardDataProtectionRules,
  type ProtectionMode,
  wizardProtectionActionToMode,
} from '../../../api/gdcProtection'
import { inferWizardSensitivityClass } from './wizard-data-protection-fields'
import {
  buildProtectionPathAliasMap,
  buildWizardEnrichedEventForProtection,
  collectWizardProtectionFieldCandidatesSync,
  collectWizardSamplePaths,
  normalizeProtectionJsonPath,
  resolveProtectionFieldPathWithFallbacks,
  savedProtectionPathIsStillValid,
} from './wizard-data-protection-path-resolve'
import {
  wizardDataProtectionIntentReady,
  type WizardDataProtectionIntent,
  type WizardDataProtectionState,
  type WizardDeliveryBehavior,
  type WizardProtectionAction,
  type WizardSensitivityClass,
  type WizardState,
} from './wizard-state'
import { formatApiErrorMessage } from '../../../lib/api-error-message'

export type DataProtectionPersistResult = {
  policyRulesCreated: number
  classificationRulesCreated: number
  protectionRulesCreated: number
  enforcementIncomplete: boolean
  saved: boolean
  errors: string[]
  warnings: string[]
}

type AggregatedClassIntent = {
  sensitivityClass: WizardSensitivityClass
  deliveryBehavior: WizardDeliveryBehavior
  classificationLevel: ClassificationLevel | null
  needsFieldProtection: boolean
  fieldPaths: string[]
}

const DELIVERY_STRENGTH: Record<WizardDeliveryBehavior, number> = {
  continue: 0,
  quarantine: 1,
  block: 2,
}

const CLASSIFICATION_STRENGTH: Record<ClassificationLevel, number> = {
  PUBLIC: 0,
  INTERNAL: 1,
  CONFIDENTIAL: 2,
  RESTRICTED: 3,
}

export function protectionActionNeedsFieldRule(action: WizardProtectionAction): boolean {
  return action !== 'audit'
}

/**
 * Level of the classification rule that goes with a protection rule. Every action keeps it, Audit
 * only included, so the policy matches and records an audit decision (BFS F-303). A secret stays
 * Restricted as it is without a rule: protecting it must not lower the event's level (BFS F-2738).
 */
function classificationLevelForClass(sensitivityClass: WizardSensitivityClass): ClassificationLevel {
  return sensitivityClass === 'secret' ? 'RESTRICTED' : 'CONFIDENTIAL'
}

function aggregateIntents(intents: WizardDataProtectionIntent[]): AggregatedClassIntent[] {
  const byClass = new Map<WizardSensitivityClass, AggregatedClassIntent>()

  for (const intent of intents) {
    if (!wizardDataProtectionIntentReady(intent)) continue
    const fieldPath = intent.detectedField.trim()
    const sensitivityClass = inferWizardSensitivityClass(fieldPath)
    const existing = byClass.get(sensitivityClass)
    const classificationLevel = classificationLevelForClass(sensitivityClass)
    const needsFieldProtection = protectionActionNeedsFieldRule(intent.protectionAction)

    if (!existing) {
      byClass.set(sensitivityClass, {
        sensitivityClass,
        deliveryBehavior: intent.deliveryBehavior,
        classificationLevel,
        needsFieldProtection,
        fieldPaths: [fieldPath],
      })
      continue
    }

    if (DELIVERY_STRENGTH[intent.deliveryBehavior] > DELIVERY_STRENGTH[existing.deliveryBehavior]) {
      existing.deliveryBehavior = intent.deliveryBehavior
    }
    if (classificationLevel) {
      if (
        !existing.classificationLevel ||
        CLASSIFICATION_STRENGTH[classificationLevel] > CLASSIFICATION_STRENGTH[existing.classificationLevel]
      ) {
        existing.classificationLevel = classificationLevel
      }
    }
    existing.needsFieldProtection = existing.needsFieldProtection || needsFieldProtection
    existing.fieldPaths.push(fieldPath)
  }

  return [...byClass.values()]
}

function policyRuleName(sensitivityClass: WizardSensitivityClass): string {
  switch (sensitivityClass) {
    case 'secret':
      return 'Wizard: secret delivery'
    case 'security_metadata':
      return 'Wizard: security metadata delivery'
    default:
      return 'Wizard: personal data delivery'
  }
}

/**
 * One audit rule per sensitivity class, plus one holding rule for each field whose own Delivery
 * Behavior is Quarantine. A holding rule names its field, so an event that only contains another
 * field of the same class is still delivered (BFS F-1802). Block needs no rule here: the governance
 * rule of the field drops the events, and a holding rule would keep them for release (F-2828).
 */
export function buildDeliveryPolicyRules(
  intents: readonly WizardDataProtectionIntent[],
  resolved: readonly ResolvedProtectionIntent[],
): { name: string; enabled: boolean; condition_json: { sensitivity_class: string; field_paths?: string[] }; action_type: PolicyActionType }[] {
  const resolvedPathByField = new Map(resolved.map((item) => [item.intent.detectedField.trim(), item.resolvedPath]))
  const ready = intents.filter(wizardDataProtectionIntentReady)
  const classes = [...new Set(ready.map((intent) => inferWizardSensitivityClass(intent.detectedField.trim())))]
  const audit = classes.map((sensitivityClass) => ({
    name: policyRuleName(sensitivityClass),
    enabled: true,
    condition_json: { sensitivity_class: sensitivityClass },
    action_type: 'audit_only' as PolicyActionType,
  }))
  const holding = ready
    .filter((intent) => intent.deliveryBehavior === 'quarantine')
    .map((intent) => {
      const field = intent.detectedField.trim()
      const sensitivityClass = inferWizardSensitivityClass(field)
      return {
        name: `${policyRuleName(sensitivityClass)} (${field})`.slice(0, 128),
        enabled: true,
        condition_json: {
          sensitivity_class: sensitivityClass,
          field_paths: [...new Set([field, resolvedPathByField.get(field) ?? field])],
        },
        action_type: 'quarantine' as PolicyActionType,
      }
    })
  return [...audit, ...holding]
}

function classificationRuleName(sensitivityClass: WizardSensitivityClass): string {
  switch (sensitivityClass) {
    case 'secret':
      return 'Wizard: secret classification'
    case 'security_metadata':
      return 'Wizard: security metadata classification'
    default:
      return 'Wizard: personal data classification'
  }
}

export function buildDataProtectionPersistPreview(state: WizardDataProtectionState): {
  aggregated: AggregatedClassIntent[]
  enforcementIncomplete: boolean
  warnings: string[]
} {
  const validIntents = state.intents.filter(wizardDataProtectionIntentReady)
  const aggregated = aggregateIntents(validIntents)
  return { aggregated, enforcementIncomplete: false, warnings: [] }
}

export type ResolvedProtectionIntent = {
  intent: WizardDataProtectionIntent
  resolvedPath: string
  sensitivityClass: WizardSensitivityClass
  protectionMode: ProtectionMode
}

export async function resolveWizardProtectionIntents(
  state: WizardState,
  saved?: WizardState | null,
): Promise<{ resolved: ResolvedProtectionIntent[]; errors: string[]; warnings: string[] }> {
  const validIntents = state.dataProtection.intents.filter(wizardDataProtectionIntentReady)
  const fieldIntents = validIntents.filter((intent) => protectionActionNeedsFieldRule(intent.protectionAction))
  if (fieldIntents.length === 0) {
    return { resolved: [], errors: [], warnings: [] }
  }

  const enriched = await buildWizardEnrichedEventForProtection(state)
  const warnings = enriched.error ? [enriched.error] : []
  const aliasMap = buildProtectionPathAliasMap(state)
  const fallbackPathSets = [collectWizardProtectionFieldCandidatesSync(state), collectWizardSamplePaths(state)]
  const errors: string[] = []
  const resolved: ResolvedProtectionIntent[] = []

  const sampleLoaded = collectWizardSamplePaths(state).length > 0
  const samplePaths = new Set([enriched.paths, ...fallbackPathSets].flat().map(normalizeProtectionJsonPath))
  for (const intent of fieldIntents) {
    const kept = normalizeProtectionJsonPath(intent.detectedField)
    const alias = aliasMap.get(kept)
    // Checked before the lookup by last name segment: a saved rule on an optional field must neither be
    // refused as ambiguous nor move to another field that ends in the same name (BFS F-2829).
    const missingInSample = sampleLoaded && !samplePaths.has(kept) && !(alias != null && samplePaths.has(alias))
    let result: ReturnType<typeof resolveProtectionFieldPathWithFallbacks>
    if (missingInSample && savedProtectionPathIsStillValid(intent.detectedField, state, saved)) {
      warnings.push(`${kept} is not in the loaded sample. Its saved protection rule was kept.`)
      result = { ok: true, resolvedPath: kept }
    } else {
      result = resolveProtectionFieldPathWithFallbacks(
        intent.detectedField,
        enriched.paths,
        fallbackPathSets,
        aliasMap,
      )
    }
    if (result.ok) {
      resolved.push({
        intent,
        resolvedPath: result.resolvedPath,
        sensitivityClass: inferWizardSensitivityClass(result.resolvedPath),
        protectionMode: wizardProtectionActionToMode(
          intent.protectionAction as 'mask_partial' | 'mask_full' | 'tokenize' | 'hash' | 'drop_field',
        ),
      })
    } else {
      let message = (result as { ok: false; error: string }).error
      if (!message.startsWith('Ambiguous') && !sampleLoaded) {
        // Without a loaded sample the path cannot be checked; it is not missing (BFS F-503).
        message = `Protection path ${intent.detectedField} cannot be checked because no sample event is loaded. Load a sample event in Sample & Record Selection so the path can be verified.`
      }
      errors.push(`${intent.detectedField}: ${message}`)
    }
  }

  return { resolved, errors, warnings }
}

/**
 * Rows with text that is not a `$.` path. They are not rules, so a save must refuse them instead of
 * leaving them out and reporting success (BFS F-2910). Rows without any text are unfinished and ignored.
 */
export function unusableProtectionRowsError(intents: readonly WizardDataProtectionIntent[]): string | null {
  const fields = intents
    .map((intent) => intent.detectedField.trim())
    .filter((field, index) => field.length > 0 && !wizardDataProtectionIntentReady(intents[index]))
  if (fields.length === 0) return null
  return `These protection rows were not saved because a field path must start with "$.", for example $.${fields[0]}: ${fields.join(', ')}. Fix or remove them and save again.`
}

export function wizardProtectionSkipWarning(fieldPath: string): string {
  return `${fieldPath} already has a runtime protection rule. Wizard rule was skipped.`
}

export async function persistWizardDataProtectionIntents(
  streamId: number,
  state: WizardState,
  options: { replaceExisting?: boolean; saved?: WizardState | null } = {},
): Promise<DataProtectionPersistResult> {
  const validIntents = state.dataProtection.intents.filter(wizardDataProtectionIntentReady)
  const result: DataProtectionPersistResult = {
    policyRulesCreated: 0,
    classificationRulesCreated: 0,
    protectionRulesCreated: 0,
    enforcementIncomplete: false,
    saved: false,
    errors: [],
    warnings: [],
  }
  const unusable = unusableProtectionRowsError(state.dataProtection.intents)
  if (unusable) {
    result.errors.push(unusable)
    return result
  }
  // A first save with nothing to protect writes nothing. A replace (Edit Stream) always
  // reaches the server, so an empty intent clears the rules the wizard wrote earlier.
  if (validIntents.length === 0 && !options.replaceExisting) {
    result.saved = true
    return result
  }

  const preview = buildDataProtectionPersistPreview(state.dataProtection)
  const pathResolution =
    validIntents.length > 0 ? await resolveWizardProtectionIntents(state, options.saved) : { resolved: [], errors: [], warnings: [] }
  result.errors.push(...pathResolution.errors)
  result.warnings.push(...preview.warnings, ...pathResolution.warnings)

  // Atomic: when any rule cannot be resolved, send nothing (F-149/F-150).
  if (pathResolution.errors.length > 0) {
    return result
  }

  // One server transaction replaces the field protection, policy and classification rules
  // the wizard owns, so a failure leaves the saved rules exactly as they were (BFS F-003).
  try {
    const response = await replaceWizardDataProtectionRules(streamId, {
      protection_rules: pathResolution.resolved.map((item) => ({
        field_path: item.resolvedPath,
        sensitivity_class: item.sensitivityClass,
        protection_mode: item.protectionMode,
        enabled: true,
      })),
      policy_rules: buildDeliveryPolicyRules(validIntents, pathResolution.resolved),
      classification_rules: preview.aggregated
        .filter((group) => group.classificationLevel != null)
        .map((group) => ({
          name: classificationRuleName(group.sensitivityClass),
          enabled: true,
          condition_json: { sensitivity_class: group.sensitivityClass },
          classification_level: group.classificationLevel as ClassificationLevel,
        })),
    })
    result.protectionRulesCreated = response.created?.protection ?? 0
    result.policyRulesCreated = response.created?.policy ?? 0
    result.classificationRulesCreated = response.created?.classification ?? 0
    for (const skip of response.skipped ?? []) {
      result.warnings.push(skip.reason || wizardProtectionSkipWarning(skip.field_path))
    }
  } catch (err) {
    result.errors.push(`data-protection: ${formatApiErrorMessage(err)}`)
    return result
  }

  result.saved = result.errors.length === 0
  return result
}
