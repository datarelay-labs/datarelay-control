import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { setDisplayTimezoneCache } from '../../lib/display-timezone-cache'
import { formatLogTime } from './logs-console-helpers'

describe('Operational log timestamp basis', () => {
  beforeEach(() => setDisplayTimezoneCache({ userTimezone: 'UTC' }))
  afterEach(() => setDisplayTimezoneCache({ userTimezone: null }))

  it('normalizes explicit offset instants into one labelled basis', () => {
    expect(formatLogTime('2026-10-10T09:00:00Z')).toBe('2026-10-10 09:00:00.000 UTC')
    expect(formatLogTime('2026-10-10T18:00:00+09:00')).toBe('2026-10-10 09:00:00.000 UTC')
    expect(formatLogTime('2026-10-10T04:00:00-05:00')).toBe('2026-10-10 09:00:00.000 UTC')
  })

  it("follows the operator's display time zone (BFS F-1401)", () => {
    setDisplayTimezoneCache({ userTimezone: 'Asia/Seoul' })
    expect(formatLogTime('2026-10-10T09:00:00.123Z')).toMatch(/^2026-10-10 18:00:00\.123 (GMT\+9|KST)$/)
  })

  it('does not invent UTC for an input without a verified timezone', () => {
    expect(formatLogTime('2026-10-10T09:00:00')).toBe('Time basis unavailable')
    expect(formatLogTime('')).toBe('Time basis unavailable')
    expect(formatLogTime('not-a-timeZ')).toBe('Time basis unavailable')
  })

  it('marks invalid but zoned timestamps unavailable', () => {
    expect(formatLogTime('2026-99-99T09:00:00Z')).toBe('Timestamp unavailable')
  })
})
