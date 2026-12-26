import { createContext } from 'react'

/** Destination names by id, so that Route pickers name the Destination instead of its number. */
export const WizardDestinationNamesContext = createContext<ReadonlyMap<number, string>>(new Map())

export function wizardRouteLabel(index: number, destinationId: number, names: ReadonlyMap<number, string>): string {
  return `Route ${index + 1} (${names.get(destinationId)?.trim() || `dest #${destinationId}`})`
}
