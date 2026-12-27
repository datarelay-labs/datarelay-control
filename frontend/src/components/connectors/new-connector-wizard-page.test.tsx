import { act, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { createMemoryRouter, MemoryRouter, RouterProvider } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { NewConnectorWizardPage } from './new-connector-wizard-page'
import { createConnector } from '../../api/gdcConnectors'
import { DataRouterEnabledContext } from '../../router/data-router-enabled'
import { clearTestSession, persistTestSession } from '../../lib/governance-rbac'
import { persistSession, readSession } from '../../auth/session'

vi.mock('../../api/gdcConnectors', () => ({
  createConnector: vi.fn(async () => ({ id: 1 })),
  fetchConnectorsList: vi.fn(async () => [{ id: 3, name: 'Existing' }]),
}))

describe('NewConnectorWizardPage', () => {
  it('says that the name is taken before saving, without blocking it (F-2706)', async () => {
    const user = userEvent.setup()
    render(<MemoryRouter><NewConnectorWizardPage /></MemoryRouter>)
    await user.type(screen.getByLabelText('Connector Name *'), 'existing')
    expect(await screen.findByTestId('duplicate-name-hint')).toHaveTextContent('already exists (#3)')
    expect(screen.getByRole('button', { name: 'Save Connector' })).toBeEnabled()
    await user.type(screen.getByLabelText('Connector Name *'), ' two')
    expect(screen.queryByTestId('duplicate-name-hint')).not.toBeInTheDocument()
  })

  it('asks before Back loses unsaved input, and not after saving (F-2775)', async () => {
    const user = userEvent.setup()
    const page = <DataRouterEnabledContext.Provider value><NewConnectorWizardPage /></DataRouterEnabledContext.Provider>
    const router = createMemoryRouter(
      [
        { path: '/connectors', element: <p>Connector list</p> },
        { path: '/connectors/new', element: page },
        { path: '/connectors/1', element: <p>Saved connector</p> },
      ],
      { initialEntries: ['/connectors', '/connectors/new'], initialIndex: 1 },
    )
    render(<RouterProvider router={router} />)
    await user.type(screen.getByLabelText('Connector Name *'), 'Draft')
    await user.type(screen.getByLabelText('Host / Base URL *'), 'https://example.test')
    await act(async () => { await router.navigate(-1) })
    expect(await screen.findByTestId('connector-discard-dialog')).toHaveTextContent('Discard this new Connector?')
    await user.click(screen.getByRole('button', { name: 'Keep editing' }))
    expect(screen.getByLabelText('Connector Name *')).toHaveValue('Draft')
    await user.click(screen.getByRole('button', { name: 'Save Connector' }))
    expect(await screen.findByText('Saved connector')).toBeInTheDocument()
  })

  it('toggles auth fields by auth type', async () => {
    const user = userEvent.setup()
    render(
      <MemoryRouter>
        <NewConnectorWizardPage />
      </MemoryRouter>,
    )

    const select = screen.getByLabelText('Authentication Type')
    expect(screen.queryByLabelText('Basic Username')).not.toBeInTheDocument()

    await user.selectOptions(select, 'basic')
    expect(screen.getByLabelText('Basic Username')).toBeInTheDocument()
    expect(screen.getByLabelText('Basic Password')).toBeInTheDocument()

    await user.selectOptions(select, 'bearer')
    expect(screen.getByLabelText('Bearer Token')).toBeInTheDocument()

    await user.selectOptions(select, 'api_key')
    expect(screen.getByLabelText('API Key Name')).toBeInTheDocument()
    expect(screen.getByLabelText('API Key Value')).toBeInTheDocument()
    expect(screen.getByLabelText('API Key Location')).toBeInTheDocument()

    await user.selectOptions(select, 'vendor_jwt_exchange')
    expect(screen.getByLabelText('User ID')).toBeInTheDocument()
    expect(screen.getByLabelText('API Key')).toBeInTheDocument()
    expect(screen.getByLabelText('Token exchange URL')).toBeInTheDocument()
  })

  it.each([
    ['basic_user_password', [['User ID', 'test-user'], ['Token exchange password', 'test-password']]],
    ['basic_client_secret', [['Token client ID', 'test-client'], ['Token client secret', 'test-secret']]],
    ['bearer', [['Token exchange bearer token', 'test-token']]],
    ['api_key_header', [['Token API key name', 'X-Test-Key'], ['Token API key value', 'test-key']]],
    ['api_key_query', [['Token API key name', 'test_key'], ['Token API key value', 'test-key']]],
    ['none', []],
  ] as const)('allows saving vendor token mode %s without unrelated credentials', async (mode, fields) => {
    vi.mocked(createConnector).mockClear()
    const user = userEvent.setup()
    render(<MemoryRouter><NewConnectorWizardPage onCreated={vi.fn()} /></MemoryRouter>)
    await user.type(screen.getByLabelText('Connector Name *'), 'Vendor fixture')
    await user.type(screen.getByLabelText('Host / Base URL *'), 'https://example.test')
    await user.selectOptions(screen.getByLabelText('Authentication Type'), 'vendor_jwt_exchange')
    await user.click(screen.getByText('Advanced Token Exchange Options'))
    await user.selectOptions(screen.getByLabelText('Token auth mode'), mode)
    expect(screen.queryByLabelText('API Key', { exact: true })).not.toBeInTheDocument()
    for (const [label, value] of fields) await user.type(screen.getByLabelText(label, { exact: true }), value)
    await user.click(screen.getByRole('button', { name: 'Save Connector' }))
    expect(createConnector).toHaveBeenCalledWith(expect.objectContaining({ token_auth_mode: mode }))
  })

  it('saves the Test path typed in the create form with the new connector (BFS F-004)', async () => {
    vi.mocked(createConnector).mockClear()
    const user = userEvent.setup()
    render(<MemoryRouter><NewConnectorWizardPage onCreated={vi.fn()} /></MemoryRouter>)
    await user.type(screen.getByLabelText('Connector Name *'), 'Path fixture')
    await user.type(screen.getByLabelText('Host / Base URL *'), 'https://example.test')
    const testPath = screen.getByLabelText('Test path')
    await user.clear(testPath)
    await user.type(testPath, '/no-auth/events')
    await user.click(screen.getByRole('button', { name: 'Save Connector' }))
    expect(createConnector).toHaveBeenCalledWith(expect.objectContaining({ auth_test_path: '/no-auth/events' }))
  })

  it('completes contextual Connector creation without losing the parent Wizard', async () => {
    const user = userEvent.setup()
    const onCreated = vi.fn()
    const onCancel = vi.fn()
    render(
      <MemoryRouter>
        <NewConnectorWizardPage onCreated={onCreated} onCancel={onCancel} />
      </MemoryRouter>,
    )
    await user.type(screen.getByLabelText('Connector Name *'), 'Inline source')
    await user.type(screen.getByLabelText('Host / Base URL *'), 'https://example.net')
    await user.click(screen.getByRole('button', { name: 'Save Connector' }))
    expect(onCreated).toHaveBeenCalledWith(1)
    expect(onCancel).not.toHaveBeenCalled()
  })

  it('returns to the parent on contextual cancel', async () => {
    const user = userEvent.setup()
    const onCancel = vi.fn()
    render(
      <MemoryRouter>
        <NewConnectorWizardPage onCancel={onCancel} />
      </MemoryRouter>,
    )
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(onCancel).toHaveBeenCalledOnce()
  })

  it('shows remote file source option', async () => {
    const user = userEvent.setup()
    render(
      <MemoryRouter>
        <NewConnectorWizardPage />
      </MemoryRouter>,
    )
    await user.click(screen.getByRole('radio', { name: /Remote file polling \(SFTP/i }))
    expect(screen.getByLabelText('Protocol')).toBeInTheDocument()
    expect(screen.getByLabelText('Host *')).toBeInTheDocument()
  })

  it('does not present a malformed Connector create response as an accepted saved resource', async () => {
    vi.mocked(createConnector).mockResolvedValueOnce({ id: 0 } as Awaited<ReturnType<typeof createConnector>>)
    const user = userEvent.setup()
    const onCreated = vi.fn()
    render(<MemoryRouter><NewConnectorWizardPage onCreated={onCreated} /></MemoryRouter>)
    await user.type(screen.getByLabelText('Connector Name *'), 'Unverified source')
    await user.type(screen.getByLabelText('Host / Base URL *'), 'https://example.net')
    await user.click(screen.getByRole('button', { name: 'Save Connector' }))
    expect(await screen.findByText(/Connector creation response could not be verified/i)).toBeInTheDocument()
    expect(onCreated).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: 'Save Connector' })).toBeEnabled()
  })

  describe('API key connector save (F-002)', () => {
    async function fillBasics(user: ReturnType<typeof userEvent.setup>) {
      await user.type(screen.getByLabelText('Connector Name *'), 'Keyed source')
      await user.type(screen.getByLabelText('Host / Base URL *'), 'https://example.net')
      await user.selectOptions(screen.getByLabelText('Authentication Type'), 'api_key')
    }

    it('commits the displayed default API Key Location so Save is accepted without touching the select', async () => {
      vi.mocked(createConnector).mockClear()
      const user = userEvent.setup()
      const onCreated = vi.fn()
      render(<MemoryRouter><NewConnectorWizardPage onCreated={onCreated} /></MemoryRouter>)
      await fillBasics(user)
      expect(screen.getByLabelText('API Key Location')).toHaveValue('headers')
      await user.type(screen.getByLabelText('API Key Name'), 'X-Api-Key')
      await user.type(screen.getByLabelText('API Key Value'), 'abc123')
      await user.click(screen.getByRole('button', { name: 'Save Connector' }))

      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(createConnector).toHaveBeenCalledWith(
        expect.objectContaining({ auth_type: 'api_key', api_key_location: 'headers', api_key_name: 'X-Api-Key' }),
      )
      expect(onCreated).toHaveBeenCalledWith(1)
    })

    it('keeps the operator-chosen query_params location', async () => {
      vi.mocked(createConnector).mockClear()
      const user = userEvent.setup()
      render(<MemoryRouter><NewConnectorWizardPage onCreated={vi.fn()} /></MemoryRouter>)
      await fillBasics(user)
      await user.selectOptions(screen.getByLabelText('API Key Location'), 'query_params')
      await user.type(screen.getByLabelText('API Key Name'), 'api_key')
      await user.type(screen.getByLabelText('API Key Value'), 'abc123')
      await user.click(screen.getByRole('button', { name: 'Save Connector' }))
      expect(createConnector).toHaveBeenCalledWith(expect.objectContaining({ api_key_location: 'query_params' }))
    })

    it('shows a validation error beside Save, focused, instead of at the top of the form', async () => {
      Element.prototype.scrollIntoView = vi.fn()
      const user = userEvent.setup()
      render(<MemoryRouter><NewConnectorWizardPage onCreated={vi.fn()} /></MemoryRouter>)
      await fillBasics(user)
      await user.click(screen.getByRole('button', { name: 'Save Connector' }))

      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('API key name and value are required.')
      expect(alert).toHaveFocus()
      const save = screen.getByRole('button', { name: 'Save Connector' })
      const authFields = screen.getByLabelText('API Key Name')
      // Document order: auth fields, then the error, then the Save action.
      expect(authFields.compareDocumentPosition(alert) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
      expect(alert.compareDocumentPosition(save) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
      expect(Element.prototype.scrollIntoView).toHaveBeenCalled()
    })
  })

  it('shows a rejected save without the HTTP status or internal error code (F-004)', async () => {
    Element.prototype.scrollIntoView = vi.fn()
    vi.mocked(createConnector).mockRejectedValueOnce(
      new Error('422: [CONNECTOR_VALIDATION_FAILED] Login base URL must not include a path.'),
    )
    const user = userEvent.setup()
    render(<MemoryRouter><NewConnectorWizardPage onCreated={vi.fn()} /></MemoryRouter>)
    await user.type(screen.getByLabelText('Connector Name *'), 'Session source')
    await user.type(screen.getByLabelText('Host / Base URL *'), 'https://example.net')
    await user.click(screen.getByRole('button', { name: 'Save Connector' }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Login base URL must not include a path.')
    expect(alert.textContent).not.toMatch(/422|CONNECTOR_VALIDATION_FAILED/)
  })

  it('shows required validation before save', async () => {
    const user = userEvent.setup()
    render(
      <MemoryRouter>
        <NewConnectorWizardPage />
      </MemoryRouter>,
    )
    await user.click(screen.getByRole('button', { name: 'Save Connector' }))
    expect(screen.getByText(/Connector name is required/i)).toBeInTheDocument()
  })
})


describe('NewConnectorWizardPage Webhook Receiver surface', () => {
  afterEach(() => {
    clearTestSession()
    vi.clearAllMocks()
  })

  it('does not show outbound HTTP auth-test guidance for an inbound Webhook Receiver', async () => {
    persistTestSession('OPERATOR')
    const user = userEvent.setup()
    render(
      <MemoryRouter>
        <NewConnectorWizardPage />
      </MemoryRouter>,
    )

    await user.click(screen.getByRole('radio', { name: 'Webhook Receiver' }))

    expect(screen.getByRole('heading', { name: 'Webhook Receiver' })).toBeInTheDocument()
    expect(screen.queryByText('Auth Test Request')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Test Authentication' })).not.toBeInTheDocument()
    expect(screen.queryByPlaceholderText('/connect/api/v1/alerts')).not.toBeInTheDocument()
  })
})


describe('NewConnectorWizardPage effective creation authority', () => {
  beforeEach(() => vi.clearAllMocks())
  afterEach(() => {
    clearTestSession()
    vi.clearAllMocks()
  })

  it.each(['VIEWER', 'GOVERNANCE_AUDITOR'] as const)(
    'does not expose Connector creation to direct-link read-only %s',
    (role) => {
      persistTestSession(role)
      render(<MemoryRouter><NewConnectorWizardPage /></MemoryRouter>)
      expect(screen.getByText('Connector creation is not available for your account.')).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Save Connector' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Test Authentication' })).not.toBeInTheDocument()
      expect(createConnector).not.toHaveBeenCalled()
    },
  )

  it('switches to no-write state after an Operator capability downgrade', () => {
    persistTestSession('OPERATOR')
    render(<MemoryRouter><NewConnectorWizardPage /></MemoryRouter>)
    expect(screen.getByRole('button', { name: 'Save Connector' })).toBeInTheDocument()
    const session = readSession()!
    act(() => persistSession({
      ...session,
      user: { ...session.user, capabilities: {
        ...session.user.capabilities, workspace_mutations: false, validation_mutations: false,
      } },
    }))
    expect(screen.getByText('Connector creation is not available for your account.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save Connector' })).not.toBeInTheDocument()
    expect(createConnector).not.toHaveBeenCalled()
  })
})
