import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { setDisplayTimezoneCache } from '../../lib/display-timezone-cache'
import type { LogExplorerRow } from './logs-types'
import { LogsCompactCards } from './logs-compact-cards'

const row: LogExplorerRow = {
  id: '72',
  eventId: 'evt_72',
  timeIso: '2026-10-10T09:00:00Z',
  level: 'ERROR',
  connector: 'Payment API',
  stream: 'Payment Stream',
  route: 'Payment Route → SIEM receiver',
  message: 'Delivery attempt failed on route 42',
  durationMs: 30,
  contextJson: { stage: 'syslog_send', status: 'FAILED', destination_id: 10, retry_count: 2 },
  relatedEventId: null,
}

describe('Logs Explorer narrow-screen compact investigation', () => {
  it('keeps current-page delivery truth and opens the existing detail for a selected log', async () => {
    const onSelect = vi.fn()
    const user = userEvent.setup()
    render(
      <LogsCompactCards
        rows={[row]} loading={false} apiUnavailable={false}
        selectedId={null} onSelect={onSelect} onClearFilters={vi.fn()}
      />,
    )
    const panel = screen.getByRole('region', { name: 'Compact delivery logs' })
    expect(panel).toHaveTextContent('Delivery attempt failed on route 42')
    expect(panel).toHaveTextContent('FAILED')
    expect(panel).toHaveTextContent('SYSLOG_SEND')
    expect(panel).toHaveTextContent('Payment Stream')
    expect(panel).toHaveTextContent('Payment Route')
    const action = screen.getByRole('button', { name: 'Inspect log evt_72' })
    expect(action).toHaveAttribute('aria-pressed', 'false')
    await user.click(action)
    expect(onSelect).toHaveBeenCalledExactlyOnceWith('72')
  })

  it('does not invent a clean empty installation on API failure', () => {
    const onClearFilters = vi.fn()
    render(
      <LogsCompactCards
        rows={[]} loading={false} apiUnavailable
        selectedId={null} onSelect={vi.fn()} onClearFilters={onClearFilters}
      />,
    )
    const panel = screen.getByRole('region', { name: 'Compact delivery logs' })
    expect(panel).toHaveTextContent('Runtime logs API failed')
    expect(panel).not.toHaveTextContent('No delivery issues')
  })

  it('shows a loading state and accessible recovery action for an empty filter', async () => {
    const onClearFilters = vi.fn()
    const user = userEvent.setup()
    const { rerender } = render(
      <LogsCompactCards
        rows={[]} loading apiUnavailable={false}
        selectedId={null} onSelect={vi.fn()} onClearFilters={onClearFilters}
      />,
    )
    expect(screen.getByRole('status')).toHaveTextContent('Loading logs')
    rerender(
      <LogsCompactCards
        rows={[]} loading={false} apiUnavailable={false}
        selectedId={null} onSelect={vi.fn()} onClearFilters={onClearFilters}
      />,
    )
    expect(screen.getByRole('region', { name: 'Compact delivery logs' })).toHaveTextContent('No logs match')
    await user.click(screen.getByRole('button', { name: 'Clear log filters' }))
    expect(onClearFilters).toHaveBeenCalledTimes(1)
  })
})


describe('Narrow-screen Route failure investigation recovery', () => {
  it('offers identity-preserving recovery before destructive clear-all filters', async () => {
    const onWiden = vi.fn()
    const onClear = vi.fn()
    const user = userEvent.setup()
    render(
      <LogsCompactCards
        rows={[]} loading={false} apiUnavailable={false}
        selectedId={null} onSelect={vi.fn()} onClearFilters={onClear}
        onShowAllStatusesForRoute={onWiden}
      />,
    )
    const narrow = screen.getByRole('region', { name: 'Compact delivery logs' })
    expect(narrow).toHaveTextContent('No logs match the current filters')
    await user.click(screen.getByRole('button', { name: 'Show all statuses for this Route' }))
    expect(onWiden).toHaveBeenCalledTimes(1)
    expect(onClear).not.toHaveBeenCalled()
  })

  it('does not offer failed-status recovery when API evidence is unavailable', () => {
    render(
      <LogsCompactCards
        rows={[]} loading={false} apiUnavailable
        selectedId={null} onSelect={vi.fn()} onClearFilters={vi.fn()}
        onShowAllStatusesForRoute={vi.fn()}
      />,
    )
    expect(screen.queryByRole('button', { name: 'Show all statuses for this Route' })).not.toBeInTheDocument()
  })
})

describe('Logs timestamp evidence on narrow screens', () => {
  beforeEach(() => setDisplayTimezoneCache({ userTimezone: 'UTC' }))
  afterEach(() => setDisplayTimezoneCache({ userTimezone: null }))

  it('identifies the UTC time basis instead of stripping the source timezone', () => {
    render(<LogsCompactCards rows={[row]} loading={false} apiUnavailable={false} selectedId={null} onSelect={vi.fn()} onClearFilters={vi.fn()} />)
    expect(screen.getByRole('region', { name: 'Compact delivery logs' })).toHaveTextContent('2026-10-10 09:00:00.000 UTC')
  })

  it('normalizes an explicitly offset timestamp to UTC rather than showing a misleading wall clock', () => {
    render(<LogsCompactCards rows={[{ ...row, timeIso: '2026-10-10T18:00:00+09:00' }]} loading={false} apiUnavailable={false} selectedId={null} onSelect={vi.fn()} onClearFilters={vi.fn()} />)
    expect(screen.getByRole('region', { name: 'Compact delivery logs' })).toHaveTextContent('2026-10-10 09:00:00.000 UTC')
  })
})
