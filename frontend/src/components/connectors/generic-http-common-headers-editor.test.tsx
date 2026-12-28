import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { describe, expect, it } from 'vitest'
import { GenericHttpCommonHeadersEditor } from './generic-http-common-headers-editor'

function Host({ initial }: { initial: Record<string, string> }) {
  const [value, setValue] = useState(initial)
  return (
    <>
      <GenericHttpCommonHeadersEditor value={value} onChange={setValue} />
      <button type="button" onClick={() => setValue({ Imported: 'yes' })}>Import</button>
      <p data-testid="value">{JSON.stringify(value)}</p>
    </>
  )
}

describe('GenericHttpCommonHeadersEditor (F-2803)', () => {
  it('adds an empty row that can be filled in, also from no rows', async () => {
    const user = userEvent.setup()
    render(<Host initial={{}} />)
    await user.click(screen.getByRole('button', { name: 'Add header' }))
    await user.click(screen.getByRole('button', { name: 'Add header' }))
    await user.type(screen.getByLabelText('Header 2 value'), 'two')
    expect(screen.getByRole('status')).toHaveTextContent('A header without a name is not saved.')
    await user.type(screen.getByLabelText('Header 2 name'), 'X-Two')
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    await user.type(screen.getByLabelText('Header 1 name'), 'X-One')
    expect(screen.getByTestId('value')).toHaveTextContent('{"X-One":"","X-Two":"two"}')
  })

  it('removes a row and shows headers that change from outside', async () => {
    const user = userEvent.setup()
    render(<Host initial={{ A: '1', B: '2' }} />)
    await user.click(screen.getByRole('button', { name: 'Remove header 1' }))
    expect(screen.getByTestId('value')).toHaveTextContent('{"B":"2"}')
    await user.click(screen.getByRole('button', { name: 'Import' }))
    expect(screen.getByLabelText('Header 1 name')).toHaveValue('Imported')
    expect(screen.queryByLabelText('Header 2 name')).not.toBeInTheDocument()
  })
})
