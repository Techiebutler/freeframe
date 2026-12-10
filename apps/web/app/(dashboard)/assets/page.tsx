'use client'

import * as React from 'react'
import useSWR from 'swr'
import { FolderOpen, Film, Image as ImageIcon, Music, Clock, Users, AtSign, UserCheck } from 'lucide-react'
import { cn } from '@/lib/utils'
import { api } from '@/lib/api'
import { useT } from '@/lib/i18n/use-t'
import type { MessageKey } from '@/lib/i18n/translate'
import { AssetGrid } from '@/components/projects/asset-grid'
import type { Asset } from '@/types'

type AssetFilter = 'all' | 'owned' | 'shared' | 'mentioned' | 'assigned' | 'due_soon'

interface FilterOption {
  value: AssetFilter
  labelKey: MessageKey
  icon: React.ElementType
  apiParam: string | null
}

const FILTERS: FilterOption[] = [
  { value: 'all', labelKey: 'projects.assets.filterAll', icon: FolderOpen, apiParam: null },
  { value: 'owned', labelKey: 'projects.assets.filterOwned', icon: UserCheck, apiParam: 'owned' },
  { value: 'shared', labelKey: 'projects.assets.filterShared', icon: Users, apiParam: 'shared' },
  { value: 'mentioned', labelKey: 'projects.assets.filterMentioned', icon: AtSign, apiParam: 'mentioned' },
  { value: 'assigned', labelKey: 'projects.assets.filterAssigned', icon: UserCheck, apiParam: 'assigned' },
  { value: 'due_soon', labelKey: 'projects.assets.filterDueSoon', icon: Clock, apiParam: 'due_soon' },
]

function buildKey(filter: AssetFilter): string {
  const opt = FILTERS.find((f) => f.value === filter)!
  return opt.apiParam ? `/me/assets?filter=${opt.apiParam}` : '/me/assets'
}

export default function AssetsPage() {
  const t = useT()
  const [activeFilter, setActiveFilter] = React.useState<AssetFilter>('all')

  const swrKey = buildKey(activeFilter)

  const { data: assets, isLoading } = useSWR<Asset[]>(
    swrKey,
    () => api.get<Asset[]>(swrKey),
    { keepPreviousData: true },
  )

  return (
    <div className="flex h-full">
      {/* Left filter sidebar */}
      <div className="w-[200px] shrink-0 border-r border-border p-3 space-y-1">
        <p className="px-2 pb-1 text-[11px] font-medium uppercase tracking-wider text-text-tertiary">
          {t('projects.assets.filters')}
        </p>
        {FILTERS.map((f) => {
          const Icon = f.icon
          const isActive = activeFilter === f.value
          return (
            <button
              key={f.value}
              onClick={() => setActiveFilter(f.value)}
              className={cn(
                'flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-[13px] transition-colors',
                isActive
                  ? 'bg-bg-hover text-text-primary font-medium'
                  : 'text-text-secondary hover:bg-bg-hover/50 hover:text-text-primary',
              )}
            >
              <Icon className="h-4 w-4 shrink-0" strokeWidth={1.5} />
              <span className="truncate">{t(f.labelKey)}</span>
            </button>
          )
        })}
      </div>

      {/* Main content */}
      <div className="flex-1 overflow-y-auto p-5">
        {/* Header row */}
        <div className="mb-5">
          <h1 className="text-base font-semibold text-text-primary">
            {t(FILTERS.find((f) => f.value === activeFilter)?.labelKey ?? 'projects.assets.myAssets')}
          </h1>
          <p className="mt-0.5 text-[13px] text-text-tertiary">
            {activeFilter === 'all'
              ? t('projects.assets.descriptionAll')
              : activeFilter === 'owned'
                ? t('projects.assets.descriptionOwned')
                : activeFilter === 'shared'
                  ? t('projects.assets.descriptionShared')
                  : activeFilter === 'due_soon'
                    ? t('projects.assets.descriptionDueSoon')
                    : t('projects.assets.descriptionFiltered')}
          </p>
        </div>

        {/* Asset grid */}
        <AssetGrid
          assets={assets ?? []}
          projectId=""
          isLoading={isLoading}
        />

        {/* Empty state */}
        {!isLoading && assets?.length === 0 && (
          <div className="flex flex-col items-center justify-center py-20 gap-4">
            <div className="flex h-14 w-14 items-center justify-center rounded-2xl bg-bg-tertiary">
              <FolderOpen className="h-7 w-7 text-text-tertiary" strokeWidth={1.5} />
            </div>
            <div className="text-center space-y-1">
              <p className="text-sm font-medium text-text-primary">{t('projects.assets.noAssetsFound')}</p>
              <p className="text-[13px] text-text-tertiary max-w-[280px]">
                {activeFilter === 'all'
                  ? t('projects.assets.emptyAll')
                  : t('projects.assets.emptyFiltered')}
              </p>
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
