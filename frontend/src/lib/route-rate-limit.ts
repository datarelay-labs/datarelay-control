/**
 * What is wrong with the delivery limits of a Route, or null when they can be saved.
 * Same rules and words as `route_rate_limit_error` in the backend (BFS F-2402).
 */
export function routeRateLimitError(rateLimit: Record<string, unknown> | null | undefined): string | null {
  if (!rateLimit) return null
  const num = (value: unknown) => (typeof value === 'boolean' || value === '' ? NaN : Number(value))
  const given = (key: string) => rateLimit[key] !== undefined && rateLimit[key] !== null
  const whole = (key: string, min: number, max = Infinity) => {
    const value = num(rateLimit[key])
    return Number.isInteger(value) && value >= min && value <= max
  }
  if (rateLimit.enabled !== false) {
    const rate = num(rateLimit.per_second)
    if (given('per_second') && !(Number.isFinite(rate) && rate > 0)) {
      return 'Events per second must be greater than 0. Leave it empty for no rate limit.'
    }
    if (given('burst_size') && !whole('burst_size', 1)) return 'Burst must be a whole number of 1 or more.'
    if (given('burst_size') && !given('per_second')) {
      return 'Burst needs an events per second value. Enter one, or leave Burst empty.'
    }
  }
  if (given('max_retry') && !whole('max_retry', 0, 100)) return 'Max Retry must be a whole number from 0 to 100.'
  const seconds: Array<[string, string]> = [
    ['initial_backoff_sec', 'Initial Backoff'],
    ['max_backoff_sec', 'Max Backoff'],
    ['max_delivery_time_sec', 'Max Delivery Time'],
  ]
  for (const [key, label] of seconds) {
    const value = num(rateLimit[key])
    if (given(key) && !(Number.isFinite(value) && value >= 0)) return `${label} must be 0 or more seconds.`
  }
  if (given('batch_size') && !whole('batch_size', 1)) return 'Batch Size must be a whole number of 1 or more.'
  return null
}
