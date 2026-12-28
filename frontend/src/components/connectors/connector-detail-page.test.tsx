import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryRouter, MemoryRouter, Route, RouterProvider, Routes } from 'react-router-dom'
import { DataRouterEnabledContext } from '../../router/data-router-enabled'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ConnectorDetailPage } from './connector-detail-page'
import * as gdcBackup from '../../api/gdcBackup'
import { clearTestSession, persistTestSession } from '../../lib/governance-rbac'
import { persistSession, readSession } from '../../auth/session'

const { fetchConnectorByIdMock, runConnectorAuthTestMock, updateConnectorMock } = vi.hoisted(() => ({
  fetchConnectorByIdMock: vi.fn(),
  runConnectorAuthTestMock: vi.fn(),
  updateConnectorMock: vi.fn(),
}))

vi.mock('../../api/gdcConnectors', () => ({
  fetchConnectorById: fetchConnectorByIdMock,
  updateConnector: updateConnectorMock,
  deleteConnector: vi.fn(),
}))

vi.mock('../../api/gdcRuntimePreview', () => ({
  runConnectorAuthTest: runConnectorAuthTestMock,
}))

describe('ConnectorDetailPage missing resource recovery', () => {
  it('gives an unavailable connector a link back to the catalog', async () => {
    fetchConnectorByIdMock.mockResolvedValueOnce(null)
    render(<MemoryRouter initialEntries={['/connectors/99999']}>
      <Routes><Route path="/connectors/:connectorId" element={<ConnectorDetailPage />} /></Routes>
    </MemoryRouter>)
    expect(await screen.findByRole('heading', { name: 'Connector not found' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Back to Connectors' })).toHaveAttribute('href', '/connectors')
  })
})

describe('ConnectorDetailPage auth test draft truth', () => {
  it('shows the saved Auth Health Check interval and sends it back on Save (F-2702)', async () => {
    fetchConnectorByIdMock.mockResolvedValue({
      id: 7, name: 'Health interval', description: '', status: 'STOPPED', connector_type: 'generic_http',
      source_type: 'HTTP_API_POLLING', source_id: 11, stream_count: 0, host: 'https://a.test', base_url: 'https://a.test',
      verify_ssl: true, http_proxy: null, common_headers: {}, auth_type: 'no_auth', auth: { auth_type: 'no_auth' },
      auth_health_check_interval: '15m',
    })
    updateConnectorMock.mockResolvedValue({})
    const user = userEvent.setup()
    render(
      <MemoryRouter initialEntries={['/connectors/7']}>
        <Routes><Route path="/connectors/:connectorId" element={<ConnectorDetailPage />} /></Routes>
      </MemoryRouter>,
    )
    expect(await screen.findByLabelText('Every 15 minutes')).toBeChecked()
    await user.type(screen.getByLabelText('Description'), 'x')
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(updateConnectorMock).toHaveBeenCalled())
    expect(updateConnectorMock.mock.calls.at(-1)?.[1]).toMatchObject({ auth_health_check_interval: '15m' })
    updateConnectorMock.mockReset()
  })

  it('tests the visible unsaved bearer token instead of only the persisted connector id', async () => {
    fetchConnectorByIdMock.mockResolvedValue({
      id: 7,
      name: 'Draft truth connector',
      description: '',
      status: 'STOPPED',
      connector_type: 'generic_http',
      source_type: 'HTTP_API_POLLING',
      source_id: 11,
      stream_count: 0,
      host: 'https://draft.test',
      base_url: 'https://draft.test',
      verify_ssl: true,
      http_proxy: null,
      common_headers: {},
      auth_type: 'bearer',
      auth: {
        auth_type: 'bearer',
        bearer_token: '********',
        bearer_token_configured: true,
      },
    })
    runConnectorAuthTestMock.mockResolvedValue({
      ok: false,
      auth_type: 'BEARER',
      response_status_code: 401,
      message: 'Unauthorized',
    })

    const user = userEvent.setup()
    render(
      <MemoryRouter initialEntries={['/connectors/7']}>
        <Routes>
          <Route path="/connectors/:connectorId" element={<ConnectorDetailPage />} />
        </Routes>
      </MemoryRouter>,
    )

    const token = await screen.findByLabelText('Bearer Token')
    await user.clear(token)
    await user.type(token, 'visible-invalid-draft')
    await user.click(screen.getByRole('button', { name: 'Test Authentication' }))

    await waitFor(() => expect(runConnectorAuthTestMock).toHaveBeenCalledTimes(1))
    expect(runConnectorAuthTestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        connector_id: 7,
        inline_flat_source: expect.objectContaining({
          base_url: 'https://draft.test',
          auth_type: 'bearer',
          bearer_token: 'visible-invalid-draft',
        }),
      }),
    )
  })

  it('submits the edited HTTP base URL in both aliases so a stale host cannot override it', async () => {
    fetchConnectorByIdMock.mockResolvedValue({
      id: 7,
      name: 'HTTP source regression fixture',
      description: '',
      status: 'STOPPED',
      connector_type: 'generic_http',
      source_type: 'HTTP_API_POLLING',
      source_id: 11,
      stream_count: 0,
      host: 'https://old.example.invalid',
      base_url: 'https://old.example.invalid',
      verify_ssl: true,
      http_proxy: null,
      common_headers: {},
      auth_type: 'no_auth',
      auth: { auth_type: 'no_auth' },
    })
    updateConnectorMock.mockResolvedValue({ id: 7 })
    const user = userEvent.setup()
    render(
      <MemoryRouter initialEntries={['/connectors/7']}>
        <Routes>
          <Route path="/connectors/:connectorId" element={<ConnectorDetailPage />} />
        </Routes>
      </MemoryRouter>,
    )

    const baseUrl = await screen.findByLabelText('Host / Base URL *')
    await user.clear(baseUrl)
    await user.type(baseUrl, 'https://new.example.invalid/v1')
    await user.click(screen.getByRole('button', { name: 'Save', exact: true }))

    await waitFor(() =>
      expect(updateConnectorMock).toHaveBeenCalledWith(
        7,
        expect.objectContaining({
          base_url: 'https://new.example.invalid/v1',
          host: 'https://new.example.invalid/v1',
        }),
      ),
    )
    expect(baseUrl).toHaveValue('https://new.example.invalid/v1')
  })

  it('stores the Test path entered on this page with the connector and restores it (F-116)', async () => {
    fetchConnectorByIdMock.mockResolvedValue({
      id: 7,
      name: 'Test path fixture',
      description: '',
      status: 'STOPPED',
      connector_type: 'generic_http',
      source_type: 'HTTP_API_POLLING',
      source_id: 11,
      stream_count: 0,
      host: 'https://api.example.invalid',
      base_url: 'https://api.example.invalid',
      verify_ssl: true,
      http_proxy: null,
      common_headers: {},
      auth_type: 'no_auth',
      auth: { auth_type: 'no_auth' },
      auth_test_path: '/v1/me',
    })
    updateConnectorMock.mockResolvedValue({ id: 7 })
    const user = userEvent.setup()
    render(
      <MemoryRouter initialEntries={['/connectors/7']}>
        <Routes>
          <Route path="/connectors/:connectorId" element={<ConnectorDetailPage />} />
        </Routes>
      </MemoryRouter>,
    )

    const testPath = await screen.findByLabelText('Test path')
    expect(testPath).toHaveValue('/v1/me')
    expect(screen.getByTestId('auth-test-path-hint')).toHaveTextContent(/Test Auth in the Connectors list/i)

    await user.clear(testPath)
    await user.type(testPath, '/v2/ping')
    await user.click(screen.getByRole('button', { name: 'Save', exact: true }))

    await waitFor(() =>
      expect(updateConnectorMock).toHaveBeenCalledWith(7, expect.objectContaining({ auth_test_path: '/v2/ping' })),
    )
  })
})


describe('ConnectorDetailPage effective role/capability view', () => {
  afterEach(() => {
    clearTestSession()
    vi.clearAllMocks()
  })

  function showConnector() {
    fetchConnectorByIdMock.mockResolvedValue({
      id: 7,
      name: 'Observed connector',
      description: 'Read-only evidence',
      status: 'STOPPED',
      connector_type: 'generic_http',
      source_type: 'HTTP_API_POLLING',
      source_id: 11,
      stream_count: 0,
      host: 'https://example.invalid',
      base_url: 'https://example.invalid',
      verify_ssl: true,
      http_proxy: null,
      common_headers: {},
      auth_type: 'no_auth',
      auth: { auth_type: 'no_auth' },
    })
    render(
      <MemoryRouter initialEntries={['/connectors/7']}>
        <Routes><Route path="/connectors/:connectorId" element={<ConnectorDetailPage />} /></Routes>
      </MemoryRouter>,
    )
  }

  it('lets a Viewer inspect connector details but does not offer editing, cloning, deletion or validation', async () => {
    persistTestSession('VIEWER')
    showConnector()
    expect(await screen.findByDisplayValue('Observed connector')).toBeDisabled()
    expect(screen.getByText('View connector')).toBeInTheDocument()
    for (const name of ['Save', 'Delete', 'Clone connector', 'Test Authentication']) {
      expect(screen.queryByRole('button', { name })).not.toBeInTheDocument()
    }
  })

  it('confirms the persisted connector identity rather than the unsaved draft name', async () => {
    persistTestSession('OPERATOR')
    showConnector()
    const user = userEvent.setup()
    const name = await screen.findByDisplayValue('Observed connector')
    await user.clear(name)
    await user.type(name, 'Unsaved name')
    await user.click(screen.getByRole('button', { name: 'Delete', exact: true }))
    const dialog = screen.getByRole('dialog', { name: 'Delete connector permanently?' })
    expect(dialog).toHaveTextContent('Observed connector (Connector #7)')
    const input = screen.getByTestId('connector-detail-delete-dialog-type-name')
    const confirm = screen.getByTestId('connector-detail-delete-dialog-confirm')
    await user.type(input, 'Unsaved name')
    expect(confirm).toBeDisabled()
    await user.clear(input)
    await user.type(input, 'Observed connector')
    expect(confirm).toBeEnabled()
    await user.click(screen.getByTestId('connector-detail-delete-dialog-cancel'))
    expect(screen.queryByRole('dialog', { name: 'Delete connector permanently?' })).not.toBeInTheDocument()
  })

  it('announces a completed export and clone on the resulting page', async () => {
    persistTestSession('OPERATOR')
    const download = vi.spyOn(gdcBackup, 'downloadBackupUrl').mockResolvedValue({
      secretsMasked: true, maskedFieldCount: 0, issues: [],
    })
    const clone = vi.spyOn(gdcBackup, 'postCloneConnector').mockResolvedValue({
      connector_id: 8, stream_ids: [], redirect_path: '/connectors/8',
    })
    try {
      showConnector()
      const user = userEvent.setup()
      await user.click(await screen.findByRole('button', { name: 'Export JSON' }))
      expect(await screen.findByText('Export downloaded.')).toHaveAttribute('role', 'status')
      expect(download).toHaveBeenCalledTimes(1)
      await user.click(screen.getByRole('button', { name: 'Clone connector' }))
      expect(await screen.findByText('Connector cloned successfully. Review the copy before starting its streams.')).toHaveAttribute('role', 'status')
      expect(clone).toHaveBeenCalledWith(7)
      await waitFor(() => expect(fetchConnectorByIdMock).toHaveBeenCalledWith(8))
    } finally {
      download.mockRestore()
      clone.mockRestore()
    }
  })

  it('keeps editing but hides network tests when an Operator loses validation permission', async () => {
    persistTestSession('OPERATOR')
    const session = readSession()!
    persistSession({
      ...session,
      user: { ...session.user, capabilities: {
        ...session.user.capabilities, workspace_mutations: true, validation_mutations: false,
      } },
    })
    showConnector()
    expect(await screen.findByDisplayValue('Observed connector')).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Save', exact: true })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Test Authentication' })).not.toBeInTheDocument()
  })

  it('reacts to an in-session permission downgrade without dropping observed connector data', async () => {
    persistTestSession('OPERATOR')
    showConnector()
    expect(await screen.findByDisplayValue('Observed connector')).toBeEnabled()
    const session = readSession()!
    act(() => persistSession({
      ...session,
      user: { ...session.user, capabilities: {
        ...session.user.capabilities, workspace_mutations: false, validation_mutations: false,
      } },
    }))
    expect(screen.getByDisplayValue('Observed connector')).toBeDisabled()
    expect(screen.queryByRole('button', { name: 'Save', exact: true })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Delete' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Test Authentication' })).not.toBeInTheDocument()
    expect(updateConnectorMock).not.toHaveBeenCalled()
  })
})

describe('ConnectorDetailPage Webhook Receiver surface', () => {
  afterEach(() => {
    clearTestSession()
    vi.clearAllMocks()
  })

  it('does not show outbound HTTP auth-test guidance for an inbound Webhook Receiver', async () => {
    persistTestSession('OPERATOR')
    fetchConnectorByIdMock.mockResolvedValue({
      id: 9,
      name: 'Webhook receiver',
      description: '',
      status: 'STOPPED',
      connector_type: 'webhook_receiver',
      source_type: 'WEBHOOK_RECEIVER',
      source_id: 13,
      stream_count: 0,
      host: '',
      base_url: '',
      verify_ssl: true,
      http_proxy: null,
      common_headers: {},
      auth_type: 'no_auth',
      auth: { auth_type: 'no_auth' },
      receiver_key: 'receiver-fixture',
      webhook_auth_mode: 'no_auth',
      webhook_auth_header_name: 'X-GDC-Webhook-Secret',
      max_request_bytes: 1048576,
    })

    render(
      <MemoryRouter initialEntries={['/connectors/9']}>
        <Routes><Route path="/connectors/:connectorId" element={<ConnectorDetailPage />} /></Routes>
      </MemoryRouter>,
    )

    expect(await screen.findByDisplayValue('Webhook receiver')).toBeEnabled()
    expect(screen.getByRole('heading', { name: 'Webhook Receiver' })).toBeInTheDocument()
    expect(screen.queryByText('Auth Test Request')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Test Authentication' })).not.toBeInTheDocument()
    expect(screen.queryByPlaceholderText('/connect/api/v1/alerts')).not.toBeInTheDocument()
    expect(runConnectorAuthTestMock).not.toHaveBeenCalled()
  })
})

describe('ConnectorDetailPage connectivity test reflects the visible draft for non-HTTP connectors (E-009)', () => {
  afterEach(() => {
    clearTestSession()
    vi.clearAllMocks()
  })

  function renderDetail(row: Record<string, unknown>) {
    fetchConnectorByIdMock.mockResolvedValue({
      id: 10,
      description: '',
      status: 'STOPPED',
      source_id: 11,
      stream_count: 0,
      auth_type: 'no_auth',
      auth: { auth_type: 'no_auth' },
      ...row,
    })
    runConnectorAuthTestMock.mockResolvedValue({ ok: false, auth_type: 'X', message: 'failed' })
    return render(
      <MemoryRouter initialEntries={['/connectors/10']}>
        <Routes>
          <Route path="/connectors/:connectorId" element={<ConnectorDetailPage />} />
        </Routes>
      </MemoryRouter>,
    )
  }

  it('sends the edited database host and password together with the saved connector id', async () => {
    renderDetail({
      name: 'bfs-b1-pg',
      connector_type: 'relational_database',
      source_type: 'DATABASE_QUERY',
      host: 'db.saved.example',
      port: 5432,
      database: 'audit',
      db_type: 'POSTGRESQL',
      db_username: 'bfs_reader',
      db_password_configured: true,
      ssl_mode: 'PREFER',
    })
    const user = userEvent.setup()

    const host = await screen.findByLabelText('Database host')
    await user.clear(host)
    await user.type(host, '203.0.113.9')
    const password = screen.getByLabelText('Password *')
    await user.clear(password)
    await user.type(password, 'typed-wrong-password')
    await user.click(screen.getByRole('button', { name: 'Test database connectivity' }))

    await waitFor(() => expect(runConnectorAuthTestMock).toHaveBeenCalledTimes(1))
    expect(runConnectorAuthTestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        connector_id: 10,
        inline_flat_source: expect.objectContaining({
          source_type: 'DATABASE_QUERY',
          host: '203.0.113.9',
          password: 'typed-wrong-password',
        }),
      }),
    )
  })

  it('keeps the masked saved database password as the mask so the server resolves it', async () => {
    renderDetail({
      name: 'bfs-b1-pg',
      connector_type: 'relational_database',
      source_type: 'DATABASE_QUERY',
      host: 'db.saved.example',
      port: 5432,
      database: 'audit',
      db_type: 'POSTGRESQL',
      db_username: 'bfs_reader',
      db_password_configured: true,
    })
    const user = userEvent.setup()

    await screen.findByLabelText('Database host')
    await user.click(screen.getByRole('button', { name: 'Test database connectivity' }))

    await waitFor(() => expect(runConnectorAuthTestMock).toHaveBeenCalledTimes(1))
    const sent = runConnectorAuthTestMock.mock.calls[0][0]
    expect(sent.connector_id).toBe(10)
    expect(sent.inline_flat_source.password).toBe('********')
  })

  it('sends the edited S3 secret key and region together with the saved connector id', async () => {
    renderDetail({
      name: 'bfs-b1-s3',
      connector_type: 's3_compatible',
      source_type: 'S3_OBJECT_POLLING',
      endpoint_url: 'http://s3.saved.example:9000',
      bucket: 'audit-bucket',
      region: 'us-east-1',
      access_key: 'AKSAVED',
      secret_key_configured: true,
    })
    const user = userEvent.setup()

    const secret = await screen.findByLabelText('S3 Secret key')
    await user.clear(secret)
    await user.type(secret, 'typed-wrong-secret')
    const region = screen.getByLabelText('S3 Region')
    await user.clear(region)
    await user.type(region, 'eu-west-9')
    await user.click(screen.getByRole('button', { name: 'Test S3 connectivity' }))

    await waitFor(() => expect(runConnectorAuthTestMock).toHaveBeenCalledTimes(1))
    expect(runConnectorAuthTestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        connector_id: 10,
        inline_flat_source: expect.objectContaining({
          source_type: 'S3_OBJECT_POLLING',
          secret_key: 'typed-wrong-secret',
          region: 'eu-west-9',
        }),
      }),
    )
  })

  it('sends the edited remote-file password together with the saved connector id', async () => {
    renderDetail({
      name: 'bfs-b1-sftp',
      connector_type: 'remote_file',
      source_type: 'REMOTE_FILE_POLLING',
      host: 'sftp.saved.example',
      port: 22,
      remote_username: 'bfs',
      remote_password_configured: true,
      remote_file_protocol: 'sftp',
    })
    const user = userEvent.setup()

    const password = await screen.findByLabelText(/^Password/)
    await user.clear(password)
    await user.type(password, 'typed-wrong-password')
    await user.type(screen.getByLabelText('Remote directory *'), '/incoming')
    await user.click(screen.getByRole('button', { name: 'Test remote file connectivity' }))

    await waitFor(() => expect(runConnectorAuthTestMock).toHaveBeenCalledTimes(1))
    expect(runConnectorAuthTestMock).toHaveBeenCalledWith(
      expect.objectContaining({
        connector_id: 10,
        inline_flat_source: expect.objectContaining({
          source_type: 'REMOTE_FILE_POLLING',
          remote_password: 'typed-wrong-password',
        }),
        remote_file_stream_config: expect.objectContaining({ remote_directory: '/incoming' }),
      }),
    )
  })

  it('explains what is missing instead of sending an unusable draft', async () => {
    renderDetail({
      name: 'bfs-b1-pg',
      connector_type: 'relational_database',
      source_type: 'DATABASE_QUERY',
      host: 'db.saved.example',
      port: 5432,
      database: 'audit',
      db_type: 'POSTGRESQL',
      db_username: 'bfs_reader',
      db_password_configured: true,
    })
    const user = userEvent.setup()

    await user.clear(await screen.findByLabelText('Database host'))
    await user.click(screen.getByRole('button', { name: 'Test database connectivity' }))

    expect(await screen.findByText(/Database host and database name are required/)).toBeInTheDocument()
    expect(runConnectorAuthTestMock).not.toHaveBeenCalled()
  })

  it('never receives the saved vendor token body and keeps it unless a new body is typed (E-098)', async () => {
    renderDetail({
      name: 'vendor-exchange',
      connector_type: 'generic_http',
      source_type: 'HTTP_API_POLLING',
      host: 'https://api.vendor.example',
      base_url: 'https://api.vendor.example',
      auth_type: 'vendor_jwt_exchange',
      auth: {
        auth_type: 'vendor_jwt_exchange',
        user_id: 'vendor-user',
        api_key: '********',
        api_key_configured: true,
        token_url: 'https://auth.vendor.example/token',
        token_method: 'POST',
        token_auth_mode: 'none',
        token_body_mode: 'json',
        token_body: '********',
        token_body_configured: true,
      },
    })
    updateConnectorMock.mockResolvedValue({ id: 10 })
    const user = userEvent.setup()

    const body = await screen.findByLabelText('Token body')
    expect(body).toHaveValue('')
    expect(body).toHaveAttribute('placeholder', expect.stringContaining('********'))
    expect(screen.getByTestId('token-body-saved-hint')).toHaveTextContent(/hidden/i)

    // Untouched: blank is sent, which the server reads as "keep the stored body".
    await user.click(screen.getByRole('button', { name: 'Save', exact: true }))
    await waitFor(() => expect(updateConnectorMock).toHaveBeenCalledTimes(1))
    expect(updateConnectorMock.mock.calls[0][1].token_body).toBe('')

    // A newly typed body replaces it.
    updateConnectorMock.mockClear()
    fireEvent.change(body, { target: { value: '{"vendor_key": "typed-new"}' } })
    await user.click(screen.getByRole('button', { name: 'Save', exact: true }))
    await waitFor(() => expect(updateConnectorMock).toHaveBeenCalledTimes(1))
    expect(updateConnectorMock.mock.calls[0][1].token_body).toBe('{"vendor_key": "typed-new"}')
  })
})

describe('ConnectorDetailPage saved options and unsaved changes', () => {
  const row = {
    id: 7, name: 'Session', description: '', status: 'STOPPED', connector_type: 'generic_http',
    source_type: 'HTTP_API_POLLING', source_id: 11, stream_count: 0, host: 'https://a.test', base_url: 'https://a.test',
    verify_ssl: true, http_proxy: null, common_headers: {}, auth_type: 'session_login',
    auth: {
      auth_type: 'session_login', login_path: '/login', login_username: 'u', login_password_configured: true,
      preflight_enabled: true, preflight_path: '/pre', preflight_headers: { 'X-Pre': 'p1' },
      login_query_params: { state: '{{csrf_token}}' },
      csrf_extract: { enabled: true, source: 'body', name: 'csrf_token', extraction_mode: 'regex', pattern: 'x' },
    },
  }

  it('shows the stored Session login options, tests with them and clears them (F-2807)', async () => {
    fetchConnectorByIdMock.mockResolvedValue(row)
    updateConnectorMock.mockResolvedValue({})
    runConnectorAuthTestMock.mockResolvedValue({ ok: true, auth_type: 'SESSION_LOGIN' })
    const user = userEvent.setup()
    render(
      <MemoryRouter initialEntries={['/connectors/7']}>
        <Routes><Route path="/connectors/:connectorId" element={<ConnectorDetailPage />} /></Routes>
      </MemoryRouter>,
    )
    expect(await screen.findByLabelText('Enable preflight request')).toBeChecked()
    expect(screen.getByLabelText('Enable token extraction rule')).toBeChecked()
    const query = screen.getByLabelText('Login query params JSON')
    expect((query as HTMLTextAreaElement).value).toContain('{{csrf_token}}')

    await user.click(screen.getByRole('button', { name: /Test Authentication/i }))
    await waitFor(() => expect(runConnectorAuthTestMock).toHaveBeenCalled())
    expect(runConnectorAuthTestMock.mock.calls.at(-1)?.[0].inline_flat_source).toMatchObject({
      preflight_enabled: true, preflight_path: '/pre', preflight_headers: { 'X-Pre': 'p1' },
      login_query_params: { state: '{{csrf_token}}' },
    })

    fireEvent.change(query, { target: { value: '{}' } })
    await user.click(screen.getByLabelText('Enable preflight request'))
    await user.click(screen.getByLabelText('Enable token extraction rule'))
    await user.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(updateConnectorMock).toHaveBeenCalled())
    expect(updateConnectorMock.mock.calls.at(-1)?.[1]).toMatchObject({
      preflight_enabled: false, login_query_params: {}, csrf_extract: null,
    })
    updateConnectorMock.mockReset()
    runConnectorAuthTestMock.mockReset()
  })

  it('asks before leaving or reloading loses a change, and not after Save (F-2846)', async () => {
    fetchConnectorByIdMock.mockResolvedValue(row)
    updateConnectorMock.mockResolvedValue({})
    const user = userEvent.setup()
    const router = createMemoryRouter(
      [
        { path: '/streams', element: <p>Streams list</p> },
        {
          path: '/connectors/:connectorId',
          element: <DataRouterEnabledContext.Provider value><ConnectorDetailPage /></DataRouterEnabledContext.Provider>,
        },
      ],
      { initialEntries: ['/streams', '/connectors/7'], initialIndex: 1 },
    )
    const reloadAsks = () => {
      const event = new Event('beforeunload', { cancelable: true })
      window.dispatchEvent(event)
      return event.defaultPrevented
    }
    render(<RouterProvider router={router} />)
    await user.type(await screen.findByLabelText('Description'), 'x')
    expect(reloadAsks()).toBe(true)
    await act(async () => { await router.navigate('/streams') })
    expect(await screen.findByTestId('connector-discard-dialog')).toHaveTextContent('Discard the changes to this Connector?')
    await user.click(screen.getByRole('button', { name: 'Keep editing' }))
    expect(screen.getByLabelText('Description')).toHaveValue('x')
    await act(async () => { await router.navigate(-1) })
    expect(await screen.findByTestId('connector-discard-dialog')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Keep editing' }))
    await user.click(screen.getByRole('button', { name: 'Save' }))
    expect(await screen.findByText('Saved.')).toBeInTheDocument()
    expect(reloadAsks()).toBe(false)
    await act(async () => { await router.navigate(-1) })
    expect(await screen.findByText('Streams list')).toBeInTheDocument()
    updateConnectorMock.mockReset()
  })
})
