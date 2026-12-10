'use client'

import * as React from 'react'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import * as Tooltip from '@radix-ui/react-tooltip'
import { AlertCircle, Loader2, CheckCircle2, ChevronDown, MoreHorizontal, RotateCcw, Trash2 } from 'lucide-react'
import { cn } from '@/lib/utils'
import { api, ApiError } from '@/lib/api'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { menuContentClass, menuDangerItemClass, menuItemClass, useAfterClose } from '@/components/shared/item-menu'
import { useReviewStore } from '@/stores/review-store'
import { useT } from '@/lib/i18n/use-t'
import { DEFAULT_LOCALE } from '@/lib/i18n/locales'
import { translate, type MessageKey, type TranslateParams } from '@/lib/i18n/translate'
import type { AssetVersion, AssetVersionStatus, DeletedAssetVersion } from '@/types'

type Translate = (key: MessageKey, params?: TranslateParams) => string

const translateDefault: Translate = (key, params) => translate(DEFAULT_LOCALE, key, params)

export const versionStatusConfig: Record<
  AssetVersionStatus,
  { labelKey: MessageKey; className: string; icon: React.ReactNode }
> = {
  uploading: {
    labelKey: 'review.versionStatus.uploading',
    className: 'text-status-info',
    icon: <Loader2 className="h-2.5 w-2.5 animate-spin" />,
  },
  processing: {
    labelKey: 'review.versionStatus.processing',
    className: 'text-status-warning',
    icon: <Loader2 className="h-2.5 w-2.5 animate-spin" />,
  },
  ready: {
    labelKey: 'review.versionStatus.ready',
    className: 'text-status-success',
    icon: <CheckCircle2 className="h-2.5 w-2.5" />,
  },
  failed: {
    labelKey: 'review.versionStatus.failed',
    className: 'text-status-error',
    icon: <AlertCircle className="h-2.5 w-2.5" />,
  },
}

/** What deleting or restoring a version answers with. */
interface VersionChangeResponse {
  latest_version: AssetVersion | null
}

const DAY_MS = 24 * 60 * 60 * 1000

/**
 * How long a deleted version can still be restored, in words. Days, never
 * weeks: `restorable_until` is when the retention purge may take it, and once
 * that has passed it is gone at the purge's next run (03:00 UTC).
 */
export function restorableFor(
  version: DeletedAssetVersion,
  now: number = Date.now(),
  t: Translate = translateDefault,
): string | null {
  if (!version.restorable_until) return null
  const days = Math.ceil((new Date(version.restorable_until).getTime() - now) / DAY_MS)
  if (days <= 0) return t('review.removedAtNextCleanup')
  return t('review.restorableForDays', { count: days })
}

/**
 * Why the shown version cannot be deleted, or null when it can. Mirrors the
 * server's refusals, so the menu says so instead of offering a 409: an upload
 * in flight is discarded from the uploads panel, and the asset has to keep a
 * version that is ready. An upload or a failed version can be reclaimed, and
 * the asset with it; a processing one does not play yet and can still fail.
 */
export function deleteVersionBlocker(
  version: AssetVersion,
  versions: AssetVersion[],
  t: Translate = translateDefault,
): string | null {
  if (version.processing_status === 'uploading') {
    return t('review.blocker.stillUploading')
  }
  const others = versions.filter((v) => v.id !== version.id)
  if (others.some((v) => v.processing_status === 'ready')) return null
  if (others.some((v) => v.processing_status === 'processing')) {
    return t('review.blocker.waitProcessing')
  }
  // Something else is there, but nothing that plays: a failed version or an
  // upload in flight, either of which the reaper can take with the asset.
  return others.length > 0 ? t('review.blocker.needsPlayable') : t('review.blocker.needsVersion')
}

interface VersionSwitcherProps {
  versions: AssetVersion[]
  className?: string
  /**
   * Show each version's ⋯ menu (delete, restore) and the deleted versions that
   * can still be restored. Only for editors and above; never on a share page.
   */
  canDelete?: boolean
  /** Called once a version is deleted or restored, with what the server now reports as latest. */
  onVersionsChanged?: (latest: AssetVersion | null) => void
  /**
   * Called when the version on screen was deleted and the switcher moved to
   * `now`, so the page can say so. Nothing else ever changes the view.
   */
  onShownVersionDeleted?: (deleted: AssetVersion, now: AssetVersion | null) => void
}

type Row =
  | { kind: 'live'; version: AssetVersion }
  | { kind: 'deleted'; version: DeletedAssetVersion }

const rowItemClass =
  'flex-1 flex items-center justify-between gap-3 px-2.5 py-2 rounded-lg text-sm cursor-pointer outline-none transition-colors'

export function VersionSwitcher({
  versions, className, canDelete = false, onVersionsChanged, onShownVersionDeleted,
}: VersionSwitcherProps) {
  const t = useT()
  const currentVersion = useReviewStore((s) => s.currentVersion)
  const setCurrentVersion = useReviewStore((s) => s.setCurrentVersion)
  const [pendingDelete, setPendingDelete] = React.useState<AssetVersion | null>(null)
  const [deleteError, setDeleteError] = React.useState<string | null>(null)
  const [deleted, setDeleted] = React.useState<DeletedAssetVersion[]>([])
  const [restoreError, setRestoreError] = React.useState<string | null>(null)
  // Held here so a restore can keep the menu open until it has an answer: a
  // refusal is shown in the menu, a success closes it.
  const [menuOpen, setMenuOpen] = React.useState(false)
  const triggerRef = React.useRef<HTMLButtonElement>(null)
  // A pick that opens a dialog runs once the menu has closed (see useAfterClose).
  const { schedule, onCloseAutoFocus } = useAfterClose()

  const sorted = React.useMemo(
    () => [...versions].sort((a, b) => a.version_number - b.version_number),
    [versions],
  )
  const assetId = sorted[0]?.asset_id

  // Asked again after each delete or restore, by bumping the revision.
  const [deletedRevision, setDeletedRevision] = React.useState(0)
  const refreshDeleted = () => setDeletedRevision((n) => n + 1)
  React.useEffect(() => {
    if (!canDelete || !assetId) return
    let live = true
    api.get<DeletedAssetVersion[]>(`/assets/${assetId}/deleted-versions`).then(
      (rows) => { if (live) setDeleted(rows ?? []) },
      // The list is a convenience for restoring; without it the switcher still switches.
      () => { if (live) setDeleted([]) },
    )
    return () => { live = false }
  }, [canDelete, assetId, deletedRevision])

  if (sorted.length === 0) return null

  async function confirmDelete() {
    const target = pendingDelete
    if (!target) return
    setDeleteError(null)
    let latest: AssetVersion | null
    try {
      const res = await api.delete<VersionChangeResponse>(
        `/assets/${target.asset_id}/versions/${target.id}`,
      )
      latest = res?.latest_version ?? null
    } catch (err) {
      setDeleteError(err instanceof ApiError ? err.detail : t('review.couldNotDeleteVersion'))
      throw err
    }
    // The deleted version cannot stay on screen. Move to the newest one left
    // that can be watched, which is what opening the asset would pick, and to
    // the server's latest when none of them is ready.
    const remaining = sorted.filter((v) => v.id !== target.id)
    const next =
      [...remaining].reverse().find((v) => v.processing_status === 'ready') ?? latest
    if (useReviewStore.getState().currentVersion?.id === target.id) {
      if (next) setCurrentVersion(next)
      onShownVersionDeleted?.(target, next)
    }
    refreshDeleted()
    onVersionsChanged?.(latest)
  }

  async function restore(target: DeletedAssetVersion) {
    setRestoreError(null)
    let latest: AssetVersion | null
    try {
      const res = await api.post<VersionChangeResponse>(
        `/assets/${target.asset_id}/versions/${target.id}/restore`,
      )
      latest = res?.latest_version ?? null
    } catch (err) {
      setRestoreError(
        `v${target.version_number}: ${err instanceof ApiError ? err.detail : t('review.couldNotRestoreVersion')}`,
      )
      refreshDeleted()
      return
    }
    setMenuOpen(false)
    setDeleted((rows) => rows.filter((v) => v.id !== target.id))
    onVersionsChanged?.(latest)
  }

  // Surface an in-flight new version (uploading/transcoding) on the always-visible
  // trigger — otherwise its status is only visible after opening the dropdown (#118).
  const latest = sorted[sorted.length - 1]
  const latestStatus = latest?.processing_status
  const inFlightCfg =
    latestStatus === 'uploading' || latestStatus === 'processing'
      ? versionStatusConfig[latestStatus]
      : null

  // Live and deleted versions in one list, by number. A deleted one is only
  // there to be restored, so it is listed for those who may restore it.
  const shownDeleted = canDelete ? deleted.filter((d) => !sorted.some((v) => v.id === d.id)) : []
  const rows: Row[] = [
    ...sorted.map((version): Row => ({ kind: 'live', version })),
    ...shownDeleted.map((version): Row => ({ kind: 'deleted', version })),
  ].sort((a, b) => a.version.version_number - b.version.version_number)
  const hasMenu = rows.length > 1

  return (
    <div className={cn('flex items-center gap-1.5', className)}>
      <span className="text-xs text-text-tertiary shrink-0">{t('review.versionLabel')}</span>
      <DropdownMenu.Root
        open={menuOpen}
        onOpenChange={(open) => {
          if (open) setRestoreError(null)
          setMenuOpen(open)
        }}
      >
        <DropdownMenu.Trigger asChild>
          <button ref={triggerRef} className="inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 bg-accent text-accent-foreground text-xs font-medium hover:bg-accent/90 transition-colors outline-none">
            <span>v{currentVersion?.version_number ?? latest.version_number}</span>
            {inFlightCfg && (
              <span
                data-testid="version-status-indicator"
                className="inline-flex items-center gap-1 text-[11px] text-accent-foreground opacity-90"
                title={`v${latest.version_number} — ${t(inFlightCfg.labelKey)}`}
              >
                {inFlightCfg.icon}
                {t(inFlightCfg.labelKey)}
              </span>
            )}
            {hasMenu && <ChevronDown className="h-3 w-3 opacity-70" />}
          </button>
        </DropdownMenu.Trigger>
        {hasMenu && (
          <DropdownMenu.Portal>
            <DropdownMenu.Content
              align="end"
              sideOffset={6}
              onCloseAutoFocus={onCloseAutoFocus}
              className="z-[100] min-w-[200px] rounded-xl border border-border bg-bg-elevated shadow-2xl py-1.5 data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0 data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95"
            >
              {rows.map((row) => {
                const version = row.version
                if (row.kind === 'deleted') {
                  const until = restorableFor(row.version, undefined, t)
                  return (
                    <div key={version.id} data-testid={`version-row-v${version.version_number}`} className="flex items-center gap-0.5 mx-1">
                      {/* Listed to be restored, not to be watched: never selectable. */}
                      <DropdownMenu.Item
                        disabled
                        className={cn(rowItemClass, 'text-text-tertiary opacity-60 cursor-not-allowed')}
                      >
                        <span className="flex flex-col">
                          <span className="line-through">v{version.version_number}</span>
                          {until && <span className="text-[10px] no-underline">{until}</span>}
                        </span>
                        <span className="inline-flex items-center gap-1 text-[11px]" title={until ?? t('review.deleted')}>
                          <Trash2 className="h-2.5 w-2.5" />
                          {t('review.deleted')}
                        </span>
                      </DropdownMenu.Item>
                      <VersionActions version={version.version_number}>
                        <DropdownMenu.Item
                          className={menuItemClass}
                          onSelect={(e) => {
                            e.preventDefault()
                            void restore(row.version)
                          }}
                        >
                          <RotateCcw className="h-3.5 w-3.5 text-text-tertiary" />
                          {t('review.restoreVersion')}
                        </DropdownMenu.Item>
                      </VersionActions>
                    </div>
                  )
                }
                const isActive = currentVersion?.id === version.id
                const statusCfg = versionStatusConfig[version.processing_status]
                const isDisabled =
                  version.processing_status === 'uploading' ||
                  version.processing_status === 'processing'
                const blocker = canDelete ? deleteVersionBlocker(version, sorted, t) : null
                return (
                  <div key={version.id} data-testid={`version-row-v${version.version_number}`} className="flex items-center gap-0.5 mx-1">
                    <DropdownMenu.Item
                      disabled={isDisabled}
                      onSelect={() => setCurrentVersion(version)}
                      className={cn(
                        rowItemClass,
                        isActive
                          ? 'bg-accent/10 text-accent font-medium'
                          : 'text-text-secondary hover:bg-bg-hover hover:text-text-primary data-[highlighted]:bg-bg-hover',
                        isDisabled && 'opacity-50 cursor-not-allowed',
                      )}
                    >
                      <span>v{version.version_number}</span>
                      <span
                        className={cn('inline-flex items-center gap-1 text-[11px]', statusCfg.className)}
                        title={t(statusCfg.labelKey)}
                      >
                        {statusCfg.icon}
                        {t(statusCfg.labelKey)}
                      </span>
                    </DropdownMenu.Item>
                    {canDelete && (
                      <VersionActions version={version.version_number} unavailable={blocker}>
                        <DropdownMenu.Item
                          className={menuDangerItemClass}
                          onSelect={() => schedule(() => {
                            setDeleteError(null)
                            setPendingDelete(version)
                          })}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                          {t('review.deleteVersion')}
                        </DropdownMenu.Item>
                      </VersionActions>
                    )}
                  </div>
                )
              })}
              {restoreError && (
                <p role="alert" className="mx-1 px-2.5 pt-1 text-[11px] text-status-error max-w-[240px]">
                  {restoreError}
                </p>
              )}
            </DropdownMenu.Content>
          </DropdownMenu.Portal>
        )}
      </DropdownMenu.Root>
      {canDelete && (
        <ConfirmDialog
          open={pendingDelete !== null}
          onOpenChange={(open) => {
            if (!open) {
              setPendingDelete(null)
              setDeleteError(null)
            }
          }}
          title={t('review.deleteVersionTitle', { version: pendingDelete?.version_number ?? '' })}
          description={deleteDescription(pendingDelete, sorted, t)}
          confirmLabel={t('review.deleteVersion')}
          variant="danger"
          error={deleteError}
          onConfirm={confirmDelete}
          // The dialog opens after the menu has closed, so what had the focus
          // then is gone. Back to the switcher, cancelled or confirmed.
          onCloseAutoFocus={(e) => {
            e.preventDefault()
            triggerRef.current?.focus()
          }}
        />
      )}
    </div>
  )
}

const actionsTriggerClass =
  'flex items-center justify-center h-8 w-7 shrink-0 rounded-lg text-text-tertiary outline-none cursor-pointer data-[highlighted]:bg-bg-hover data-[highlighted]:text-text-primary'

/**
 * A version row's ⋯: a submenu of the version menu, so it is a menu item like
 * the row beside it. Arrow keys reach it, Right, Enter or Space opens it, Left
 * closes it again, and picking it does not switch to the version. With the
 * mouse it opens on a click and closes on a second one; passing over it does
 * nothing, so the submenu does not spring open on the way to another row.
 *
 * `unavailable` greys it out instead, with the reason as a tooltip on hover and
 * on keyboard focus: it is set when the ⋯ has no entry to offer. Today Delete
 * is its only entry; once it holds others, it is unavailable only when none
 * of them is. It stays a focusable item rather than a disabled one, which the
 * arrow keys would skip, so the reason can be reached from the keyboard too.
 */
function VersionActions({
  version, unavailable = null, children,
}: { version: number; unavailable?: string | null; children: React.ReactNode }) {
  const t = useT()
  if (unavailable) {
    return (
      <Tooltip.Provider delayDuration={200}>
        <Tooltip.Root>
          <Tooltip.Trigger asChild>
            <DropdownMenu.Item
              aria-label={t('review.versionActions', { version })}
              aria-disabled="true"
              data-unavailable=""
              // Keeps the menu open: there is nothing to pick.
              onSelect={(e) => e.preventDefault()}
              className={cn(actionsTriggerClass, 'opacity-40 cursor-not-allowed')}
            >
              <MoreHorizontal className="h-3.5 w-3.5" />
            </DropdownMenu.Item>
          </Tooltip.Trigger>
          <Tooltip.Portal>
            <Tooltip.Content
              side="right"
              sideOffset={8}
              className="z-[110] max-w-[240px] rounded-md bg-bg-elevated border border-border px-2.5 py-1.5 text-[11px] text-text-secondary shadow-xl"
            >
              {unavailable}
            </Tooltip.Content>
          </Tooltip.Portal>
        </Tooltip.Root>
      </Tooltip.Provider>
    )
  }
  return <ActionsSubmenu version={version}>{children}</ActionsSubmenu>
}

function ActionsSubmenu({ version, children }: { version: number; children: React.ReactNode }) {
  const t = useT()
  const [open, setOpen] = React.useState(false)
  return (
    <DropdownMenu.Sub open={open} onOpenChange={setOpen}>
      <DropdownMenu.SubTrigger
        aria-label={t('review.versionActions', { version })}
        className={cn(actionsTriggerClass, 'hover:bg-bg-hover hover:text-text-primary data-[state=open]:bg-bg-hover')}
        // Radix opens a submenu when the mouse rests on its trigger and moves
        // the focus there. Both are its hover handling, skipped here; leaving
        // is skipped too, or the focus would go and the submenu close with it
        // as soon as the mouse drifts off after a click.
        onPointerMove={(e) => e.preventDefault()}
        onPointerLeave={(e) => e.preventDefault()}
        // A click on Radix's trigger only ever opens; the second one closes here.
        onClick={(e) => {
          if (!open) return
          e.preventDefault()
          setOpen(false)
        }}
      >
        <MoreHorizontal className="h-3.5 w-3.5" />
      </DropdownMenu.SubTrigger>
      <DropdownMenu.Portal>
        <DropdownMenu.SubContent sideOffset={4} className={menuContentClass}>
          {children}
        </DropdownMenu.SubContent>
      </DropdownMenu.Portal>
    </DropdownMenu.Sub>
  )
}

function deleteDescription(target: AssetVersion | null, sorted: AssetVersion[], t: Translate): string {
  if (!target) return ''
  const base = target.processing_status === 'failed'
    ? t('review.deleteVersionFailedDescription', { version: target.version_number })
    : t('review.deleteVersionDescription', { version: target.version_number })
  // Share links that show the latest follow the newest *ready* version, so they
  // move only when the target is that version and another ready one is left.
  // The app's latest also counts a processing version (`_display_version`), so
  // the two only move together when nothing newer than the next ready one plays.
  const newestFirst = [...sorted].reverse()
  const isReady = (v: AssetVersion) => v.processing_status === 'ready'
  const isShowable = (v: AssetVersion) => isReady(v) || v.processing_status === 'processing'
  if (newestFirst.find(isReady)?.id !== target.id) return base
  const nextShared = newestFirst.find((v) => v.id !== target.id && isReady(v))
  if (!nextShared) return base
  const nextLatest = newestFirst.find((v) => v.id !== target.id && isShowable(v))
  return nextLatest?.id === nextShared.id
    ? `${base} ${t('review.deleteVersionBecomesLatest', { version: nextShared.version_number })}`
    : `${base} ${t('review.deleteVersionShareLinksMove', { version: nextShared.version_number })}`
}
