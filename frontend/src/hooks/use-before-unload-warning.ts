import { useEffect } from 'react'

/** Reload and closing the tab cannot use an in-app dialog: the browser asks while `active`. */
export function useBeforeUnloadWarning(active: boolean) {
  useEffect(() => {
    if (!active) return
    const guard = (event: BeforeUnloadEvent) => {
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', guard)
    return () => window.removeEventListener('beforeunload', guard)
  }, [active])
}
