import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ThemeRoot } from '@datarelay-labs/ui'
import { Link, Outlet, useLocation, useMatch, useNavigate, useOutletContext } from 'react-router-dom'
import { AppShell, MAIN_CONTENT_ID } from '../shell/app-shell'
import { Sidebar } from './sidebar'
import { TopHeader } from './top-header'
import { PAGE_TITLE, sidebarStructureForRole } from '../../config/app-navigation'
import { useIsMdUp } from '../../hooks/use-media-query'
import { usePersonaMode } from '../../hooks/use-persona-mode'
import { useGovernanceCapabilities } from '../../lib/governance-rbac'
import { NAV_PATH, appNavKeyFromPathname } from '../../config/nav-paths'
import { useShellRouteLabels } from '../../hooks/use-shell-route-labels'
import { useStreamSourceTypeForApiTestShell } from '../../hooks/use-stream-source-type-for-api-test-shell'
import { formatStreamLabel } from '../../utils/entityLabels'
import { resolveStreamSourceTestShellTitle } from '../../utils/sourceTypePresentation'
import { loadColorScheme, persistColorScheme, STORAGE_KEYS } from '../../localPreferences'
import { RouteErrorBoundary } from './route-error-boundary'
import { useShellRuntimeStatus } from '../../hooks/use-shell-runtime-status'

function PlaceholderPage({ title }: { title: string }) {
  return (
    <section
      role="region"
      aria-label={`${title} workspace`}
      className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm dark:border-gdc-border dark:bg-gdc-card dark:shadow-gdc-card"
    >
      <p className="text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-gdc-muted">Workspace</p>
      <h2 className="mt-1 text-lg font-semibold text-slate-900 dark:text-slate-100">{title}</h2>
      <p className="mt-2 text-sm text-slate-600 dark:text-gdc-muted">
        This workspace placeholder will be replaced as screens migrate into the App Shell. Layout, navigation, and dashboard foundations are applied.
      </p>
    </section>
  )
}

function NotFoundPage() {
  const { pathname } = useLocation()
  const reportNotFound = useOutletContext<((path: string | null) => void) | null>()
  useEffect(() => {
    reportNotFound?.(pathname)
    return () => reportNotFound?.(null)
  }, [pathname, reportNotFound])
  return (
    <section
      role="region"
      aria-label="Page not found"
      className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm dark:border-gdc-border dark:bg-gdc-card dark:shadow-gdc-card"
    >
      <p className="text-xs font-medium uppercase tracking-wide text-slate-500 dark:text-gdc-muted">Error</p>
      <h2 className="mt-1 text-lg font-semibold text-slate-900 dark:text-slate-100">Page not found</h2>
      <p className="mt-2 text-sm text-slate-600 dark:text-gdc-muted">
        The URL you opened does not match a known page. Use the sidebar to continue, or return to Streams.
      </p>
      <p className="mt-4">
        <Link
          to={NAV_PATH.streams}
          className="text-sm font-semibold text-violet-700 hover:underline dark:text-violet-300"
        >
          Go to Streams
        </Link>
      </p>
    </section>
  )
}

export function AppShellLayout() {
  const navigate = useNavigate()
  const location = useLocation()
  const [notFoundPath, setNotFoundPath] = useState<string | null>(null)
  const notFound = notFoundPath === location.pathname
  const isMdUp = useIsMdUp()
  const [collapsed, setCollapsed] = useState(false)
  const [mobileNavOpen, setMobileNavOpen] = useState(false)
  const [isDark, setIsDark] = useState(() => loadColorScheme() === 'dark')
  const mobileNavToggleRef = useRef<HTMLButtonElement>(null)
  const mobileNavWasOpenRef = useRef(false)

  useEffect(() => {
    function onStorage(e: StorageEvent) {
      if (e.key !== STORAGE_KEYS.colorScheme || e.newValue == null) return
      setIsDark(e.newValue === 'dark')
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [])

  useEffect(() => {
    const documentRoot = document.documentElement
    const previousTheme = documentRoot.getAttribute('data-dr-theme')
    documentRoot.setAttribute('data-dr-theme', isDark ? 'dark' : 'light')

    return () => {
      if (previousTheme == null) {
        documentRoot.removeAttribute('data-dr-theme')
      } else {
        documentRoot.setAttribute('data-dr-theme', previousTheme)
      }
    }
  }, [isDark])

  useEffect(() => {
    if (isMdUp) setMobileNavOpen(false)
  }, [isMdUp])

  useEffect(() => {
    setMobileNavOpen(false)
  }, [location.pathname])

  useEffect(() => {
    if (!mobileNavOpen) return
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === 'Escape') setMobileNavOpen(false)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [mobileNavOpen])

  useEffect(() => {
    const wasOpen = mobileNavWasOpenRef.current
    if (mobileNavOpen && !wasOpen) {
      const nav = document.getElementById('primary-navigation')
      nav?.focus()
    } else if (!mobileNavOpen && wasOpen && !isMdUp) {
      mobileNavToggleRef.current?.focus()
    }
    mobileNavWasOpenRef.current = mobileNavOpen
  }, [mobileNavOpen, isMdUp])

  const toggleTheme = useCallback(() => {
    setIsDark((prev) => {
      const next = !prev
      persistColorScheme(next ? 'dark' : 'light')
      return next
    })
  }, [])

  const { persona, setPersona } = usePersonaMode()
  const govCaps = useGovernanceCapabilities()
  const sidebarStructure = useMemo(
    () => sidebarStructureForRole(govCaps.governance_read === true),
    [govCaps.governance_read],
  )

  const activeNav = useMemo(() => appNavKeyFromPathname(location.pathname), [location.pathname])

  const newStreamMatch = useMatch({ path: '/streams/new', end: true })
  const streamEditMatch = useMatch({ path: '/streams/:streamId/edit', end: true })
  const apiTestMatch = useMatch({ path: '/streams/:streamId/api-test', end: true })
  const enrichmentMatch = useMatch({ path: '/streams/:streamId/enrichment', end: true })
  const runtimeMatch = useMatch({ path: '/streams/:streamId/runtime', end: true })
  const mappingMatch = useMatch({ path: '/streams/:streamId/mapping', end: true })
  const routeEditMatch = useMatch({ path: '/routes/:routeId/edit', end: true })
  const mappingEditMatch = useMatch({ path: '/mappings/:mappingId/edit', end: true })
  const logsStreamMatch = useMatch({ path: '/logs/:streamId', end: true })
  const connectorRouteMatch = useMatch({ path: '/connectors/:connectorId', end: true })
  // `/connectors/new` is the create page, not a Connector whose id is "new" (F-003).
  const connectorNewMatch = connectorRouteMatch?.params.connectorId === 'new'
  const connectorMatch = connectorNewMatch ? null : connectorRouteMatch
  const destinationMatch = useMatch({ path: '/destinations/:destinationId', end: true })
  const shellStreamId =
    runtimeMatch?.params.streamId ??
    mappingMatch?.params.streamId ??
    apiTestMatch?.params.streamId ??
    enrichmentMatch?.params.streamId ??
    streamEditMatch?.params.streamId ??
    logsStreamMatch?.params.streamId
  const shellLabels = useShellRouteLabels({
    streamId: shellStreamId,
    connectorId: connectorMatch?.params.connectorId,
    destinationId:
      destinationMatch?.params.destinationId && destinationMatch.params.destinationId !== 'new'
        ? destinationMatch.params.destinationId
        : undefined,
    routeId: routeEditMatch?.params.routeId,
    mappingEditId: mappingEditMatch?.params.mappingId,
  })
  const apiTestStreamId = apiTestMatch?.params.streamId
  const apiTestShellSourceType = useStreamSourceTypeForApiTestShell(apiTestStreamId)
  const apiTestShellTitle = useMemo(
    () => resolveStreamSourceTestShellTitle(apiTestStreamId, apiTestShellSourceType),
    [apiTestStreamId, apiTestShellSourceType],
  )
  const streamLabel = useMemo(
    () => formatStreamLabel(shellStreamId ?? '', shellLabels.stream?.name),
    [shellStreamId, shellLabels.stream?.name],
  )

  const breadcrumb = useMemo(() => {
    if (location.pathname === '/help' || location.pathname.startsWith('/help/')) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to="/help" className="font-medium text-violet-700 hover:underline dark:text-violet-300">Help Center</Link>
          {location.pathname !== '/help' ? (
            <>
              <span className="text-slate-400 dark:text-gdc-muted" aria-hidden="true">/</span>
              <span className="font-semibold text-slate-800 dark:text-slate-200">Workflow guide</span>
            </>
          ) : null}
        </nav>
      )
    }
    if (newStreamMatch) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.streams} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Streams
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">New data flow</span>
        </nav>
      )
    }
    if (apiTestMatch && apiTestMatch.params.streamId) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.streams} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Streams
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">{streamLabel}</span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">{apiTestShellTitle}</span>
        </nav>
      )
    }
    if (enrichmentMatch && enrichmentMatch.params.streamId) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.streams} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Streams
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">{streamLabel}</span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Enrichment</span>
        </nav>
      )
    }
    if (runtimeMatch && shellStreamId) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.streams} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Streams
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">
            {streamLabel} ({shellStreamId})
          </span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Monitoring</span>
        </nav>
      )
    }
    if (mappingMatch && shellStreamId) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.streams} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Streams
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">
            {streamLabel} ({shellStreamId})
          </span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Mapping</span>
        </nav>
      )
    }
    if (streamEditMatch?.params.streamId) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.streams} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Streams
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">{streamLabel}</span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Edit</span>
        </nav>
      )
    }
    if (location.pathname.startsWith('/monitoring/topology') || location.pathname.startsWith('/runtime/topology')) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.dashboard} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Dashboard
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Topology</span>
        </nav>
      )
    }
    if (location.pathname.startsWith('/monitoring/analytics') || location.pathname.startsWith('/runtime/analytics')) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.dashboard} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Dashboard
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Delivery Analytics</span>
        </nav>
      )
    }
    if (location.pathname === '/monitoring/streams' || location.pathname === '/runtime') {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.dashboard} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Dashboard
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Stream monitoring</span>
        </nav>
      )
    }
    if (location.pathname === '/settings' || location.pathname.startsWith('/settings/')) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.administration} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Administration
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">
            {location.pathname.startsWith('/settings/audit-logs') ? 'Audit logs' : 'Settings'}
          </span>
        </nav>
      )
    }
    if (location.pathname.startsWith('/governance/data-protection')) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.governance} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Governance
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Data Protection</span>
        </nav>
      )
    }
    if (location.pathname.startsWith('/governance/violations')) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.governance} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Governance
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Violation Center</span>
        </nav>
      )
    }
    if (location.pathname.startsWith('/governance/quarantine')) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.governance} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Governance
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Quarantine</span>
        </nav>
      )
    }
    if (location.pathname.startsWith('/governance/replay')) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.governance} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Governance
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Replay</span>
        </nav>
      )
    }
    if (routeEditMatch?.params.routeId) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">Delivery</span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <Link to={NAV_PATH.routes} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Data Flows
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">
            {shellLabels.route?.name ?? routeEditMatch.params.routeId}
          </span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Edit</span>
        </nav>
      )
    }
    if (mappingEditMatch?.params.mappingId) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.mappings} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Mappings
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">
            {shellLabels.mappingEdit?.name ?? mappingEditMatch.params.mappingId}
          </span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">Edit</span>
        </nav>
      )
    }
    if (logsStreamMatch?.params.streamId) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.logs} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Logs
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">{streamLabel}</span>
        </nav>
      )
    }
    if (connectorNewMatch) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">Data Sources</span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <Link to={NAV_PATH.connectors} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Connectors
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">New connector</span>
        </nav>
      )
    }
    if (connectorMatch?.params.connectorId) {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">Data Sources</span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <Link to={NAV_PATH.connectors} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Connectors
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">
            {shellLabels.connector?.name ?? connectorMatch.params.connectorId}
          </span>
        </nav>
      )
    }
    if (destinationMatch?.params.destinationId && destinationMatch.params.destinationId !== 'new') {
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <span className="font-medium text-slate-600 dark:text-gdc-mutedStrong">Delivery</span>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <Link to={NAV_PATH.destinations} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Destinations
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          <span className="font-semibold text-slate-800 dark:text-slate-200">
            {shellLabels.destination?.name ?? destinationMatch.params.destinationId}
          </span>
        </nav>
      )
    }
    if (location.pathname.startsWith('/validation')) {
      const rest = location.pathname.replace(/^\/validation\/?/, '')
      const seg = (rest.split('/')[0] || '').trim()
      const label =
        seg === 'alerts'
          ? 'Alerts'
          : seg === 'runs'
            ? 'Runs'
            : seg === 'failing'
              ? 'Failing'
              : seg === 'auth'
                ? 'Auth'
                : seg === 'delivery'
                  ? 'Delivery'
                  : seg === 'checkpoints'
                    ? 'Checkpoints'
                    : 'Overview'
      const healthChecksLabel = PAGE_TITLE.validation
      return (
        <nav className="flex flex-wrap items-center gap-1" aria-label="Breadcrumb">
          <Link to={NAV_PATH.administration} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
            Administration
          </Link>
          <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
            /
          </span>
          {label !== 'Overview' ? (
            <>
              <Link to={NAV_PATH.validation} className="font-medium text-violet-700 hover:underline dark:text-violet-300">
                {healthChecksLabel}
              </Link>
              <span className="text-slate-400 dark:text-gdc-muted" aria-hidden>
                /
              </span>
              <span className="font-semibold text-slate-800 dark:text-slate-200">{label}</span>
            </>
          ) : (
            <span className="font-semibold text-slate-800 dark:text-slate-200">{healthChecksLabel}</span>
          )}
        </nav>
      )
    }
    return undefined
  }, [
    newStreamMatch,
    streamEditMatch,
    apiTestMatch,
    apiTestShellTitle,
    enrichmentMatch,
    runtimeMatch,
    shellStreamId,
    streamLabel,
    mappingMatch,
    routeEditMatch,
    shellLabels.route?.name,
    mappingEditMatch,
    shellLabels.mappingEdit?.name,
    logsStreamMatch,
    connectorMatch,
    connectorNewMatch,
    shellLabels.connector?.name,
    destinationMatch,
    shellLabels.destination?.name,
    location.pathname,
  ])

  const headerTitle = notFound ? 'Page not found' : location.pathname === NAV_PATH.analytics
    ? 'Delivery Analytics'
    : location.pathname.startsWith('/help')
    ? 'Help Center'
    : location.pathname.startsWith('/validation')
    ? PAGE_TITLE.validation
    : newStreamMatch
        ? 'New data flow'
        : streamEditMatch
          ? 'Edit Stream'
          : apiTestMatch
            ? apiTestShellTitle
            : enrichmentMatch
              ? 'Enrichment Configuration'
              : runtimeMatch
                ? 'Stream monitoring'
                : mappingMatch
                  ? 'Mapping'
                  : routeEditMatch?.params.routeId
                    ? shellLabels.route?.name ?? 'Edit route'
                    : mappingEditMatch?.params.mappingId
                      ? shellLabels.mappingEdit?.name ?? 'Edit mapping'
                      : destinationMatch?.params.destinationId
                        ? shellLabels.destination?.name ?? PAGE_TITLE.destinations
                        : connectorNewMatch
                          ? 'New connector'
                        : connectorMatch?.params.connectorId
                          ? shellLabels.connector?.name ?? PAGE_TITLE.connectors
                          : PAGE_TITLE[activeNav]

  useEffect(() => {
    document.title = `${headerTitle} · DataRelay`
  }, [headerTitle])

  const entityStatus = shellLabels.stream?.status
  const operationalHeader = useShellRuntimeStatus(!location.pathname.startsWith('/help'))
  const runtimeSummary = location.pathname.startsWith('/help')
    ? 'In-product workflow guidance. Preview and configuration do not replace runtime verification.'
    : location.pathname.startsWith('/validation')
    ? 'Runtime verification runs on live configuration; use alongside stream runtime, logs, and delivery health.'
    : newStreamMatch
      ? 'New data flow — configure a Stream, its Routes and Destinations. Runtime delivery is not proven until the Stream is saved, enabled, and run.'
      : streamEditMatch
        ? /^\d+$/.test(streamEditMatch.params.streamId ?? '')
          ? 'Edit stream configuration — loads saved stream from the API.'
          : 'Edit stream configuration — use a numeric stream id for full API-backed editing.'
        : apiTestMatch
          ? /^\d+$/.test(apiTestMatch.params.streamId ?? '')
            ? 'Source test and preview — stream and connector context from the API.'
            : 'Source test and preview — numeric stream id recommended for API-backed context.'
          : enrichmentMatch
            ? 'Enrichment rules for this stream — saved with the mapping workspace.'
            : routeEditMatch?.params.routeId
              ? 'Edit route delivery policy, formatter, and rate limits.'
              : mappingEditMatch?.params.mappingId
                ? 'Edit field mappings for the selected stream.'
                : logsStreamMatch
                  ? 'Delivery logs scoped to this stream.'
                  : destinationMatch?.params.destinationId
                    ? shellLabels.loading
                      ? 'Loading destination context…'
                      : `Destination · ${shellLabels.destination?.name ?? destinationMatch.params.destinationId}`
                    : connectorNewMatch
                      ? 'New connector \u2014 define how Data Relay connects to a source. Nothing is saved until you select Save.'
                    : connectorMatch?.params.connectorId
                      ? shellLabels.loading
                        ? 'Loading connector context…'
                        : `Connector · ${shellLabels.connector?.name ?? connectorMatch.params.connectorId} · Source configuration; stream runtime status is shown in Streams.`
                      : mappingMatch && shellStreamId
                        ? `Mapping workspace · ${streamLabel}`
                        : runtimeMatch && shellStreamId
                          ? `Stream monitoring · ${streamLabel}${entityStatus ? ` · ${entityStatus}` : ''}`
                          : 'Operational overview — streams, routes, and delivery health from live APIs.'

  const rootClassName = useMemo(
    () =>
      [
        // `dark:` variants need an ancestor with `.dark`, so the element that carries the class sets its own text colour.
        isDark ? 'dark bg-gdc-page text-slate-100' : 'bg-slate-100 text-slate-950',
        'relative min-h-screen transition-colors',
      ].join(' '),
    [isDark],
  )

  return (
    <ThemeRoot theme={isDark ? 'dark' : 'light'} className={rootClassName}>
      <a
        href={`#${MAIN_CONTENT_ID}`}
        className="gdc-skip-link"
        // The skip link sits outside the drawer and the inert workspace. Keep it
        // out of the keyboard path while mobile navigation is open.
        {...(mobileNavOpen ? { inert: true } : {})}
      >
        Skip to main content
      </a>
      <AppShell
        mobileNavOpen={mobileNavOpen}
        onMobileNavClose={() => setMobileNavOpen(false)}
        sidebar={
          <Sidebar
            structure={sidebarStructure}
            collapsed={isMdUp ? collapsed : false}
            mobileOpen={mobileNavOpen}
            pathname={location.pathname}
            persona={persona}
            onPersonaChange={setPersona}
            onToggleCollapsed={() => setCollapsed((prev) => !prev)}
            onNavigate={(path) => navigate(path)}
            onMobileClose={() => setMobileNavOpen(false)}
            offCanvas={!isMdUp && !mobileNavOpen}
          />
        }
        header={
          <TopHeader
            title={headerTitle}
            showRuntimeStatus={!notFound && !location.pathname.startsWith('/help')}
            breadcrumb={notFound ? undefined : breadcrumb}
            runtimeSummary={notFound ? 'The requested page is unavailable. Use navigation to return to a known workspace.' : runtimeSummary}
            runtimeHealthy={operationalHeader.healthy}
            runtimeStatusLabel={operationalHeader.label}
            runtimeStatusEvidence={operationalHeader.evidence}
            isDark={isDark}
            onToggleTheme={toggleTheme}
            mobileNavOpen={mobileNavOpen}
            onMobileNavToggle={() => setMobileNavOpen((prev) => !prev)}
            mobileNavToggleRef={mobileNavToggleRef}
          />
        }
      >
        <div className="w-full min-w-0 p-3 md:p-5 lg:p-6">
          <RouteErrorBoundary>
            <Outlet context={setNotFoundPath} />
          </RouteErrorBoundary>
        </div>
      </AppShell>
    </ThemeRoot>
  )
}

export { PlaceholderPage, NotFoundPage }
