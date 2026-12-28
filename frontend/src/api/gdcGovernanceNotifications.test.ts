import { afterEach, describe, expect, it, vi } from 'vitest'
import { testGovernanceNotification, updateGovernanceNotificationConfig } from './gdcGovernanceNotifications'

describe('governance notification writes', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('reports a refused save instead of an empty answer (BFS F-1414)', async () => {
    const refusal = { detail: { error_code: 'WEBHOOK_URL_INVALID', message: 'Webhook URL must use https.' } }
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify(refusal), { status: 422, headers: { 'Content-Type': 'application/json' } })),
    )
    await expect(updateGovernanceNotificationConfig({ webhook_url: 'ftp://x' })).rejects.toThrow(/Webhook URL must use https/)
    await expect(testGovernanceNotification('webhook')).rejects.toThrow()
  })
})
