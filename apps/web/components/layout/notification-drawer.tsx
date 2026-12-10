'use client'

import * as React from 'react'
import {
  Bell,
  AtSign,
  UserCheck,
  MessageSquare,
  CheckCircle,
  X,
  Settings,
} from 'lucide-react'
import Link from 'next/link'
import { withBasePath } from '@/lib/base-path'
import { useNotificationStore } from '@/stores/notification-store'
import { formatRelativeTime } from '@/lib/utils'
import { cn } from '@/lib/utils'
import { useT, type TFunction } from '@/lib/i18n/use-t'
import type { MessageKey } from '@/lib/i18n/translate'
import type { Notification, NotificationType } from '@/types'

const notificationIcons: Record<NotificationType, React.ElementType> = {
  mention: AtSign,
  assignment: UserCheck,
  due_soon: UserCheck,
  comment: MessageSquare,
  approval: CheckCircle,
}

/** What an approval notification says for each verdict value in `detail`. */
const VERDICT_PHRASES = new Map<string, MessageKey>([
  ['approved', 'workspace.notifications.verdictApproved'],
  ['changes_requested', 'workspace.notifications.verdictChangesRequested'],
  ['rejected', 'workspace.notifications.verdictRejected'],
])

function getNotificationText(n: Notification, t: TFunction): { title: string; subtitle: string | null } {
  const actor = n.actor_name
    ? (n.actor_is_guest ? t('workspace.notifications.guestActor', { name: n.actor_name }) : n.actor_name)
    : t('workspace.notifications.someone')
  const asset = n.asset_name || t('workspace.notifications.anAsset')
  switch (n.type) {
    case 'mention':
      return { title: t('workspace.notifications.mentioned', { actor, asset }), subtitle: n.comment_preview || null }
    case 'comment':
      return { title: t('workspace.notifications.commented', { actor, asset }), subtitle: n.comment_preview || null }
    case 'assignment':
      return { title: t('workspace.notifications.assigned', { actor, asset }), subtitle: null }
    case 'approval': {
      // A verdict stores its own actor, and the stored name already carries
      // "(guest)" for a guest, so the name is used as it is.
      const verdict = n.detail ? VERDICT_PHRASES.get(n.detail) : undefined
      if (verdict) return { title: t(verdict, { actor: n.actor_name || t('workspace.notifications.someone'), asset }), subtitle: null }
      return { title: t('workspace.notifications.approvalUpdated', { actor, asset }), subtitle: null }
    }
    case 'due_soon':
      return { title: t('workspace.notifications.dueSoon', { asset }), subtitle: null }
    default:
      return { title: t('workspace.notifications.new'), subtitle: null }
  }
}

function NotificationItem({ notification, onClose }: { notification: Notification; onClose: () => void }) {
  const { markAsRead } = useNotificationStore()
  const t = useT()
  const Icon = notificationIcons[notification.type]
  const { title, subtitle } = getNotificationText(notification, t)

  function handleClick() {
    if (!notification.read) markAsRead(notification.id)
    // Navigate to asset if possible
    if (notification.project_id && notification.asset_id) {
      const qs = notification.comment_id ? `?commentId=${notification.comment_id}` : ''
      window.location.href = withBasePath(
        `/projects/${notification.project_id}/assets/${notification.asset_id}${qs}`,
      )
      onClose()
    }
  }

  return (
    <button
      onClick={handleClick}
      className={cn(
        'flex w-full items-start gap-3 rounded-lg px-3 py-2.5 text-left transition-colors hover:bg-bg-hover',
        !notification.read && 'bg-bg-secondary',
      )}
    >
      <div
        className={cn(
          'flex h-7 w-7 shrink-0 items-center justify-center rounded-full mt-0.5',
          notification.type === 'mention' && 'bg-accent-muted text-text-primary',
          notification.type === 'approval' && 'bg-status-success/15 text-status-success',
          notification.type === 'comment' && 'bg-bg-tertiary text-text-secondary',
          (notification.type === 'assignment' || notification.type === 'due_soon') &&
            'bg-status-warning/15 text-status-warning',
        )}
      >
        <Icon className="h-3.5 w-3.5" />
      </div>
      <div className="flex flex-1 flex-col gap-0.5 min-w-0">
        <p className="text-sm text-text-primary font-medium">{title}</p>
        {subtitle && (
          <p className="text-xs text-text-secondary line-clamp-2">{subtitle}</p>
        )}
        <p className="text-2xs text-text-tertiary mt-0.5">{formatRelativeTime(notification.created_at, t.locale)}</p>
      </div>
      {!notification.read && (
        <span className="mt-2 h-2 w-2 shrink-0 rounded-full bg-accent" />
      )}
    </button>
  )
}

interface NotificationDrawerProps {
  open: boolean
  onClose: () => void
  /** Whether the sidebar is the 52px rail or expanded to 220px. The drawer
   *  opens against its right edge, so it has to know which. */
  railCollapsed: boolean
}

export function NotificationDrawer({ open, onClose, railCollapsed }: NotificationDrawerProps) {
  const { notifications, isLoading, fetchNotifications, markAllRead, unreadCount } =
    useNotificationStore()
  const [tab, setTab] = React.useState<'all' | 'unread'>('all')
  const t = useT()

  React.useEffect(() => {
    if (open) fetchNotifications()
  }, [open, fetchNotifications])

  const filtered = tab === 'unread' ? notifications.filter((n) => !n.read) : notifications

  if (!open) return null

  return (
    <>
      {/* Backdrop — offset to not cover sidebar. Both widths are spelled out
          because Tailwind only generates classes it can find whole. The
          expanded offset is gated at `md` so a phone keeps the drawer on screen. */}
      <div
        className={cn(
          'fixed top-0 right-0 bottom-0 left-[52px] z-40',
          !railCollapsed && 'md:left-[220px]',
        )}
        onClick={onClose}
      />

      {/* Drawer */}
      <div
        className={cn(
          'fixed left-safe [--ff-left:52px] top-0 z-50 h-full w-[380px] border-r border-border bg-bg-primary shadow-2xl flex flex-col pb-safe animate-in slide-in-from-left-2 duration-150',
          !railCollapsed && 'md:[--ff-left:220px]',
        )}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-4 h-12 border-b border-border shrink-0">
          <span className="text-sm font-semibold text-text-primary">{t('workspace.notifications.title')}</span>
          <div className="flex items-center gap-1">
            <Link
              href="/settings/notifications"
              onClick={onClose}
              className="flex items-center justify-center h-7 w-7 rounded-md text-text-tertiary hover:text-text-primary hover:bg-bg-hover transition-colors"
              title={t('workspace.notifications.settings')}
            >
              <Settings className="h-4 w-4" />
            </Link>
            <button
              onClick={onClose}
              className="flex items-center justify-center h-7 w-7 rounded-md text-text-tertiary hover:text-text-primary hover:bg-bg-hover transition-colors"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Tabs + Mark all read */}
        <div className="flex items-center justify-between px-4 py-2 border-b border-border shrink-0">
          <div className="flex items-center gap-3">
            <button
              onClick={() => setTab('all')}
              className={cn(
                'text-sm font-medium transition-colors',
                tab === 'all' ? 'text-text-primary' : 'text-text-tertiary hover:text-text-secondary',
              )}
            >
              {t('workspace.notifications.all')}
            </button>
            <button
              onClick={() => setTab('unread')}
              className={cn(
                'text-sm font-medium transition-colors',
                tab === 'unread' ? 'text-text-primary' : 'text-text-tertiary hover:text-text-secondary',
              )}
            >
              {t('workspace.notifications.unread')}
            </button>
          </div>
          {unreadCount > 0 && (
            <button
              onClick={markAllRead}
              className="text-xs text-text-tertiary hover:text-text-primary transition-colors"
            >
              {t('workspace.notifications.markAllAsRead')}
            </button>
          )}
        </div>

        {/* Content */}
        <div className="flex-1 overflow-y-auto">
          {isLoading ? (
            <div className="space-y-1 p-2">
              {Array.from({ length: 5 }).map((_, i) => (
                <div key={i} className="h-14 animate-pulse rounded-lg bg-bg-secondary" />
              ))}
            </div>
          ) : filtered.length === 0 ? (
            <div className="flex flex-col items-center justify-center h-full text-center px-6">
              <div className="h-14 w-14 rounded-full bg-bg-tertiary flex items-center justify-center mb-3">
                <Bell className="h-7 w-7 text-text-tertiary" />
              </div>
              <p className="text-sm font-medium text-text-primary">{t('workspace.notifications.emptyTitle')}</p>
              <p className="text-xs text-text-tertiary mt-1">{t('workspace.notifications.emptyBody')}</p>
            </div>
          ) : (
            <div className="p-1 space-y-0.5">
              {filtered.map((notification) => (
                <NotificationItem key={notification.id} notification={notification} onClose={onClose} />
              ))}
            </div>
          )}
        </div>
      </div>
    </>
  )
}
