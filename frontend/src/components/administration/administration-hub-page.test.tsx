import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { beforeEach, describe, expect, it } from 'vitest'
import { NAV_PATH, SETTINGS_SECTION_PATH } from '../../config/nav-paths'
import { persistSession, type SessionRole } from '../../auth/session'
import { AdministrationHubPage } from './administration-hub-page'

function signInAs(role: SessionRole, options?: { mustChangePassword?: boolean; status?: string; expiresAt?: string }) {
  persistSession({
    access_token: 'component-only-test-token',
    refresh_token: 'component-only-test-refresh',
    expires_at: options?.expiresAt ?? '2099-01-01T00:00:00Z',
    user: {
      username: 'component-role-test',
      role,
      status: options?.status ?? 'ACTIVE',
      must_change_password: options?.mustChangePassword ?? false,
    },
  })
}

function LocationProbe() {
  const location = useLocation()
  return <div data-testid="location-probe">{location.pathname}{location.search}{location.hash}</div>
}

function renderHub(initialPath = '/admin') {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <LocationProbe />
      <Routes>
        <Route path="/admin" element={<AdministrationHubPage />} />
        <Route path="/settings" element={<div data-testid="settings-landing">Settings</div>} />
        <Route path="/operations/backup" element={<div data-testid="backup-landing">Backup</div>} />
        <Route path="/settings/audit-logs" element={<div data-testid="audit-landing">Audit</div>} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('AdministrationHubPage modernization', () => {
  beforeEach(() => {
    localStorage.clear()
    signInAs('ADMINISTRATOR')
  })

  it('shows SaaS hierarchy: purpose, access context, and task groups', () => {
    renderHub()
    expect(screen.getByTestId('administration-hub-page')).toBeInTheDocument()
    expect(screen.getByTestId('administration-purpose-header')).toHaveTextContent(/What needs configuring/i)
    expect(screen.getByTestId('admin-hub-access-context')).toBeInTheDocument()
    expect(screen.getByTestId('admin-hub-task-groups')).toBeInTheDocument()
    expect(screen.getByTestId('foundation-administration-hub')).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: /^Manage / })).toHaveLength(7)
    expect(screen.getAllByRole('button', { name: /^View / })).toHaveLength(2)
    expect(screen.getByRole('heading', { name: 'Access & security' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Platform & network' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Lifecycle & recovery' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Operations & audit' })).toBeInTheDocument()
  })

  it('preserves every Administration destination path through the single shared task catalog', async () => {
    const expected = [
      { title: 'HTTPS', path: SETTINGS_SECTION_PATH.https },
      { title: 'User Management', path: SETTINGS_SECTION_PATH.userManagement },
      { title: 'Password Management', path: SETTINGS_SECTION_PATH.passwordManagement },
      { title: 'Display timezone', path: SETTINGS_SECTION_PATH.displayTimezone },
      { title: 'Network', path: SETTINGS_SECTION_PATH.network },
      { title: 'Retention', path: SETTINGS_SECTION_PATH.retention },
      { title: 'Audit', path: SETTINGS_SECTION_PATH.audit },
      { title: 'Backup & Import', path: NAV_PATH.backup },
      { title: 'System Health', path: SETTINGS_SECTION_PATH.systemHealth },
    ] as const

    for (const item of expected) {
      const user = userEvent.setup()
      const view = renderHub()
      const card = screen.getByText(item.title).closest('.dr-card')
      expect(card).toBeTruthy()
      const action = item.title === 'Audit' || item.title === 'System Health' ? 'View' : 'Manage'
      await user.click(within(card as HTMLElement).getByRole('button', { name: `${action} ${item.title}` }))
      expect(screen.getByTestId('location-probe')).toHaveTextContent(item.path)
      view.unmount()
    }
  })

  it('provides contextual help without duplicating the task catalog', async () => {
    const user = userEvent.setup()
    renderHub()
    await user.click(screen.getByRole('button', { name: 'Help' }))
    expect(screen.getByRole('dialog')).toHaveTextContent(/Data-flow configuration stays/i)
    expect(screen.getAllByText('HTTPS')).toHaveLength(1)
  })

  it('frames Viewer sessions as read-only without inventing extra capabilities', () => {
    signInAs('VIEWER')
    renderHub()
    expect(screen.getByTestId('admin-hub-access-context')).toHaveTextContent(/Viewer session — read-only/i)
    expect(screen.getByTestId('admin-hub-access-context')).toHaveTextContent(/backend role guard/i)
  })

  it('frames Operator sessions with Administrator-restricted security settings truth', () => {
    signInAs('OPERATOR')
    renderHub()
    expect(screen.getByTestId('admin-hub-access-context')).toHaveTextContent(/Operator session/i)
    expect(screen.getByTestId('admin-hub-access-context')).toHaveTextContent(/restricted to Administrators/i)
  })

  it.each(['OPERATOR', 'VIEWER', 'CONNECTOR_OPERATOR'] as const)(
    'offers only the native read-only Audit and Backup routes for authenticated %s',
    async (role) => {
      signInAs(role)
      localStorage.setItem('gdc_platform_ui_role', 'ADMINISTRATOR')
      const user = userEvent.setup()
      for (const item of [
        { title: 'Audit', path: SETTINGS_SECTION_PATH.audit },
        { title: 'Backup & Import', path: NAV_PATH.backup },
      ]) {
        const view = renderHub()
        expect(screen.queryByTestId('admin-hub-open-all-settings')).not.toBeInTheDocument()
        expect(screen.queryByRole('button', { name: /^Manage / })).not.toBeInTheDocument()
        expect(screen.getAllByRole('button', { name: /^View / })).toHaveLength(2)
        const card = screen.getByText(item.title).closest('.dr-card')
        expect(card).toBeTruthy()
        await user.click(within(card as HTMLElement).getByRole('button', { name: /^View / }))
        expect(screen.getByTestId('location-probe')).toHaveTextContent(item.path)
        view.unmount()
      }
    },
  )

  it('never turns a legacy Administrator hint into executable tasks without a session', () => {
    localStorage.clear()
    localStorage.setItem('gdc_platform_ui_role', 'ADMINISTRATOR')
    renderHub()
    expect(screen.queryByTestId('admin-hub-open-all-settings')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Manage / })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^View / })).not.toBeInTheDocument()
  })

  it('identifies the Connector Operator role accurately in the access banner', () => {
    signInAs('CONNECTOR_OPERATOR')
    renderHub()
    expect(screen.getByTestId('admin-hub-access-context')).toHaveTextContent('Connector Operator session.')
    expect(screen.queryByRole('button', { name: /^Manage / })).not.toBeInTheDocument()
  })

  it.each([
    ['GOVERNANCE_OPERATOR', 'Governance Operator'],
    ['GOVERNANCE_REVIEWER', 'Governance Reviewer'],
    ['GOVERNANCE_APPROVER', 'Governance Approver'],
    ['GOVERNANCE_AUDITOR', 'Governance Auditor'],
  ] as const)('offers %s personal password access without platform management actions', (role, label) => {
    signInAs(role)
    renderHub()
    const banner = screen.getByTestId('admin-hub-access-context')
    expect(banner).toHaveTextContent(label)
    expect(banner).toHaveTextContent('You can change your own password')
    expect(screen.getByTestId('admin-hub-personal-password')).toHaveAttribute('href', SETTINGS_SECTION_PATH.passwordManagement)
    expect(screen.queryByRole('button', { name: /^Manage |^View / })).not.toBeInTheDocument()
  })

  it('does not claim to be signed in when the session is absent', () => {
    localStorage.clear()
    renderHub()
    const banner = screen.getByTestId('admin-hub-access-context')
    expect(banner).toHaveTextContent('current, active session')
    expect(banner).not.toHaveTextContent('Signed in as')
  })

  it('does not reveal settings during forced password change or disabled account status', () => {
    signInAs('ADMINISTRATOR', { mustChangePassword: true })
    const first = renderHub()
    expect(screen.queryByTestId('admin-hub-open-all-settings')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Manage / })).not.toBeInTheDocument()
    first.unmount()
    signInAs('ADMINISTRATOR', { status: 'DISABLED' })
    renderHub()
    expect(screen.queryByRole('button', { name: /^Manage / })).not.toBeInTheDocument()
  })

  it('removes privileged links when the authenticated session changes while the page is mounted', async () => {
    renderHub()
    expect(screen.getAllByRole('button', { name: /^Manage / })).toHaveLength(7)
    act(() => signInAs('VIEWER'))
    await waitFor(() => {
      expect(screen.queryByTestId('admin-hub-open-all-settings')).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /^Manage / })).not.toBeInTheDocument()
      expect(screen.getAllByRole('button', { name: /^View / })).toHaveLength(2)
    })
  })

  it('refuses privileged tasks for an expired Administrator session despite the legacy hint', () => {
    signInAs('ADMINISTRATOR', { expiresAt: '2020-01-01T00:00:00Z' })
    localStorage.setItem('gdc_platform_ui_role', 'ADMINISTRATOR')
    renderHub()
    expect(screen.queryByTestId('admin-hub-open-all-settings')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Manage / })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^View / })).not.toBeInTheDocument()
  })

  it('supports keyboard-accessible navigation to all settings', async () => {
    const user = userEvent.setup()
    renderHub()
    await user.tab()
    expect(screen.getByTestId('admin-hub-open-all-settings')).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(await screen.findByTestId('settings-landing')).toBeInTheDocument()
  })
})
