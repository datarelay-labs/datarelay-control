import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { SensitiveFindingsPanel } from './sensitive-findings-panel'

const createProtectionRule = vi.hoisted(() => vi.fn())

vi.mock('../../api/gdcProtection', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/gdcProtection')>()),
  createProtectionRule,
}))
vi.mock('../../api/gdcSensitiveFindings', () => ({
  acknowledgeSensitiveFinding: vi.fn(),
  fetchStreamSensitiveFindingsSummary: vi.fn().mockResolvedValue(null),
  fetchStreamSensitiveFindings: vi.fn(async (_id: number, status: string) => ({
    findings:
      status === 'acknowledged'
        ? [{ id: 4, field_path: '$.dob', sensitivity_class: 'pii', status: 'acknowledged', finding_json: {} }]
        : [],
  })),
}))

async function applyProtection() {
  const user = userEvent.setup()
  render(<SensitiveFindingsPanel streamId={2} canOperate />)
  await user.click(await screen.findByRole('button', { name: 'Apply protection' }))
  await user.click(screen.getByRole('button', { name: 'Confirm' }))
  return screen.findByText(/Protection rule saved; finding resolved/)
}

describe('SensitiveFindingsPanel apply protection (BFS F-2401)', () => {
  beforeEach(() => createProtectionRule.mockReset())

  it('names the Routes whose own Protection settings do not include the field', async () => {
    createProtectionRule.mockResolvedValue({
      rule: { id: 1, protection_mode: 'full_mask' },
      unprotected_routes: [{ route_id: 6, name: 'Route #6' }, { route_id: 7, name: 'SIEM' }],
    })
    const message = await applyProtection()
    expect(message).toHaveTextContent('Not protected on: Route #6, SIEM.')
    expect(message).toHaveTextContent('Edit Stream > Route Processing')
  })

  it('says nothing about Routes when every Route protects the field', async () => {
    createProtectionRule.mockResolvedValue({ rule: { id: 1, protection_mode: 'full_mask' }, unprotected_routes: [] })
    expect(await applyProtection()).not.toHaveTextContent('Not protected on')
  })
})
