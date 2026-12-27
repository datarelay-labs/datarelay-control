import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import * as classificationApi from '../../api/gdcRouteClassification'
import * as policyApi from '../../api/gdcRoutePolicy'
import { ClassificationPanel } from './classification-panel'
import { PolicyPanel } from './policy-panel'

const base = {
  route_id: 10, stream_id: 4, persisted_source: 'stream' as const, fallback_used: true, rule_count: 0,
  processing_status: 'Overridden' as const, message: '',
}

describe('Route editor shows the overrides in force (F-2843)', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    vi.spyOn(classificationApi, 'fetchRouteClassificationRules').mockResolvedValue({ rules: [] } as never)
    vi.spyOn(policyApi, 'fetchRoutePolicyRules').mockResolvedValue({ rules: [] } as never)
  })

  it('names the level and the delivery behavior with a link to where they are set', async () => {
    vi.spyOn(classificationApi, 'fetchRouteClassificationEffective').mockResolvedValue({ ...base, override_level: 'RESTRICTED' })
    vi.spyOn(policyApi, 'fetchRoutePolicyEffective').mockResolvedValue({ ...base, override_delivery_behavior: 'quarantine' })
    render(<MemoryRouter><ClassificationPanel streamId={4} routeId={10} /><PolicyPanel streamId={4} routeId={10} /></MemoryRouter>)
    expect(await screen.findByTestId('classification-override-note')).toHaveTextContent('In force for this Route: RESTRICTED or higher')
    expect(await screen.findByTestId('policy-override-note')).toHaveTextContent(/In force for this Route: .*Quarantine/)
    for (const link of screen.getAllByRole('link', { name: 'Route Processing of the Data Flow' })) {
      expect(link).toHaveAttribute('href', '/streams/4/edit')
    }
  })

  it('says nothing about an override when there is none', async () => {
    vi.spyOn(classificationApi, 'fetchRouteClassificationEffective').mockResolvedValue(base)
    vi.spyOn(policyApi, 'fetchRoutePolicyEffective').mockResolvedValue(base)
    render(<MemoryRouter><ClassificationPanel streamId={4} routeId={10} /><PolicyPanel streamId={4} routeId={10} /></MemoryRouter>)
    expect(await screen.findByText('No policy rules.')).toBeInTheDocument()
    expect(screen.queryByTestId('classification-override-note')).not.toBeInTheDocument()
    expect(screen.queryByTestId('policy-override-note')).not.toBeInTheDocument()
  })
})
