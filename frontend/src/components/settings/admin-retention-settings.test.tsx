import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  getAdminRetentionPolicy,
  postAdminRetentionCleanupRun,
  putAdminRetentionPolicy,
} from '../../api/gdcAdmin'
import { clearSession, persistSession } from '../../auth/session'
import { AdminRetentionSettings } from './admin-retention-settings'

vi.mock('../../api/gdcAdmin', () => ({
  getAdminRetentionPolicy: vi.fn(),
  postAdminRetentionCleanupRun: vi.fn(),
  putAdminRetentionPolicy: vi.fn(),
}))

vi.mock('../../lib/platform-timestamps', () => ({
  formatTimestampWithResolvedTimezone: (iso: string) => iso,
}))

const retentionFixture = {
  logs: {
    retention_days: 30,
    enabled: true,
    last_cleanup_at: '2026-09-20T00:00:00Z',
    next_cleanup_at: '2026-09-24T00:00:00Z',
    last_deleted_count: 12,
    last_duration_ms: 40,
    last_status: 'ok',
  },
  runtime_metrics: {
    retention_days: 14,
    enabled: true,
    last_cleanup_at: null,
    next_cleanup_at: null,
    last_deleted_count: null,
    last_duration_ms: null,
    last_status: null,
  },
  preview_cache: {
    retention_days: 7,
    enabled: false,
    last_cleanup_at: null,
    next_cleanup_at: null,
    last_deleted_count: null,
    last_duration_ms: null,
    last_status: null,
  },
  backup_temp: {
    retention_days: 3,
    enabled: true,
    last_cleanup_at: null,
    next_cleanup_at: null,
    last_deleted_count: null,
    last_duration_ms: null,
    last_status: null,
  },
  cleanup_scheduler_active: true,
  cleanup_scheduler_enabled: true,
  cleanup_interval_minutes: 60,
  cleanup_batch_size: 5000,
  scheduler_started_at: '2026-09-01T00:00:00Z',
  scheduler_last_tick_at: '2026-09-23T12:00:00Z',
  scheduler_last_summary: 'ok',
  cleanup_engine_message: 'Operational retention scheduler.',
  delivery_logs_scheduler_metrics: {
    logs_cumulative_deleted_since_process_start: 100,
    logs_category_sweeps: 4,
  },
}

describe('AdminRetentionSettings lifecycle workspace', () => {
  const setBusy = vi.fn()
  const setPageMsg = vi.fn()
  const setPageErr = vi.fn()

  beforeEach(() => {
    vi.clearAllMocks()
    clearSession()
    vi.mocked(getAdminRetentionPolicy).mockResolvedValue(retentionFixture)
  })

  function renderPanel(readOnly = false) {
    return render(
      <AdminRetentionSettings
        reloadToken={0}
        readOnly={readOnly}
        busy={false}
        setBusy={setBusy}
        setPageMsg={setPageMsg}
        setPageErr={setPageErr}
      />,
    )
  }

  it('renders current-state → policy → cleanup → actions hierarchy under Lifecycle', async () => {
    renderPanel()
    expect(await screen.findByTestId('admin-retention-panel')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Retention / cleanup' })).toBeInTheDocument()
    expect(screen.getByTestId('admin-retention-current-state')).toHaveTextContent(/Running/i)
    expect(screen.getByTestId('admin-retention-policy-summary')).toHaveTextContent(/30 days/)
    expect(screen.getByTestId('admin-retention-cleanup-status')).toBeInTheDocument()
    expect(screen.getByTestId('admin-retention-actions')).toBeInTheDocument()
    expect(screen.getByTestId('admin-retention-dry-run')).toBeInTheDocument()
    expect(screen.getByTestId('admin-retention-run-cleanup')).toBeInTheDocument()
    expect(screen.getByTestId('admin-retention-edit-policy')).toBeInTheDocument()
    expect(screen.queryByTestId('admin-retention-advanced')).not.toBeInTheDocument()
  })

  it('keeps expert evidence behind progressive disclosure', async () => {
    const user = userEvent.setup()
    renderPanel()
    await screen.findByTestId('admin-retention-panel')
    await user.click(screen.getByTestId('admin-retention-advanced-toggle'))
    expect(screen.getByTestId('admin-retention-advanced')).toHaveTextContent(/delivery_logs cleanup metrics/i)
    await user.click(screen.getByRole('button', { name: /Show category details/i }))
    expect(screen.getByRole('columnheader', { name: 'Next cleanup' })).toBeInTheDocument()
  })

  it('disables mutating actions for Viewer read-only sessions', async () => {
    renderPanel(true)
    await screen.findByTestId('admin-retention-panel')
    expect(screen.getByTestId('admin-retention-dry-run')).toBeDisabled()
    expect(screen.getByTestId('admin-retention-run-cleanup')).toBeDisabled()
    expect(screen.getByTestId('admin-retention-edit-policy')).toBeDisabled()
    expect(screen.getByRole('button', { name: /Run cleanup now for Logs/i })).toBeDisabled()
  })

  it('runs dry-run and surfaces last-run evidence', async () => {
    const user = userEvent.setup()
    vi.mocked(postAdminRetentionCleanupRun).mockResolvedValue({
      dry_run: true,
      triggered_at: '2026-09-23T13:00:00Z',
      outcomes: [{ category: 'logs', status: 'ok', deleted_count: 0 } as never],
      policy: retentionFixture,
    })
    renderPanel()
    await screen.findByTestId('admin-retention-panel')
    await user.click(screen.getByTestId('admin-retention-dry-run'))
    await waitFor(() => expect(postAdminRetentionCleanupRun).toHaveBeenCalledWith({ dry_run: true }))
    expect(await screen.findByTestId('admin-retention-last-run')).toHaveTextContent(/dry-run/i)
    expect(setPageMsg).toHaveBeenCalled()
  })

  it('opens policy dialog and saves retention settings', async () => {
    const user = userEvent.setup()
    vi.mocked(putAdminRetentionPolicy).mockResolvedValue(retentionFixture)
    renderPanel()
    await screen.findByTestId('admin-retention-panel')
    await user.click(screen.getByTestId('admin-retention-edit-policy'))
    expect(screen.getByTestId('admin-retention-policy-dialog')).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toHaveAccessibleName('Retention policy')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(putAdminRetentionPolicy).toHaveBeenCalled())
    expect(setPageMsg).toHaveBeenCalledWith('Retention policy saved.')
  })

  it('asks before a shorter period deletes data (F-2766)', async () => {
    const user = userEvent.setup()
    vi.mocked(putAdminRetentionPolicy).mockResolvedValue(retentionFixture)
    renderPanel()
    await screen.findByTestId('admin-retention-panel')
    await user.click(screen.getByTestId('admin-retention-edit-policy'))
    const days = Array.from(
      screen.getByTestId('admin-retention-policy-dialog').querySelectorAll<HTMLInputElement>('input[type="number"]'),
    ).find((input) => input.value === String(retentionFixture.logs.retention_days))!
    fireEvent.change(days, { target: { value: '29' } })
    vi.mocked(putAdminRetentionPolicy).mockClear()
    await user.click(screen.getByRole('button', { name: 'Save' }))
    const question = screen.getByTestId('retention-shorter-dialog')
    expect(question).toHaveTextContent('Logs: data older than 29 days is deleted (kept for 30 days until now).')
    expect(question).toHaveTextContent('Deleted data cannot be restored.')
    expect(question).not.toHaveTextContent('Runtime metrics')
    expect(putAdminRetentionPolicy).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Save policy' }))
    await waitFor(() => expect(putAdminRetentionPolicy).toHaveBeenCalledWith(expect.objectContaining({ logs_retention_days: 29 })))
  })

  it('names the category whose days are out of range instead of sending them (BFS run 22)', async () => {
    const user = userEvent.setup()
    renderPanel()
    await screen.findByTestId('admin-retention-panel')
    await user.click(screen.getByTestId('admin-retention-edit-policy'))
    const dialog = screen.getByTestId('admin-retention-policy-dialog')
    const days = Array.from(dialog.querySelectorAll<HTMLInputElement>('input[type="number"]')).find(
      (input) => input.value === String(retentionFixture.logs.retention_days),
    )!
    fireEvent.change(days, { target: { value: '0' } })
    vi.mocked(putAdminRetentionPolicy).mockClear()
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(setPageErr).toHaveBeenCalledWith('Logs: days must be a whole number from 1 to 3650.')
    expect(putAdminRetentionPolicy).not.toHaveBeenCalled()
  })

  it('surfaces load errors with alert semantics', async () => {
    vi.mocked(getAdminRetentionPolicy).mockRejectedValue(new Error('retention down'))
    renderPanel()
    expect(await screen.findByRole('alert')).toHaveTextContent(/retention down/i)
  })

  it('asks for confirmation with the impact before a live cleanup runs (F-203)', async () => {
    const user = userEvent.setup()
    vi.mocked(postAdminRetentionCleanupRun).mockResolvedValue({
      dry_run: false,
      triggered_at: '2026-09-23T13:00:00Z',
      outcomes: [{ category: 'backup_temp', status: 'ok', deleted_count: 2 } as never],
      policy: retentionFixture,
    })
    renderPanel()
    // The panel shell mounts before the async retention policy resolves. Wait
    // for the actual category action before exercising the confirmation path.
    const backupTempAction = await screen.findByRole('button', {
      name: /Run cleanup now for Backup temp/i,
    })

    await user.click(backupTempAction)
    expect(postAdminRetentionCleanupRun).not.toHaveBeenCalled()
    const dialog = await screen.findByTestId('admin-retention-run-confirm')
    expect(dialog).toHaveTextContent(/Backup temp: rows older than 3 days are deleted/i)
    expect(dialog).toHaveTextContent(/cannot be restored/i)

    await user.click(screen.getByTestId('admin-retention-run-confirm-cancel'))
    expect(postAdminRetentionCleanupRun).not.toHaveBeenCalled()

    await user.click(screen.getByTestId('admin-retention-run-cleanup'))
    await user.click(await screen.findByTestId('admin-retention-run-confirm-confirm'))
    await waitFor(() => expect(postAdminRetentionCleanupRun).toHaveBeenCalledWith({ categories: undefined, dry_run: false }))
  })

  it('shows a cleanup failure next to the actions, not only in the page banner stack (F-194)', async () => {
    const user = userEvent.setup()
    vi.mocked(postAdminRetentionCleanupRun).mockRejectedValue(new Error('cleanup exploded'))
    renderPanel()
    await screen.findByTestId('admin-retention-panel')
    await user.click(screen.getByTestId('admin-retention-dry-run'))
    expect(await screen.findByTestId('admin-retention-action-error')).toHaveTextContent(/cleanup exploded/)
  })

  it('disables Administrator-only cleanup and policy actions for an Operator and explains why (F-194)', async () => {
    persistSession({
      access_token: 't',
      refresh_token: 'r',
      expires_at: new Date(Date.now() + 60_000).toISOString(),
      user: { username: 'ops', role: 'CONNECTOR_OPERATOR', status: 'ACTIVE' },
    })
    renderPanel(false)
    await screen.findByTestId('admin-retention-panel')
    expect(screen.getByTestId('admin-retention-role-note')).toHaveTextContent(/Administrator-only/i)
    expect(screen.getByTestId('admin-retention-dry-run')).toBeDisabled()
    expect(screen.getByTestId('admin-retention-run-cleanup')).toBeDisabled()
    expect(screen.getByTestId('admin-retention-edit-policy')).toBeDisabled()
  })
})
