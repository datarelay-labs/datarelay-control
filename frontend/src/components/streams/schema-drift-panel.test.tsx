import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import * as api from '../../api/gdcSchemaDrift'
import { SchemaDriftPanel } from './schema-drift-panel'

const finding: api.SchemaFieldDriftFinding = {
  id: 9, field_path: '$.geo_country', category: 'field_added', status: 'open',
  first_detected_at: '2026-11-14T08:09:20Z', last_confirmed_at: '2026-11-14T08:10:20Z',
}
const response = (findings: api.SchemaFieldDriftFinding[], status: api.SchemaDriftStatusFilter): api.StreamSchemaFieldDriftsResponse => ({
  stream_id: 7, drift_detection_enabled: true, baseline_established: true,
  baseline_established_at: null, baseline_path_count: 2, baseline_version: 1,
  baseline_reset_at: null, status_filter: status, findings, finding_count: findings.length,
})
describe('Schema drift operator evidence', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    vi.spyOn(api, 'fetchStreamSchemaFieldDriftsSummary').mockResolvedValue(null)
  })
  it('shows field details, acknowledges and reloads historical findings', async () => {
    const user = userEvent.setup()
    const list = vi.spyOn(api, 'fetchStreamSchemaFieldDrifts')
      .mockResolvedValueOnce(response([finding], 'open'))
      .mockResolvedValueOnce(response([], 'open'))
      .mockResolvedValueOnce(response([{ ...finding, status: 'acknowledged' }], 'acknowledged'))
    const acknowledge = vi.spyOn(api, 'acknowledgeSchemaFieldDrift').mockResolvedValue({ id: 9, status: 'acknowledged' })
    render(<SchemaDriftPanel streamId={7} canOperate />)
    expect(await screen.findByText('$.geo_country')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Acknowledge' }))
    await waitFor(() => expect(acknowledge).toHaveBeenCalledWith(7, 9))
    expect(await screen.findByText('No findings for this status.')).toBeInTheDocument()
    await user.selectOptions(screen.getByLabelText('Finding status'), 'acknowledged')
    expect(await screen.findByText('$.geo_country')).toBeInTheDocument()
    expect(list).toHaveBeenLastCalledWith(7, 'acknowledged')
    expect(screen.getByRole('button', { name: 'Acknowledge' })).toBeDisabled()
  })
  it('does not present an unavailable API as zero findings or offer viewer mutations', async () => {
    vi.spyOn(api, 'fetchStreamSchemaFieldDrifts').mockResolvedValue(null)
    render(<SchemaDriftPanel streamId={7} canOperate={false} />)
    expect(await screen.findByText('Findings unavailable.')).toBeInTheDocument()
    expect(screen.queryByText('No findings for this status.')).not.toBeInTheDocument()
    expect(screen.queryByTestId('schema-drift-reset-baseline')).not.toBeInTheDocument()
  })
})
