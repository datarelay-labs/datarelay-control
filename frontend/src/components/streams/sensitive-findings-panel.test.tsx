import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { SensitiveFindingsPanel } from './sensitive-findings-panel'

const createProtectionRule = vi.hoisted(() => vi.fn())
const resolveSensitiveFinding = vi.hoisted(() => vi.fn())
const acknowledgeSensitiveFinding = vi.hoisted(() => vi.fn())

vi.mock('../../api/gdcProtection', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/gdcProtection')>()),
  createProtectionRule,
  resolveSensitiveFinding,
}))
vi.mock('../../api/gdcSensitiveFindings', () => ({
  acknowledgeSensitiveFinding,
  fetchStreamSensitiveFindingsSummary: vi.fn().mockResolvedValue(null),
  fetchStreamSensitiveFindings: vi.fn(async (_id: number, status: string) => ({
    findings:
      status === 'acknowledged'
        ? [{ id: 4, field_path: '$.dob', sensitivity_class: 'pii', status: 'acknowledged', finding_json: {} }]
        : status === 'all'
          ? [
              { id: 4, field_path: '$.dob', sensitivity_class: 'pii', status: 'acknowledged', resolution: null },
              { id: 5, field_path: '$.phone', sensitivity_class: 'pii', status: 'resolved', resolution: 'false_positive' },
              { id: 6, field_path: '$.email', sensitivity_class: 'pii', status: 'resolved', resolution: 'protection_applied' },
            ]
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

describe('SensitiveFindingsPanel false positive (BFS F-2763)', () => {
  beforeEach(() => {
    resolveSensitiveFinding.mockReset().mockResolvedValue({ id: 4, status: 'resolved' })
    acknowledgeSensitiveFinding.mockReset().mockResolvedValue({ id: 5, status: 'acknowledged' })
  })

  it('says that the value will be delivered as received and asks first', async () => {
    const user = userEvent.setup()
    render(<SensitiveFindingsPanel streamId={2} canOperate />)
    await user.click(await screen.findByRole('button', { name: 'False positive' }))
    const dialog = screen.getByTestId('false-positive-dialog')
    expect(dialog).toHaveTextContent('$.dob')
    expect(dialog).toHaveTextContent('The value will be delivered as received')
    expect(resolveSensitiveFinding).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Mark as false positive' }))
    expect(resolveSensitiveFinding).toHaveBeenCalledWith(2, 4, 'false_positive')
  })

  it('lists false positives and takes one back', async () => {
    const user = userEvent.setup()
    render(<SensitiveFindingsPanel streamId={2} canOperate />)
    const list = await screen.findByTestId('sensitive-false-positives')
    expect(list).toHaveTextContent('$.phone')
    expect(list).not.toHaveTextContent('$.email')
    await user.click(screen.getByRole('button', { name: 'Undo false positive for $.phone' }))
    expect(acknowledgeSensitiveFinding).toHaveBeenCalledWith(2, 5)
    expect(await screen.findByText(/\$\.phone is treated as sensitive again/)).toBeInTheDocument()
  })
})
