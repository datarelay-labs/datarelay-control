import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { StreamDeduplicationCard } from './stream-deduplication-card'

const fetchDedup = vi.fn()
const saveDedup = vi.fn()

vi.mock('../../api/gdcRuntimeUi', async () => {
  const actual = await vi.importActual<typeof import('../../api/gdcRuntimeUi')>('../../api/gdcRuntimeUi')
  return {
    ...actual,
    fetchStreamDeduplication: (...args: unknown[]) => fetchDedup(...args),
    saveStreamDeduplication: (...args: unknown[]) => saveDedup(...args),
  }
})

const OFF = {
  enabled: false,
  key_field: 'event_id',
  custom_jsonpath: null,
  duplicate_handling: 'skip_duplicate',
  scope: 'current_run',
  window_hours: null,
  last_runtime_duplicate_count: 0,
  last_runtime_dedup_summary: null,
  last_runtime_stats_degraded: false,
}

describe('StreamDeduplicationCard (F-132)', () => {
  beforeEach(() => {
    fetchDedup.mockReset()
    saveDedup.mockReset()
  })

  it('shows the current state and saves a key on a stopped stream, confirming by read-back', async () => {
    fetchDedup.mockResolvedValueOnce(OFF)
    saveDedup.mockResolvedValueOnce({ ...OFF, enabled: true })
    fetchDedup.mockResolvedValueOnce({ ...OFF, enabled: true, key_field: 'id' })
    render(<StreamDeduplicationCard streamId={7} running={false} />)

    await waitFor(() => expect(screen.getByTestId('stream-dedup-state')).toHaveTextContent('Off'))
    fireEvent.change(screen.getByTestId('stream-dedup-key-input'), { target: { value: 'id' } })
    fireEvent.click(screen.getByTestId('stream-dedup-save'))

    await waitFor(() => expect(screen.getByTestId('stream-dedup-message')).toHaveTextContent('saved and confirmed'))
    expect(saveDedup).toHaveBeenCalledWith(7, expect.objectContaining({ enabled: true, key_field: 'id' }))
    expect(screen.getByTestId('stream-dedup-state')).toHaveTextContent('On · key id')
  })

  it('saves a cross-run window and verifies it on read-back', async () => {
    const enabled = { ...OFF, enabled: true, key_field: 'id' }
    fetchDedup.mockResolvedValueOnce(enabled).mockResolvedValueOnce({ ...enabled, scope: 'last_n_hours', window_hours: 12 })
    saveDedup.mockResolvedValueOnce({ ...enabled, scope: 'last_n_hours', window_hours: 12 })
    render(<StreamDeduplicationCard streamId={7} running={false} />)
    await screen.findByText('On · key id')
    expect(screen.getByTestId('stream-dedup-scope-description')).toHaveTextContent('next poll starts a new key set')
    fireEvent.change(screen.getByTestId('stream-dedup-scope'), { target: { value: 'last_n_hours' } })
    fireEvent.change(screen.getByTestId('stream-dedup-window'), { target: { value: '0' } })
    expect(screen.getByTestId('stream-dedup-save')).toBeDisabled()
    fireEvent.change(screen.getByTestId('stream-dedup-window'), { target: { value: '12' } })
    fireEvent.click(screen.getByTestId('stream-dedup-save'))
    await waitFor(() => expect(screen.getByTestId('stream-dedup-message')).toHaveTextContent('saved and confirmed'))
    expect(saveDedup).toHaveBeenCalledWith(7, expect.objectContaining({ scope: 'last_n_hours', window_hours: 12 }))
    expect(screen.getByTestId('stream-dedup-scope-description')).toHaveTextContent('latest 500 registry entries')
  })

  it('tells the Edit page to adopt the new stream revision after a confirmed save (BFS F-201)', async () => {
    fetchDedup.mockResolvedValueOnce(OFF)
    saveDedup.mockResolvedValueOnce({ ...OFF, enabled: true })
    fetchDedup.mockResolvedValueOnce({ ...OFF, enabled: true, key_field: 'id' })
    const onSaved = vi.fn()
    render(<StreamDeduplicationCard streamId={7} running={false} onSaved={onSaved} />)
    await waitFor(() => expect(screen.getByTestId('stream-dedup-state')).toHaveTextContent('Off'))
    fireEvent.change(screen.getByTestId('stream-dedup-key-input'), { target: { value: 'id' } })
    fireEvent.click(screen.getByTestId('stream-dedup-save'))
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
  })

  it('does not adopt a revision when the save was not confirmed', async () => {
    const enabled = { ...OFF, enabled: true, key_field: 'id' }
    fetchDedup.mockResolvedValueOnce(enabled).mockResolvedValueOnce(enabled)
    saveDedup.mockResolvedValueOnce(enabled)
    const onSaved = vi.fn()
    render(<StreamDeduplicationCard streamId={7} running={false} onSaved={onSaved} />)
    await screen.findByText('On · key id')
    fireEvent.change(screen.getByTestId('stream-dedup-scope'), { target: { value: 'last_n_hours' } })
    fireEvent.click(screen.getByTestId('stream-dedup-save'))
    await screen.findByRole('alert')
    expect(onSaved).not.toHaveBeenCalled()
  })

  it('does not claim success when the scope was not persisted', async () => {
    const enabled = { ...OFF, enabled: true, key_field: 'id' }
    fetchDedup.mockResolvedValueOnce(enabled).mockResolvedValueOnce(enabled)
    saveDedup.mockResolvedValueOnce(enabled)
    render(<StreamDeduplicationCard streamId={7} running={false} />)
    await screen.findByText('On · key id')
    fireEvent.change(screen.getByTestId('stream-dedup-scope'), { target: { value: 'last_n_hours' } })
    fireEvent.click(screen.getByTestId('stream-dedup-save'))
    expect(await screen.findByRole('alert')).toHaveTextContent('do not match')
  })

  it('follows the stop-first rule on a running stream', async () => {
    fetchDedup.mockResolvedValueOnce(OFF)
    render(<StreamDeduplicationCard streamId={7} running />)
    await waitFor(() => expect(screen.getByTestId('stream-dedup-blocked')).toHaveTextContent('Stop the stream'))
    expect(screen.getByTestId('stream-dedup-key-input')).toBeDisabled()
    expect(screen.getByTestId('stream-dedup-save')).toBeDisabled()
  })
})
