import { useEffect, useRef, useState } from 'react'
import { isSessionExpired, readSession } from '../../auth/session'
import { PlatformLoginPage } from './platform-login-page'
import { Button } from '../ui/button'
import { Card } from '../ui/card'

type Review = {
  client_id: string
  client_name: string
  redirect_uri: string
  resource: string
  scope: 'control.read'
  client_revision: number
}

function access(): string | null {
  const session = readSession()
  return session && !isSessionExpired() && !session.user.must_change_password
    ? session.access_token : null
}

function validReview(value: unknown): value is Review {
  if (!value || typeof value !== 'object') return false
  const v = value as Record<string, unknown>
  return ['client_id', 'client_name', 'redirect_uri', 'resource'].every(k =>
    typeof v[k] === 'string' && v[k] !== '') &&
    v.scope === 'control.read' && typeof v.client_revision === 'number' &&
    Number.isSafeInteger(v.client_revision) && v.client_revision > 0
}

function validRedirect(value: unknown, review: Review, approve: boolean): value is string {
  if (typeof value !== 'string') return false
  try {
    const registered = new URL(review.redirect_uri)
    const destination = new URL(value)
    if (registered.protocol !== 'https:' &&
      !(registered.protocol === 'http:' && ['127.0.0.1', '[::1]', 'localhost'].includes(registered.hostname))) return false
    if (destination.username || destination.password || destination.hash ||
      destination.origin !== registered.origin || destination.pathname !== registered.pathname) return false
    const prefix = review.redirect_uri + (registered.search ? '&' : '?')
    if (!value.startsWith(prefix)) return false
    const appended = new URLSearchParams(value.slice(prefix.length))
    const expected = approve ? 'code' : 'error'
    let count = 0
    appended.forEach(() => { count += 1 })
    return count === 3 &&
      appended.getAll(expected).length === 1 &&
      (approve ? /^[A-Za-z0-9_-]{43}$/.test(appended.get(expected) ?? '') : appended.get(expected) === 'access_denied') &&
      appended.getAll('state').length === 1 && !!appended.get('state') &&
      appended.getAll('iss').length === 1 && appended.get('iss') === window.location.origin
  } catch { return false }
}

async function submit(path: '/consent/review' | '/consent/complete',
  token: string, reference: string, decision?: 'approve' | 'deny'): Promise<unknown> {
  const body = new URLSearchParams({ reference })
  if (decision) body.set('decision', decision)
  const response = await fetch(path, {
    method: 'POST', credentials: 'same-origin', redirect: 'error', cache: 'no-store',
    headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/x-www-form-urlencoded' },
    body,
  })
  if (!response.ok) throw new Error('Consent request rejected')
  return response.json()
}

/** Candidate only; host must mount the dedicated same-origin consent surface. */
export function NativeMcpConsentPage() {
  const [reference] = useState(() => window.location.hash.slice(1))
  const [token, setToken] = useState(access)
  const [passwordChangeRequired, setPasswordChangeRequired] = useState(() =>
    readSession()?.user.must_change_password === true)
  const [review, setReview] = useState<Review | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const pending = useRef(false)
  const validReference = /^[A-Za-z0-9_-]{43}$/.test(reference)

  useEffect(() => {
    if (!token || !validReference) return
    let active = true
    void submit('/consent/review', token, reference).then(value => {
      if (!active) return
      if (access() !== token || !validReview(value)) throw new Error('Session or request changed')
      setReview(value)
    }).catch(() => {
      if (active) setError('Request unavailable or expired. Start authorization again in your client.')
    })
    return () => { active = false }
  }, [token, reference, validReference])

  async function decide(approve: boolean) {
    if (!review || !token || pending.current || error) return
    if (access() !== token) {
      setError('Your session changed. Start authorization again in your client.')
      return
    }
    pending.current = true
    setBusy(true)
    try {
      const value = await submit('/consent/complete', token, reference, approve ? 'approve' : 'deny')
      const destination = (value as { redirect_uri?: unknown } | null)?.redirect_uri
      if (access() !== token || !validRedirect(destination, review, approve)) throw new Error('Invalid completion')
      window.location.replace(destination)
    } catch {
      // The server may already have committed. Never retry a decision automatically.
      setError('Authorization could not be completed. Start a new request in your client.')
      setBusy(false)
    }
  }

  if (!validReference) return <main role="alert">Invalid authorization request. Start again in your client.</main>
  if (passwordChangeRequired || readSession()?.user.must_change_password) {
    return <main role="alert">Change your password in Control before starting a new authorization request.</main>
  }
  if (!token) return <PlatformLoginPage onAuthenticated={() => {
    setPasswordChangeRequired(readSession()?.user.must_change_password === true)
    setToken(access())
  }} />

  const fields = review ? [
    ['Client name', review.client_name], ['Client identifier', review.client_id],
    ['Redirect destination', review.redirect_uri], ['Resource', review.resource],
    ['Requested access', 'Read-only (control.read)'], ['Client revision', String(review.client_revision)],
  ] : []
  return <main className="mx-auto max-w-2xl p-6">
    <Card className="space-y-4 p-6">
      <h1 className="text-xl font-semibold">Authorize DataRelay Control access</h1>
      <p>Review the client and requested access before continuing.</p>
      {error ? <p role="alert">{error}</p> : !review ? <p role="status">Loading authorization request…</p> : null}
      {review && <>
        <dl className="space-y-3">
          {fields.map(([label, value]) => <div key={label}>
            <dt className="font-medium">{label}</dt><dd className="break-all">{value}</dd>
          </div>)}
        </dl>
        <p>This request does not authorize configuration changes.</p>
        <div className="flex flex-wrap gap-3">
          <Button variant="primary" disabled={busy || !!error} onClick={() => void decide(true)}>Approve</Button>
          <Button disabled={busy || !!error} onClick={() => void decide(false)}>Deny</Button>
        </div>
      </>}
    </Card>
  </main>
}
