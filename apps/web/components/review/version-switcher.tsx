'use client'

import * as React from 'react'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import * as Tooltip from '@radix-ui/react-tooltip'
import { AlertCircle, Loader2, CheckCircle2, ChevronDown, MoreHorizontal, Pin, RotateCcw, Trash2 } from 'lucide-react'
import { cn } from '@/lib/utils'
import { api, ApiError } from '@/lib/api'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { menuContentClass, menuDangerItemClass, menuItemClass, useAfterClose } from '@/components/shared/item-menu'
import { DownloadSubmenu } from '@/components/shared/download-menu'
import { downloadAsset, fetchAssetDownloadOptions } from '@/lib/asset-download'
import { useReviewStore } from '@/stores/review-store'
import type { AssetVersion, AssetVersionStatus, DeletedAssetVersion } from '@/types'

export const versionStatusConfig: Record<
  AssetVersionStatus,
  { label: string; className: string; icon: React.ReactNode }
> = {
  uploading: {
    label: 'Uploading',
    className: 'text-status-info',
    icon: <Loader2 className="h-2.5 w-2.5 animate-spin" />,
  },
  processing: {
    label: 'Processing',
    className: 'text-status-warning',
    icon: <Loader2 className="h-2.5 w-2.5 animate-spin" />,
  },
  ready: {
    label: 'Ready',
    className: 'text-status-success',
    icon: <CheckCircle2 className="h-2.5 w-2.5" />,
  },
  failed: {
    label: 'Failed',
    className: 'text-status-error',
    icon: <AlertCircle className="h-2.5 w-2.5" />,
  },
}

/** What deleting, restoring or setting the current version answers with. */
interface VersionChangeResponse {
  latest_version: AssetVersion | null
}

const DAY_MS = 24 * 60 * 60 * 1000

/**
 * How long a deleted version can still be restored, in words. Days, never
 * weeks: `restorable_until` is when the retention purge may take it, and once
 * that has passed it is gone at the purge's next run (03:00 UTC).
 */
export function restorableFor(version: DeletedAssetVersion, now: number = Date.now()): string | null {
  if (!version.restorable_until) return null
  const days = Math.ceil((new Date(version.restorable_until).getTime() - now) / DAY_MS)
  if (days <= 0) return 'removed at the next cleanup'
  return days === 1 ? 'restorable for 1 more day' : `restorable for ${days} days`
}

/**
 * Why the shown version cannot be deleted, or null when it can. Mirrors the
 * server's refusals, so the menu says so instead of offering a 409: an upload
 * in flight is discarded from the uploads panel, and the asset has to keep a
 * version that is ready. An upload or a failed version can be reclaimed, and
 * the asset with it; a processing one does not play yet and can still fail.
 */
export function deleteVersionBlocker(version: AssetVersion, versions: AssetVersion[]): string | null {
  if (version.processing_status === 'uploading') {
    return 'Still uploading. Discard it in the uploads panel.'
  }
  const others = versions.filter((v) => v.id !== version.id)
  if (others.some((v) => v.processing_status === 'ready')) return null
  if (others.some((v) => v.processing_status === 'processing')) {
    return 'Wait until another version has finished processing.'
  }
  // Something else is there, but nothing that plays: a failed version or an
  // upload in flight, either of which the reaper can take with the asset.
  return others.length > 0 ? 'Asset needs at least 1 playable version.' : 'Asset needs at least 1 version.'
}

/**
 * The version an editor set as current, when that setting is in effect, else
 * null. The server marks `is_current` on the version share links and the
 * review page open with, which without a setting is the newest ready one, so
 * the two differ exactly when a setting changes something.
 */
export function versionSetAsCurrent(versions: AssetVersion[]): AssetVersion | null {
  const current = versions.find((v) => v.is_current)
  const newestReady = versions
    .filter((v) => v.processing_status === 'ready')
    .sort((a, b) => b.version_number - a.version_number)[0]
  return current && current.id !== newestReady?.id ? current : null
}

interface VersionSwitcherProps {
  versions: AssetVersion[]
  className?: string
  /**
   * Show each version's ⋯ menu (set as current, delete, restore) and the
   * deleted versions that can still be restored. Only for editors and above;
   * never on a share page.
   */
  canDelete?: boolean
  /**
   * Offer Download in the ⋯ menu of each version that is ready, with the
   * choice of files the server allows for that version. For everyone who can
   * open the asset in the app, as on the project page; a share page has its
   * own Download, which follows the link's settings.
   */
  canDownload?: boolean
  /**
   * Called once a version is deleted, restored or set as current, with what
   * the server now reports as latest.
   */
  onVersionsChanged?: (latest: AssetVersion | null) => void
  /** Called once `version` is the current version, so the page can say so. */
  onCurrentVersionSet?: (version: AssetVersion) => void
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
  versions, className, canDelete = false, canDownload = false, onVersionsChanged, onShownVersionDeleted, onCurrentVersionSet,
}: VersionSwitcherProps) {
  const currentVersion = useReviewStore((s) => s.currentVersion)
  const setCurrentVersion = useReviewStore((s) => s.setCurrentVersion)
  const [pendingDelete, setPendingDelete] = React.useState<AssetVersion | null>(null)
  const [deleteError, setDeleteError] = React.useState<string | null>(null)
  const [deleted, setDeleted] = React.useState<DeletedAssetVersion[]>([])
  const [menuError, setMenuError] = React.useState<string | null>(null)
  // Held here so a restore or setting the current version can keep the menu
  // open until it has an answer: a refusal is shown in the menu, a success
  // closes it.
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
      setDeleteError(err instanceof ApiError ? err.detail : 'Could not delete this version.')
      throw err
    }
    // The deleted version cannot stay on screen. Move to what opening the
    // asset would pick: the current version if it is another one, else the
    // newest one left that can be watched (deleting the current version ends
    // the setting), and the server's latest when none of them is ready.
    const remaining = sorted.filter((v) => v.id !== target.id)
    const next =
      remaining.find((v) => v.is_current) ??
      [...remaining].reverse().find((v) => v.processing_status === 'ready') ??
      latest
    if (useReviewStore.getState().currentVersion?.id === target.id) {
      if (next) setCurrentVersion(next)
      onShownVersionDeleted?.(target, next)
    }
    refreshDeleted()
    onVersionsChanged?.(latest)
  }

  async function setAsCurrent(target: AssetVersion) {
    setMenuError(null)
    let latest: AssetVersion | null
    try {
      const res = await api.put<VersionChangeResponse>(
        `/assets/${target.asset_id}/current-version`, { version_id: target.id },
      )
      latest = res?.latest_version ?? null
    } catch (err) {
      setMenuError(
        `v${target.version_number}: ${err instanceof ApiError ? err.detail : 'Could not set the current version.'}`,
      )
      return
    }
    // The view stays where it is: what is on screen is the viewer's choice,
    // the current version is what everyone else opens with.
    setMenuOpen(false)
    onVersionsChanged?.(latest)
    onCurrentVersionSet?.(target)
  }

  async function restore(target: DeletedAssetVersion) {
    setMenuError(null)
    let latest: AssetVersion | null
    try {
      const res = await api.post<VersionChangeResponse>(
        `/assets/${target.asset_id}/versions/${target.id}/restore`,
      )
      latest = res?.latest_version ?? null
    } catch (err) {
      setMenuError(
        `v${target.version_number}: ${err instanceof ApiError ? err.detail : 'Could not restore this version.'}`,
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
  const downloadable = (v: AssetVersion) => canDownload && v.processing_status === 'ready'
  // With one version there is nothing to switch to, but where it can be
  // downloaded the menu still opens for it: Download is looked for here.
  const hasMenu = rows.length > 1 || sorted.some(downloadable)
  // A row without a ⋯ keeps its place, so the status column lines up.
  const someRowHasActions = canDelete || sorted.some(downloadable)
  const pinnedVersion = versionSetAsCurrent(sorted)

  return (
    <div className={cn('flex items-center gap-1.5', className)}>
      <span className="text-xs text-text-tertiary shrink-0">Version:</span>
      <DropdownMenu.Root
        open={menuOpen}
        onOpenChange={(open) => {
          if (open) setMenuError(null)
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
                title={`v${latest.version_number} — ${inFlightCfg.label}`}
              >
                {inFlightCfg.icon}
                {inFlightCfg.label}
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
                  const until = restorableFor(row.version)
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
                        <span className="inline-flex items-center gap-1 text-[11px]" title={until ?? 'Deleted'}>
                          <Trash2 className="h-2.5 w-2.5" />
                          Deleted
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
                          Restore version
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
                const blocker = canDelete ? deleteVersionBlocker(version, sorted) : null
                // Only a ready version can be the current one, and the current
                // one has nothing to be set to. Labelled only while a setting
                // is in effect: without one, the current version is simply the
                // newest ready one, and a label on it would say nothing.
                const isCurrent = pinnedVersion?.id === version.id
                const settable = version.processing_status === 'ready' && row.version.is_current === false
                const canDownloadThis = downloadable(version)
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
                      <span className="inline-flex items-center gap-1.5">
                        v{version.version_number}
                        {isCurrent && (
                          <span className="rounded px-1 py-px text-[10px] font-medium leading-none bg-accent/15 text-accent">
                            Current
                          </span>
                        )}
                      </span>
                      <span
                        className={cn('inline-flex items-center gap-1 text-[11px]', statusCfg.className)}
                        title={statusCfg.label}
                      >
                        {statusCfg.icon}
                        {statusCfg.label}
                      </span>
                    </DropdownMenu.Item>
                    {canDelete || canDownloadThis ? (
                      // With Download on offer the ⋯ always opens, and a
                      // refused Delete says why inside it instead.
                      <VersionActions version={version.version_number} unavailable={canDownloadThis ? null : blocker}>
                        {canDownloadThis && (
                          <DownloadSubmenu
                            // Three menus side by side are wider than the room
                            // right of the switcher often is, and Radix then
                            // flips the list of files over the versions. Laid
                            // over this ⋯ menu instead, it leaves them in view,
                            // and says which version it is for.
                            label={`Download v${version.version_number}`}
                            overParent={ACTIONS_MENU_MIN_WIDTH}
                            load={() => fetchAssetDownloadOptions(version.asset_id, version.id)}
                            onPick={(rendition) => {
                              // Silent on failure, like Download on the project page.
                              downloadAsset(version.asset_id, rendition, false, version.id).catch(() => {})
                            }}
                          />
                        )}
                        {canDelete && settable && (
                          <DropdownMenu.Item
                            className={menuItemClass}
                            onSelect={(e) => {
                              e.preventDefault()
                              void setAsCurrent(row.version)
                            }}
                          >
                            <Pin className="h-3.5 w-3.5 text-text-tertiary" />
                            Set as current version
                          </DropdownMenu.Item>
                        )}
                        {canDelete && (blocker ? (
                          <DeleteUnavailable reason={blocker} />
                        ) : (
                          <DropdownMenu.Item
                            className={menuDangerItemClass}
                            onSelect={() => schedule(() => {
                              setDeleteError(null)
                              setPendingDelete(version)
                            })}
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                            Delete version
                          </DropdownMenu.Item>
                        ))}
                      </VersionActions>
                    ) : (
                      someRowHasActions && <span aria-hidden data-testid="version-actions-placeholder" className="h-8 w-7 shrink-0" />
                    )}
                  </div>
                )
              })}
              {menuError && (
                <p role="alert" className="mx-1 px-2.5 pt-1 text-[11px] text-status-error max-w-[240px]">
                  {menuError}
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
          title={`Delete v${pendingDelete?.version_number ?? ''}?`}
          description={deleteDescription(pendingDelete, sorted)}
          confirmLabel="Delete version"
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

// menuContentClass's min-w-[200px], less the margin of the entry the list of
// files opens from.
const ACTIONS_MENU_MIN_WIDTH = 190

// While Download's list of files lies over this menu, the menu is hidden
// rather than show round its edges, and takes no clicks, so nothing it leaves
// uncovered (its padding, a Delete) can be hit unseen. The list is portaled,
// so this does not reach it. The menu stays in place, so its Download entry
// keeps the focus it may have.
const hiddenUnderFilesClass =
  '[&:has([data-over-parent][data-state=open])]:opacity-0 [&:has([data-over-parent][data-state=open])]:pointer-events-none'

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
 * on keyboard focus: it is set when Delete is refused and Download is not on
 * offer, so there is nothing to pick. Set as current is then
 * never on offer either: Delete is refused for the last ready version left,
 * and that one is the current version already. It stays
 * a focusable item rather than a disabled one, which the arrow keys would
 * skip, so the reason can be reached from the keyboard too.
 */
function VersionActions({
  version, unavailable = null, children,
}: { version: number; unavailable?: string | null; children: React.ReactNode }) {
  if (unavailable) {
    return (
      <Tooltip.Provider delayDuration={200}>
        <Tooltip.Root>
          <Tooltip.Trigger asChild>
            <DropdownMenu.Item
              aria-label={`Actions for v${version}`}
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

/**
 * Delete in a ⋯ that is open for Download, when the server would refuse it:
 * greyed, with the reason under it. Focusable like the greyed-out ⋯, so the
 * reason is read out from the keyboard too, and picking it does nothing.
 */
function DeleteUnavailable({ reason }: { reason: string }) {
  return (
    <DropdownMenu.Item
      aria-disabled="true"
      data-unavailable=""
      onSelect={(e) => e.preventDefault()}
      className={cn(menuDangerItemClass, 'items-start opacity-50 cursor-not-allowed')}
    >
      <Trash2 className="h-3.5 w-3.5 mt-0.5 shrink-0" />
      <span className="flex flex-col max-w-[220px]">
        Delete version
        <span className="text-[11px] text-text-tertiary">{reason}</span>
      </span>
    </DropdownMenu.Item>
  )
}

function ActionsSubmenu({ version, children }: { version: number; children: React.ReactNode }) {
  const [open, setOpen] = React.useState(false)
  return (
    <DropdownMenu.Sub open={open} onOpenChange={setOpen}>
      <DropdownMenu.SubTrigger
        aria-label={`Actions for v${version}`}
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
        <DropdownMenu.SubContent sideOffset={4} className={cn(menuContentClass, hiddenUnderFilesClass)}>
          {children}
        </DropdownMenu.SubContent>
      </DropdownMenu.Portal>
    </DropdownMenu.Sub>
  )
}

function deleteDescription(target: AssetVersion | null, sorted: AssetVersion[]): string {
  if (!target) return ''
  const base = target.processing_status === 'failed'
    ? `This moves v${target.version_number} to the trash, with its comments and approvals. A version that failed can be restored only while its upload is still in storage; if it is not, this cannot be undone. Its number is not used again.`
    : `This moves v${target.version_number} to the trash, with its comments and approvals. It stays in this list, where you can restore it, until it is removed for good, at the end of the retention period or earlier by an admin. Its number is not used again.`
  // Share links that show the latest follow the version set as current while
  // it is live, else the newest *ready* one: the one the server marks
  // `is_current`. The app's latest also counts a processing version
  // (`_display_version`), except that a version set as current wins there too.
  // Deleting the version set as current ends the setting, so what follows is
  // the default on both.
  const newestFirst = [...sorted].reverse()
  const isReady = (v: AssetVersion) => v.processing_status === 'ready'
  const isShowable = (v: AssetVersion) => isReady(v) || v.processing_status === 'processing'
  const pinned = versionSetAsCurrent(sorted)
  const shared = pinned ?? newestFirst.find(isReady)
  if (shared?.id !== target.id) return base
  const nextShared = newestFirst.find((v) => v.id !== target.id && isReady(v))
  if (!nextShared) return base
  const nextLatest = newestFirst.find((v) => v.id !== target.id && isShowable(v))
  if (nextLatest?.id === nextShared.id) {
    return `${base} v${nextShared.version_number} becomes the latest version, also on share links that show the latest.`
  }
  // A newer version is still processing. The app's latest is on it already,
  // unless the target is set as current and holds the app's latest too.
  return pinned && nextLatest
    ? `${base} v${nextLatest.version_number} becomes the latest version, and share links that show the latest move to v${nextShared.version_number}.`
    : `${base} Share links that show the latest version move to v${nextShared.version_number}.`
}
