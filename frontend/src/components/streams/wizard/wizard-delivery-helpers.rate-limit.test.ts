import { describe, expect, it } from 'vitest'
import { formatWizardRateLimitDraft } from './wizard-delivery-helpers'

describe('formatWizardRateLimitDraft (F-2830)', () => {
  it('says that a saved limit is switched off', () => {
    expect(formatWizardRateLimitDraft({ enabled: false, per_second: 2, burst_size: 2 })).toMatch(/^Off\. 2 EPS is saved but not applied/)
    expect(formatWizardRateLimitDraft({ enabled: true, per_second: 2, burst_size: 2 })).toBe('2 EPS, Burst: 2')
  })
})
