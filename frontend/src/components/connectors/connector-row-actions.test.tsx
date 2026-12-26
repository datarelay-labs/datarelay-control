import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ConnectorDashboardRow } from '../../lib/connector-operational-health'
import { clearTestSession, persistTestSession } from '../../lib/governance-rbac'
import { ConnectorRowActions } from './connector-row-actions'

async function openMenu(connectorType: string) {
  const user = userEvent.setup()
  const row = { id: 7, name: 'Inbound', connector_type: connectorType } as unknown as ConnectorDashboardRow
  render(
    <MemoryRouter>
      <ConnectorRowActions row={row} onAuthCheckComplete={vi.fn()} onDelete={vi.fn()} />
    </MemoryRouter>,
  )
  await user.click(screen.getByRole('button', { name: 'Actions for connector Inbound' }))
}

describe('connector row actions (BFS F-203)', () => {
  afterEach(() => clearTestSession())

  it('offers Test Auth for a polled connector', async () => {
    persistTestSession('ADMINISTRATOR')
    await openMenu('generic_http')
    expect(screen.getByRole('menuitem', { name: 'Test Auth' })).toBeInTheDocument()
  })

  it('does not offer an outbound auth test for a Webhook Receiver', async () => {
    persistTestSession('ADMINISTRATOR')
    await openMenu('webhook_receiver')
    expect(screen.queryByRole('menuitem', { name: 'Test Auth' })).not.toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: 'View Streams' })).toBeInTheDocument()
  })
})
