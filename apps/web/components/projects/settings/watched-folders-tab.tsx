'use client'

import * as React from 'react'
import useSWR from 'swr'
import { ArrowLeftRight, Folder as FolderIcon, FolderPlus, Info, Trash2 } from 'lucide-react'
import { api } from '@/lib/api'
import { cn, formatRelativeTime } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { Switch } from '@/components/ui/switch'
import { Skeleton } from '@/components/shared/skeleton'
import {
  MEDIA_SOURCE_LABEL,
  MediaFolderPicker,
  folderName,
} from '@/components/projects/settings/media-folder-picker'
import { useAuthStore } from '@/stores/auth-store'
import type {
  WatchedFolder,
  WatchedFolderCounts,
  WatchedFolderStorageMode,
  WatchedFoldersResponse,
} from '@/types'

/** How often the list is read again, so the counts follow the imports. */
const REFRESH_INTERVAL_MS = 15_000

// What a folder's file counts are called depends on what happens to a file:
// a linked video is added to the project, a copied one is imported into storage.
// A linked folder that was switched from copy mode can still hold copies, which
// are counted apart until each one is turned into a link.
type CountKey = keyof WatchedFolderCounts | 'linked'

const COUNT_LABELS: Record<WatchedFolderStorageMode, [CountKey, string][]> = {
  link: [
    ['linked', 'linked'],
    ['copied', 'still stored as copies'],
    ['pending', 'waiting'],
    ['importing', 'adding'],
    ['failed', 'retrying'],
  ],
  copy: [
    ['imported', 'imported'],
    ['pending', 'waiting'],
    ['importing', 'importing'],
    ['failed', 'retrying'],
  ],
}

const MODE_BADGES: Record<WatchedFolderStorageMode, { text: string; title: string }> = {
  link: { text: 'Linked', title: 'Videos are played from the server. Nothing is copied or stored twice.' },
  copy: { text: 'Copied', title: 'Videos are copied into FreeFrame storage and transcoded.' },
}

const MODE_SWITCHES: Record<
  WatchedFolderStorageMode,
  { button: string; title: (label: string) => string; description: string }
> = {
  link: {
    button: 'Switch to link',
    title: (label) => `Link ${label} instead of copying it?`,
    description:
      'New videos are played straight from the server, with nothing stored twice. Videos already copied are turned into links one after another and their copies are deleted from FreeFrame storage, keeping their comments, versions and share links. A video a browser cannot play as it is stays a copy, and the folder says why.',
  },
  copy: {
    button: 'Switch to copy',
    title: (label) => `Copy ${label} into FreeFrame storage?`,
    description:
      'New videos are copied into FreeFrame storage and transcoded, which uses storage space. Videos that could not be linked are copied too. Videos already linked stay linked.',
  },
}

const OTHER_MODE: Record<WatchedFolderStorageMode, WatchedFolderStorageMode> = { link: 'copy', copy: 'link' }

function errorText(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback
}

/** A folder as named in labels and messages: its relative path, or the media source for the top. */
function pathLabel(path: string): string {
  return path || MEDIA_SOURCE_LABEL
}

function countsSummary(counts: WatchedFolderCounts, mode: WatchedFolderStorageMode): string {
  const copied = counts.copied ?? 0
  const values: Record<CountKey, number> = { ...counts, copied, linked: Math.max(0, counts.imported - copied) }
  const parts = COUNT_LABELS[mode].filter(([key]) => values[key] > 0).map(([key, label]) => `${values[key]} ${label}`)
  if (parts.length > 0) return parts.join(' · ')
  return mode === 'link' ? 'Nothing linked yet' : 'Nothing imported yet'
}

function scanSummary(lastScanAt: string | null): string {
  return lastScanAt ? `Last scan: ${formatRelativeTime(lastScanAt)}` : 'Not scanned yet'
}

const PILL_TONES = {
  error: { dot: 'bg-status-error', tone: 'bg-status-error/10 text-status-error' },
  watching: { dot: 'bg-status-success', tone: 'bg-status-success/10 text-status-success' },
  paused: { dot: 'bg-text-tertiary', tone: 'bg-bg-tertiary text-text-secondary' },
}

function StatusPill({ folder }: { folder: WatchedFolder }) {
  // A problem with the folder itself comes first: it is what stops the imports.
  let text = 'Watching'
  let look = PILL_TONES.watching
  if (folder.error) {
    text = folder.error
    look = PILL_TONES.error
  } else if (!folder.enabled) {
    text = 'Paused'
    look = PILL_TONES.paused
  }
  return (
    <span
      className={cn('inline-flex max-w-full items-start gap-1.5 rounded-2xl px-2 py-0.5 text-2xs font-medium', look.tone)}
    >
      <span aria-hidden="true" className={cn('mt-1 h-1.5 w-1.5 shrink-0 rounded-full', look.dot)} />
      <span className="min-w-0 break-words">{text}</span>
    </span>
  )
}

type FolderPatch = Partial<Pick<WatchedFolder, 'enabled' | 'include_subfolders'>>

function WatchedFolderRow({
  projectId,
  folder,
  onChanged,
  onRemove,
  onSwitchMode,
}: {
  projectId: string
  folder: WatchedFolder
  onChanged: () => Promise<unknown>
  onRemove: (folder: WatchedFolder) => void
  onSwitchMode: (folder: WatchedFolder) => void
}) {
  const [saving, setSaving] = React.useState<FolderPatch | null>(null)
  const [error, setError] = React.useState<string | null>(null)
  // Names the folder in the controls' accessible names, where a bare last segment is ambiguous.
  const label = pathLabel(folder.path)
  // While a change is being saved, the control shows the value asked for.
  const enabled = saving?.enabled ?? folder.enabled
  const includeSubfolders = saving?.include_subfolders ?? folder.include_subfolders

  async function change(patch: FolderPatch) {
    setError(null)
    setSaving(patch)
    try {
      await api.patch(`/projects/${projectId}/watched-folders/${folder.id}`, patch)
      await onChanged()
    } catch (err) {
      // The control goes back to the saved value once `saving` clears.
      setError(errorText(err, 'The change could not be saved'))
    } finally {
      setSaving(null)
    }
  }

  return (
    <li className="rounded-xl border border-border bg-bg-secondary p-4">
      <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
        <div className="min-w-0 flex-1 basis-64 space-y-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <FolderIcon aria-hidden="true" className="h-4 w-4 shrink-0 text-text-tertiary" />
            <span className="min-w-0 truncate text-sm font-medium text-text-primary">{folderName(folder.path)}</span>
            <StatusPill folder={folder} />
            <span
              title={MODE_BADGES[folder.storage_mode].title}
              className="rounded-2xl border border-border px-2 py-0.5 text-2xs font-medium text-text-secondary"
            >
              {MODE_BADGES[folder.storage_mode].text}
            </span>
          </div>
          <p className="truncate text-xs text-text-tertiary" title={folder.path || undefined}>
            {folder.path || 'Top level of the media source'}
          </p>
          <p className="flex flex-wrap gap-x-1.5 text-xs text-text-secondary">
            <span>{countsSummary(folder.counts, folder.storage_mode)}</span>
            <span aria-hidden="true">·</span>
            <span>{scanSummary(folder.last_scan_at)}</span>
          </p>
          {folder.last_import_error && (
            <p className="break-words text-2xs text-status-error">{folder.last_import_error}</p>
          )}
          {folder.storage_mode === 'link' && folder.kept_copy_reason && (
            <p className="break-words text-2xs text-text-tertiary">{folder.kept_copy_reason}</p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <label className="flex cursor-pointer items-center gap-2 text-xs text-text-secondary">
            <Switch
              checked={enabled}
              onCheckedChange={(next) => void change({ enabled: next })}
              disabled={saving !== null}
              aria-label={`Watch ${label}`}
            />
            Watch
          </label>
          <label className="flex cursor-pointer items-center gap-2 text-xs text-text-secondary">
            <input
              type="checkbox"
              checked={includeSubfolders}
              onChange={(e) => void change({ include_subfolders: e.target.checked })}
              disabled={saving !== null}
              aria-label={`Include subfolders for ${label}`}
              className="h-4 w-4 shrink-0 cursor-pointer rounded border-border accent-accent [color-scheme:auto] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:cursor-not-allowed disabled:opacity-40"
            />
            Include subfolders
          </label>
          <Button
            variant="ghost"
            size="sm"
            aria-label={`${MODE_SWITCHES[OTHER_MODE[folder.storage_mode]].button} for ${label}`}
            onClick={() => onSwitchMode(folder)}
            disabled={saving !== null}
          >
            <ArrowLeftRight className="h-4 w-4" />
            {MODE_SWITCHES[OTHER_MODE[folder.storage_mode]].button}
          </Button>
          <Button variant="ghost" size="sm" aria-label={`Remove ${label}`} onClick={() => onRemove(folder)}>
            <Trash2 className="h-4 w-4" />
            Remove
          </Button>
        </div>
      </div>
      {error && (
        <p role="alert" className="mt-3 text-xs text-status-error">
          {error}
        </p>
      )}
    </li>
  )
}

/** Instance admins only: the part of the media source this project may use. */
function FolderLimit({
  projectId,
  scopePath,
  rootAvailable,
  onChanged,
}: {
  projectId: string
  scopePath: string | null
  rootAvailable: boolean
  onChanged: () => Promise<unknown>
}) {
  const headingId = React.useId()
  const [picking, setPicking] = React.useState(false)
  const [removing, setRemoving] = React.useState(false)
  const [error, setError] = React.useState<string | null>(null)

  async function setLimit(path: string | null) {
    await api.put(`/projects/${projectId}/watched-folders/scope`, { path })
    await onChanged()
  }

  async function removeLimit() {
    setError(null)
    setRemoving(true)
    try {
      await setLimit(null)
    } catch (err) {
      setError(errorText(err, 'The limit could not be removed'))
    } finally {
      setRemoving(false)
    }
  }

  return (
    <section aria-labelledby={headingId} className="space-y-3 rounded-xl border border-border bg-bg-secondary p-4">
      <div className="space-y-1">
        <h3 id={headingId} className="text-sm font-semibold text-text-primary">
          Folder access limit
        </h3>
        <p className="text-xs text-text-tertiary">
          Restricts the part of the media source this project&apos;s owners can browse and watch. A folder already
          watched that ends up outside the limit stops importing, but it is not removed.
        </p>
      </div>
      <p className="text-sm text-text-secondary">
        Current limit:{' '}
        <span className="font-medium text-text-primary">{scopePath || 'Whole media source'}</span>
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="secondary" size="sm" onClick={() => setPicking(true)} disabled={!rootAvailable}>
          Change limit
        </Button>
        {scopePath && (
          <Button variant="ghost" size="sm" onClick={() => void removeLimit()} loading={removing}>
            Remove limit
          </Button>
        )}
      </div>
      {error && (
        <p role="alert" className="text-xs text-status-error">
          {error}
        </p>
      )}
      <MediaFolderPicker
        open={picking}
        onOpenChange={setPicking}
        projectId={projectId}
        wholeRoot
        title="Limit folder access"
        description="Browse the whole media source and select the folder this project may use."
        confirmLabel="Limit to this folder"
        // The top of the media source is no limit at all.
        onSelect={(path) => setLimit(path || null)}
      />
    </section>
  )
}

/**
 * Project settings, "Watched folders": folders of the media source mounted on
 * the server whose new videos are imported into the project. Owners pick and
 * manage them; an instance admin also sets the limit that keeps this project to
 * one part of the media source.
 *
 * The list is read again every few seconds so the counts follow the imports.
 */
export function ProjectWatchedFoldersTab({ projectId }: { projectId: string }) {
  const isSuperAdmin = useAuthStore((s) => s.isSuperAdmin)
  const listKey = `/projects/${projectId}/watched-folders`
  const { data, error, mutate } = useSWR<WatchedFoldersResponse>(
    listKey,
    () => api.get<WatchedFoldersResponse>(listKey),
    { refreshInterval: REFRESH_INTERVAL_MS },
  )

  const [adding, setAdding] = React.useState(false)
  const [removing, setRemoving] = React.useState<WatchedFolder | null>(null)
  const [removeError, setRemoveError] = React.useState<string | null>(null)
  const [switching, setSwitching] = React.useState<WatchedFolder | null>(null)
  const [switchError, setSwitchError] = React.useState<string | null>(null)

  if (!data) {
    if (error) {
      return (
        <div role="alert" className="rounded-xl border border-border bg-bg-secondary p-6 space-y-3">
          <p className="text-sm text-text-secondary">
            Watched folders could not be loaded: {errorText(error, 'request failed')}
          </p>
          <Button variant="secondary" size="sm" onClick={() => void mutate()}>
            Retry
          </Button>
        </div>
      )
    }
    return (
      <div role="status" aria-label="Loading watched folders" className="space-y-4">
        <Skeleton className="h-5 w-40" />
        <Skeleton className="h-4 w-full max-w-xl" />
        <Skeleton className="h-24 w-full rounded-xl" />
      </div>
    )
  }

  const { root_available: rootAvailable, scope_path: scopePath, folders } = data

  async function addFolder(path: string, includeSubfolders: boolean, storageMode: WatchedFolderStorageMode = 'link') {
    await api.post<WatchedFolder>(listKey, {
      path,
      include_subfolders: includeSubfolders,
      storage_mode: storageMode,
    })
    await mutate()
  }

  async function remove() {
    if (!removing) return
    setRemoveError(null)
    try {
      await api.delete(`${listKey}/${removing.id}`)
    } catch (err) {
      setRemoveError(errorText(err, 'This folder could not be removed'))
      // Keeps the dialog open with the reason.
      throw err
    }
    await mutate()
  }

  async function switchMode() {
    if (!switching) return
    setSwitchError(null)
    try {
      await api.patch(`${listKey}/${switching.id}`, { storage_mode: OTHER_MODE[switching.storage_mode] })
    } catch (err) {
      setSwitchError(errorText(err, 'The mode could not be changed'))
      throw err
    }
    await mutate()
  }

  const switchTo = switching ? MODE_SWITCHES[OTHER_MODE[switching.storage_mode]] : null

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 max-w-2xl space-y-1">
          <h3 className="text-sm font-semibold text-text-primary">Watched folders</h3>
          <p className="text-sm text-text-secondary">
            Videos already in a watched folder, and new ones that appear there, are added to this project. A linked
            folder plays them straight from the server, so nothing is stored twice; a copied folder uploads each one
            into FreeFrame storage. Copy files into the folder under a temporary name and rename them once the copy
            is complete, so unfinished files are not picked up. The originals are never modified or deleted, and
            removing or pausing a folder keeps the media already added.
          </p>
        </div>
        <Button size="sm" onClick={() => setAdding(true)} disabled={!rootAvailable}>
          <FolderPlus className="h-4 w-4" />
          Add folder
        </Button>
      </div>

      {error && (
        <div role="alert" className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-status-error">
          <span>The list could not be refreshed: {errorText(error, 'request failed')}</span>
          <Button variant="ghost" size="sm" onClick={() => void mutate()}>
            Retry
          </Button>
        </div>
      )}

      {!rootAvailable && (
        <div role="note" className="flex items-start gap-3 rounded-xl border border-border bg-bg-secondary p-4">
          <Info aria-hidden="true" className="mt-0.5 h-4 w-4 shrink-0 text-text-tertiary" />
          <p className="text-sm text-text-secondary">
            No media source is mounted on the server yet. An administrator has to mount one before folders can be
            watched.
          </p>
        </div>
      )}

      {!isSuperAdmin && scopePath && (
        <p role="note" className="text-xs text-text-tertiary">
          Folders are limited to <span className="font-medium text-text-secondary">{scopePath}</span>
        </p>
      )}

      {folders.length > 0 ? (
        <ul aria-label="Watched folders" className="space-y-3">
          {folders.map((folder) => (
            <WatchedFolderRow
              key={folder.id}
              projectId={projectId}
              folder={folder}
              onChanged={() => mutate()}
              onRemove={(f) => {
                setRemoveError(null)
                setRemoving(f)
              }}
              onSwitchMode={(f) => {
                setSwitchError(null)
                setSwitching(f)
              }}
            />
          ))}
        </ul>
      ) : (
        rootAvailable && (
          <div className="rounded-xl border border-dashed border-border bg-bg-secondary px-6 py-8 text-center">
            <p className="text-sm font-medium text-text-primary">No watched folders yet</p>
            <p className="mt-1 text-xs text-text-tertiary">
              Add a folder to start adding its videos to this project.
            </p>
          </div>
        )
      )}

      {isSuperAdmin && (
        <FolderLimit
          projectId={projectId}
          scopePath={scopePath}
          rootAvailable={rootAvailable}
          onChanged={() => mutate()}
        />
      )}

      <MediaFolderPicker
        open={adding}
        onOpenChange={setAdding}
        projectId={projectId}
        title="Add a watched folder"
        description="Browse the media source and select the folder whose videos are added to this project."
        showIncludeSubfolders
        showStorageMode
        onSelect={addFolder}
      />

      <ConfirmDialog
        open={removing !== null}
        onOpenChange={(open) => {
          if (!open) setRemoving(null)
        }}
        title={removing ? `Remove ${pathLabel(removing.path)}?` : 'Remove folder?'}
        description="New videos in this folder stop being added. Media already added stays in the project, and the files in the folder are left untouched. Linked videos keep playing from the server for as long as their files stay there."
        confirmLabel="Remove"
        variant="danger"
        error={removeError}
        onConfirm={remove}
      />

      <ConfirmDialog
        open={switching !== null}
        onOpenChange={(open) => {
          if (!open) setSwitching(null)
        }}
        title={switching && switchTo ? switchTo.title(pathLabel(switching.path)) : 'Change the mode?'}
        description={switchTo?.description}
        confirmLabel={switchTo?.button ?? 'Switch'}
        error={switchError}
        onConfirm={switchMode}
      />
    </div>
  )
}
