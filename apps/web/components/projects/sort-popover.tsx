'use client'

import * as React from 'react'
import * as Popover from '@radix-ui/react-popover'
import { ArrowUpDown, Check } from 'lucide-react'
import { cn } from '@/lib/utils'
import { useViewStore, type SortKey, type SortDirection } from '@/stores/view-store'
import { useT } from '@/lib/i18n/use-t'
import type { MessageKey } from '@/lib/i18n/translate'

export interface SortOption<K extends string> {
  value: K
  /** A label as is; labelKey instead for one in the catalog. */
  label?: string
  labelKey?: MessageKey
  /** What each direction is called; alphabetical unless the option says otherwise. */
  directionLabels?: Record<SortDirection, MessageKey>
}

/** Date sorts read as time, not as letters. */
export const dateDirectionLabels: Record<SortDirection, MessageKey> = { asc: 'projects.sort.oldest', desc: 'projects.sort.newest' }
const alphabeticalDirectionLabels: Record<SortDirection, MessageKey> = { asc: 'projects.sort.aToZ', desc: 'projects.sort.zToA' }

const sortOptions: SortOption<SortKey>[] = [
  { value: 'custom', labelKey: 'projects.sort.custom' },
  { value: 'date', labelKey: 'projects.sort.date', directionLabels: dateDirectionLabels },
  { value: 'name', labelKey: 'common.name' },
  { value: 'status', labelKey: 'projects.sort.status' },
  { value: 'type', labelKey: 'projects.sort.type' },
]

export function SortPopover() {
  const { sortKey, setSortKey, sortDirection, toggleSortDirection } = useViewStore()

  return (
    <SortPopoverView
      options={sortOptions}
      sortKey={sortKey}
      sortDirection={sortDirection}
      onSortKeyChange={setSortKey}
      onToggleDirection={toggleSortDirection}
    />
  )
}

/** The "Sorted by" button and menu, for any set of sort options. Picking the
 *  active option again flips the direction. */
export function SortPopoverView<K extends string>({
  options,
  sortKey,
  sortDirection,
  onSortKeyChange,
  onToggleDirection,
}: {
  options: SortOption<K>[]
  sortKey: K
  sortDirection: SortDirection
  onSortKeyChange: (key: K) => void
  onToggleDirection: () => void
}) {
  const t = useT()
  const optionLabel = (o: SortOption<K> | undefined) => (o?.labelKey ? t(o.labelKey) : o?.label)
  const activeLabel = optionLabel(options.find((o) => o.value === sortKey)) ?? optionLabel(options[0])

  return (
    <Popover.Root>
      <Popover.Trigger asChild>
        <button className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-sm text-text-secondary hover:text-text-primary hover:bg-white/5 transition-colors">
          <ArrowUpDown className="h-4 w-4" />
          <span>{t('projects.sort.sortedBy')}</span>
          <span className="text-text-primary font-medium">{activeLabel}</span>
        </button>
      </Popover.Trigger>

      <Popover.Portal>
        <Popover.Content
          side="bottom"
          align="start"
          sideOffset={6}
          className="z-50 w-48 rounded-xl border border-white/10 bg-[#1a1a1f] shadow-2xl py-1.5
            data-[state=open]:animate-in data-[state=closed]:animate-out
            data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0
            data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95"
        >
          {options.map((opt) => (
            <button
              key={opt.value}
              onClick={() => {
                if (sortKey === opt.value) {
                  onToggleDirection()
                } else {
                  onSortKeyChange(opt.value)
                }
              }}
              className={cn(
                'flex w-full items-center gap-2 px-3 py-1.5 text-sm transition-colors',
                sortKey === opt.value
                  ? 'text-accent'
                  : 'text-text-secondary hover:text-text-primary hover:bg-white/5',
              )}
            >
              <span className="w-4 shrink-0">
                {sortKey === opt.value && <Check className="h-3.5 w-3.5" />}
              </span>
              {optionLabel(opt)}
              {sortKey === opt.value && (
                <span className="ml-auto text-xs text-text-tertiary">
                  {t((opt.directionLabels ?? alphabeticalDirectionLabels)[sortDirection])}
                </span>
              )}
            </button>
          ))}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  )
}
