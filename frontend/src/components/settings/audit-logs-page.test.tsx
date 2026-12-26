import { render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { setDisplayTimezoneCache } from '../../lib/display-timezone-cache'
import { listAuditLogs } from '../../api/gdcAudit'
import { AuditLogsPage } from './audit-logs-page'

vi.mock('../../api/gdcAudit', () => ({
  listAuditLogs: vi.fn(() =>
    Promise.resolve({
      total: 1,
      items: [
        {
          id: 1,
          created_at: '2026-05-21T12:00:00Z',
          actor_user_id: 2,
          actor_username: 'op-1',
          action: 'USER_LOGIN',
          entity_type: 'PLATFORM_USER',
          entity_id: 2,
          result: 'success',
          ip_address: '127.0.0.1',
          user_agent: 'test',
          metadata_json: { role: 'OPERATOR' },
          summary: 'USER_LOGIN PLATFORM_USER#2 "op-1"',
        },
      ],
    }),
  ),
}))

describe('AuditLogsPage', () => {
  afterEach(() => {
    setDisplayTimezoneCache({ userTimezone: null, platformDefaultTimezone: null })
    vi.mocked(listAuditLogs).mockClear()
  })

  it('uses the configured display timezone even for naive UTC timestamps', async () => {
    setDisplayTimezoneCache({ userTimezone: 'Asia/Seoul', platformDefaultTimezone: 'UTC' })
    const result = await listAuditLogs()
    vi.mocked(listAuditLogs).mockResolvedValueOnce({
      ...result, items: [{ ...result.items[0], created_at: '2026-05-21T12:00:00' }],
    })
    render(<AuditLogsPage />)
    expect(await screen.findByText(/2026-05-21 21:00/)).toBeInTheDocument()
  })

  it('shows only allowlisted changed field names, never arbitrary metadata values', async () => {
    const result = await listAuditLogs()
    vi.mocked(listAuditLogs).mockResolvedValueOnce({
      ...result, items: [{
        ...result.items[0],
        action: 'GOVERNANCE_NOTIFICATION_CONFIG_UPDATED',
        metadata_json: {
          changed_fields: ['email_recipients', 'webhook_url', 'unexpected-secret-value'],
          email_recipients: ['private@example.test'],
          webhook_url: 'https://private.example.test/secret',
        },
      }],
    })
    render(<AuditLogsPage />)
    expect(await screen.findByText('Changed: Email recipients, Webhook URL')).toBeInTheDocument()
    expect(screen.queryByText(/unexpected-secret-value|private@example.test|private.example.test/)).not.toBeInTheDocument()
  })

  it('distinguishes user role, status and password-reset metadata without rendering secrets', async () => {
    const result = await listAuditLogs()
    vi.mocked(listAuditLogs).mockResolvedValueOnce({
      ...result, items: [{
        ...result.items[0], action: 'USER_UPDATED',
        metadata_json: { role: 'GOVERNANCE_REVIEWER', status: 'DISABLED',
          must_change_password: true, password: 'never-display-this' },
      }],
    })
    render(<AuditLogsPage />)
    expect(await screen.findByText('Changed: Role: Governance Reviewer, Status: Disabled, Password reset (change required)')).toBeInTheDocument()
    expect(screen.queryByText(/never-display-this/)).not.toBeInTheDocument()
  })

  it('renders audit table rows from API', async () => {
    render(<AuditLogsPage />)
    const table = await screen.findByTestId('audit-logs-table')
    expect(table).toBeInTheDocument()
    expect(await screen.findByText('USER_LOGIN')).toBeInTheDocument()
    expect(screen.getByText('op-1')).toBeInTheDocument()
    expect(table.querySelector('tbody')?.textContent).toContain('success')
  })
})
