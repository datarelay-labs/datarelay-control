import type { ReactNode } from 'react'
import { cn } from '../../lib/utils'

/** Keeps the field name visible after the placeholder is gone. The control keeps its own accessible name. */
export function CaptionedField({ caption, className, children }: { caption: string; className?: string; children: ReactNode }) {
  return (
    <label className={cn('flex min-w-0 flex-col gap-1', className)}>
      <span aria-hidden className="text-[12px] font-medium text-slate-700 dark:text-slate-200">
        {caption}
      </span>
      {children}
    </label>
  )
}
