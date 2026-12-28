import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { RouteClassificationOverridesSection } from './route-classification-overrides-section'
import type { WizardRouteDraft } from './wizard-state'

const draft = { key: 'r1', destinationId: 1 } as WizardRouteDraft
const floor = { key: 'f1', routeDraftKey: 'r1', classificationLevel: 'RESTRICTED', enabled: true } as never

describe('RouteClassificationOverridesSection', () => {
  it('does not add a second, hidden floor for the same Route (F-FUE1-04)', () => {
    const onChange = vi.fn()
    const { rerender } = render(
      <RouteClassificationOverridesSection
        state={{ routeClassificationOverrides: [floor] }}
        routeDrafts={[draft]}
        onChange={onChange}
      />,
    )
    expect(screen.getByTestId('route-classification-override-add')).toBeDisabled()

    rerender(
      <RouteClassificationOverridesSection
        state={{ routeClassificationOverrides: [] }}
        routeDrafts={[draft]}
        onChange={onChange}
      />,
    )
    fireEvent.click(screen.getByTestId('route-classification-override-add'))
    expect(onChange).toHaveBeenCalledTimes(1)
    expect(onChange.mock.calls[0][0].routeClassificationOverrides[0].routeDraftKey).toBe('r1')
  })
})
