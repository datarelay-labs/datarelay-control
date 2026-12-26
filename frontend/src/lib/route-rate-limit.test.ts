import { describe, expect, it } from 'vitest'
import { routeRateLimitError } from './route-rate-limit'

describe('routeRateLimitError (BFS F-2402)', () => {
  it.each([
    [{ per_second: 0, burst_size: 0 }, /greater than 0/],
    [{ per_second: 5, burst_size: 0 }, /Burst must be a whole number/],
    [{ burst_size: 5 }, /Burst needs an events per second value/],
    [{ max_retry: 101 }, /from 0 to 100/],
    [{ initial_backoff_sec: -1 }, /Initial Backoff/],
    [{ batch_size: 0 }, /Batch Size/],
  ])('refuses %j', (limits, message) => {
    expect(routeRateLimitError(limits)).toMatch(message)
  })

  it.each([
    undefined,
    {},
    { per_second: 5 },
    { per_second: 0.5, burst_size: 1 },
    { enabled: false, per_second: 0, burst_size: 0, max_retry: 100 },
    { max_events: 1000, per_seconds: 1 },
  ])('accepts %j', (limits) => {
    expect(routeRateLimitError(limits)).toBeNull()
  })
})
