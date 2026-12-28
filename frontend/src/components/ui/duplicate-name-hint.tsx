import { useEffect, useRef, useState } from 'react'

type NamedRow = { id: number; name?: string | null }

/** Says before saving that the name is taken. It does not block: existing duplicates stay valid (F-2706, F-2724). */
export function DuplicateNameHint({
  kind,
  name,
  load,
}: {
  kind: 'Connector' | 'Stream'
  name: string
  load: () => Promise<ReadonlyArray<NamedRow> | null>
}) {
  const [rows, setRows] = useState<ReadonlyArray<NamedRow>>([])
  const loadRef = useRef(load)
  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const loaded = await loadRef.current()
        if (!cancelled && Array.isArray(loaded)) setRows(loaded)
      } catch {
        // Only a hint: without the list there is nothing to compare with.
      }
    })()
    return () => {
      cancelled = true
    }
  }, [])

  const wanted = name.trim().toLowerCase()
  const same = wanted ? rows.filter((row) => (row.name ?? '').trim().toLowerCase() === wanted) : []
  if (same.length === 0) return null
  return (
    <p
      role="status"
      data-testid="duplicate-name-hint"
      className="rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-[12px] text-amber-900 dark:text-amber-100"
    >
      A {kind} named "{name.trim()}" already exists ({same.map((row) => `#${row.id}`).join(', ')}). You can keep the name, but
      lists then show {kind}s that look the same.
    </p>
  )
}
