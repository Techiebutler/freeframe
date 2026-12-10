'use client'

import * as React from 'react'
import { cn } from '@/lib/utils'
import { useT } from '@/lib/i18n/use-t'
import type { MessageKey } from '@/lib/i18n/translate'
import type { AssetStatus } from '@/types'

interface BadgeProps {
  status: AssetStatus
  className?: string
}

const statusConfig: Record<AssetStatus, { labelKey: MessageKey; dot: string; bg: string; text: string }> = {
  draft: {
    labelKey: 'workspace.status.draft',
    dot: 'bg-text-tertiary',
    bg: 'bg-bg-tertiary',
    text: 'text-text-secondary',
  },
  in_review: {
    labelKey: 'workspace.status.in_review',
    dot: 'bg-status-warning',
    bg: 'bg-status-warning/10',
    text: 'text-status-warning',
  },
  approved: {
    labelKey: 'workspace.status.approved',
    dot: 'bg-status-success',
    bg: 'bg-status-success/10',
    text: 'text-status-success',
  },
  rejected: {
    labelKey: 'workspace.status.rejected',
    dot: 'bg-status-error',
    bg: 'bg-status-error/10',
    text: 'text-status-error',
  },
  archived: {
    labelKey: 'workspace.status.archived',
    dot: 'bg-text-tertiary',
    bg: 'bg-bg-secondary',
    text: 'text-text-tertiary',
  },
}

export function Badge({ status, className }: BadgeProps) {
  const t = useT()
  const config = statusConfig[status]
  return (
    <span
      className={cn(
        'inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-2xs font-medium',
        config.bg,
        config.text,
        className,
      )}
    >
      <span className={cn('h-1.5 w-1.5 rounded-full', config.dot)} />
      {t(config.labelKey)}
    </span>
  )
}
