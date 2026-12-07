'use client'

import * as React from 'react'
import useSWR from 'swr'
import * as Dialog from '@radix-ui/react-dialog'
import { ChevronRight, Folder as FolderIcon, X } from 'lucide-react'
import { api } from '@/lib/api'
import { cn } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/shared/skeleton'
import type { MediaBrowseResponse, WatchedFolderStorageMode } from '@/types'

/** How each way of adding a folder's videos is named and explained. */
export const STORAGE_MODE_CHOICES: { value: WatchedFolderStorageMode; label: string; hint: string }[] = [
  {
    value: 'link',
    label: 'Link, without copying',
    hint: 'Videos are played from where they are on the server, so nothing is stored twice. Only browser-playable files are accepted (MP4, MOV or WebM with H.264, VP9 or AV1).',
  },
  {
    value: 'copy',
    label: 'Copy into FreeFrame storage',
    hint: 'Each video is uploaded and transcoded. It takes extra storage and accepts any format.',
  },
]

/** What the media source itself is called wherever a folder's name would be. */
export const MEDIA_SOURCE_LABEL = 'Media source'

/** A folder's name: the last segment of its relative path. */
export function folderName(path: string): string {
  return path.split('/').filter(Boolean).pop() ?? MEDIA_SOURCE_LABEL
}

function errorText(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback
}

interface Crumb {
  label: string
  path: string
}

/** The folders from the topmost one the caller may open down to `path`. */
function crumbsFor(rootPath: string, path: string): Crumb[] {
  const crumbs: Crumb[] = [{ label: folderName(rootPath), path: rootPath }]
  const below = rootPath === '' ? path : path.startsWith(`${rootPath}/`) ? path.slice(rootPath.length + 1) : ''
  let walked = rootPath
  for (const segment of below.split('/').filter(Boolean)) {
    walked = walked ? `${walked}/${segment}` : segment
    crumbs.push({ label: segment, path: walked })
  }
  return crumbs
}

/** No `path` lists the top of what the caller may open; `whole_root` is for instance admins only. */
function browseUrl(projectId: string, path: string | null, wholeRoot: boolean): string {
  const query: string[] = []
  if (path !== null) query.push(`path=${encodeURIComponent(path)}`)
  if (wholeRoot) query.push('whole_root=true')
  return `/projects/${projectId}/watched-folders/browse${query.length > 0 ? `?${query.join('&')}` : ''}`
}

interface MediaFolderPickerProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  projectId: string
  /** Browse the whole media source rather than only the project's limit. Instance admins only. */
  wholeRoot?: boolean
  title?: string
  description?: string
  confirmLabel?: string
  /** Shows an "Include subfolders" checkbox, unchecked until ticked. */
  showIncludeSubfolders?: boolean
  /** Asks how the videos reach the project (linked from the server, or copied), linked until changed. */
  showStorageMode?: boolean
  /**
   * Gets the folder being shown. A rejection keeps the dialog open and its
   * message is shown in it; otherwise the dialog closes. `storageMode` is
   * only passed when `showStorageMode` is set.
   */
  onSelect: (
    path: string,
    includeSubfolders: boolean,
    storageMode?: WatchedFolderStorageMode,
  ) => void | Promise<void>
}

/**
 * Browse the media source mounted on the server, one folder at a time, and
 * select the folder you are in. It only ever shows relative paths: the server
 * lists sub-folders of what the caller may open and nothing above it.
 */
export function MediaFolderPicker({
  open,
  onOpenChange,
  projectId,
  wholeRoot = false,
  title = 'Choose a folder',
  description = 'Browse the media source on the server, then select the folder you are in.',
  confirmLabel = 'Select this folder',
  showIncludeSubfolders = false,
  showStorageMode = false,
  onSelect,
}: MediaFolderPickerProps) {
  const hintId = React.useId()
  const modeName = React.useId()
  const contentRef = React.useRef<HTMLDivElement>(null)
  // The folder to list; null is the top, whatever the caller may open first.
  const [target, setTarget] = React.useState<string | null>(null)
  // The topmost folder of the last listing, so the breadcrumb still shows
  // (and goes back up) when the folder asked for cannot be opened.
  const [knownRoot, setKnownRoot] = React.useState('')
  const [includeSubfolders, setIncludeSubfolders] = React.useState(false)
  const [storageMode, setStorageMode] = React.useState<WatchedFolderStorageMode>('link')
  const [selecting, setSelecting] = React.useState(false)
  const [selectError, setSelectError] = React.useState<string | null>(null)

  // Start again at the top each time the dialog opens, in the same render, so
  // the last visit's folder never shows even for a moment.
  const [wasOpen, setWasOpen] = React.useState(open)
  if (open !== wasOpen) {
    setWasOpen(open)
    if (open) {
      setTarget(null)
      setKnownRoot('')
      setIncludeSubfolders(false)
      setStorageMode('link')
      setSelectError(null)
    }
  }

  const { data, error, isValidating, mutate } = useSWR<MediaBrowseResponse>(
    open ? browseUrl(projectId, target, wholeRoot) : null,
    (url: string) => api.get<MediaBrowseResponse>(url),
    // A refusal (400, 404, 503) stands until Retry, and a listing is not worth
    // reading again behind the user's back.
    { revalidateOnFocus: false, revalidateOnReconnect: false, shouldRetryOnError: false },
  )

  const here = data?.path ?? target
  const crumbs = here === null ? [] : crumbsFor(data?.root_path ?? knownRoot, here)

  function browse(path: string) {
    if (data) setKnownRoot(data.root_path)
    setTarget(path)
    setSelectError(null)
  }

  async function select() {
    if (!data) return
    setSelectError(null)
    setSelecting(true)
    try {
      const subfolders = showIncludeSubfolders && includeSubfolders
      if (showStorageMode) await onSelect(data.path, subfolders, storageMode)
      else await onSelect(data.path, subfolders)
      onOpenChange(false)
    } catch (err) {
      setSelectError(errorText(err, 'This folder could not be selected'))
    } finally {
      setSelecting(false)
    }
  }

  let list: React.ReactNode
  if (error) {
    list = (
      <div role="alert" className="space-y-3 px-5 py-5">
        <p className="text-sm text-status-error">{errorText(error, 'The folders could not be loaded')}</p>
        <Button variant="secondary" size="sm" onClick={() => void mutate()} loading={isValidating}>
          Retry
        </Button>
      </div>
    )
  } else if (!data) {
    list = (
      <div role="status" aria-label="Loading folders" className="space-y-2 px-5 py-4">
        <Skeleton className="h-8 w-full" />
        <Skeleton className="h-8 w-4/5" />
        <Skeleton className="h-8 w-2/3" />
      </div>
    )
  } else if (data.entries.length === 0) {
    list = <p className="px-5 py-10 text-center text-sm text-text-tertiary">No subfolders</p>
  } else {
    list = (
      <ul aria-label="Subfolders" className="py-1">
        {data.entries.map((entry) => (
          <li key={entry.path}>
            <button
              type="button"
              onClick={() => browse(entry.path)}
              className="flex w-full items-center gap-2.5 px-5 py-2 text-left transition-colors hover:bg-bg-hover focus-visible:bg-bg-hover focus-visible:outline-none"
            >
              <FolderIcon aria-hidden="true" className="h-4 w-4 shrink-0 text-text-tertiary" />
              <span className="min-w-0 flex-1 truncate text-sm text-text-primary">{entry.name}</span>
              <ChevronRight aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-text-tertiary" />
            </button>
          </li>
        ))}
      </ul>
    )
  }

  return (
    <Dialog.Root
      open={open}
      onOpenChange={(next) => {
        if (!selecting) onOpenChange(next)
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-black/60 backdrop-blur-sm data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0" />
        <Dialog.Content
          ref={contentRef}
          // On the dialog itself rather than its first button, so the title is read first.
          onOpenAutoFocus={(e) => {
            e.preventDefault()
            contentRef.current?.focus()
          }}
          className={cn(
            'fixed left-1/2 top-1/2 z-50 flex max-h-[85vh] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 flex-col outline-none data-[state=open]:slide-in-from-left-1/2 data-[state=open]:slide-in-from-top-[48%] data-[state=closed]:slide-out-to-left-1/2 data-[state=closed]:slide-out-to-top-[48%]',
            'rounded-xl border border-border bg-bg-secondary shadow-2xl',
            'data-[state=open]:animate-in data-[state=closed]:animate-out',
            'data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0',
            'data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95',
          )}
        >
          <div className="flex items-start gap-3 border-b border-border px-5 py-4">
            <div className="min-w-0 flex-1">
              <Dialog.Title className="text-sm font-semibold text-text-primary">{title}</Dialog.Title>
              <Dialog.Description className="mt-1 text-xs text-text-tertiary">{description}</Dialog.Description>
            </div>
            <Dialog.Close
              aria-label="Close"
              className="flex h-6 w-6 shrink-0 items-center justify-center rounded text-text-tertiary transition-colors hover:bg-bg-hover hover:text-text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              <X className="h-4 w-4" />
            </Dialog.Close>
          </div>

          {crumbs.length > 0 ? (
            <nav aria-label="Folder path" className="border-b border-border px-5 py-2.5">
              <ol className="flex flex-wrap items-center gap-x-1 gap-y-0.5 text-sm">
                {crumbs.map((crumb, i) => (
                  <li key={crumb.path} className="flex min-w-0 items-center gap-1">
                    {i > 0 && <ChevronRight aria-hidden="true" className="h-3 w-3 shrink-0 text-text-tertiary" />}
                    {i === crumbs.length - 1 ? (
                      <span aria-current="page" className="max-w-[12rem] truncate font-medium text-text-primary">
                        {crumb.label}
                      </span>
                    ) : (
                      <button
                        type="button"
                        onClick={() => browse(crumb.path)}
                        className="max-w-[12rem] truncate rounded text-text-secondary transition-colors hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      >
                        {crumb.label}
                      </button>
                    )}
                  </li>
                ))}
              </ol>
            </nav>
          ) : (
            !error && (
              <div aria-hidden="true" className="border-b border-border px-5 py-3.5">
                <Skeleton className="h-4 w-40" />
              </div>
            )
          )}

          <div className="min-h-[12rem] flex-1 overflow-y-auto">{list}</div>

          {data?.truncated && !error && (
            <p className="border-t border-border px-5 py-2 text-xs text-text-tertiary">
              Only the first subfolders are listed. This folder has more.
            </p>
          )}

          {showIncludeSubfolders && (
            <div className="space-y-1 border-t border-border px-5 py-3">
              <label className="flex cursor-pointer items-center gap-2 text-sm text-text-primary">
                <input
                  type="checkbox"
                  checked={includeSubfolders}
                  onChange={(e) => setIncludeSubfolders(e.target.checked)}
                  aria-describedby={hintId}
                  className="h-4 w-4 shrink-0 cursor-pointer rounded border-border accent-accent [color-scheme:auto] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                />
                Include subfolders
              </label>
              <p id={hintId} className="pl-6 text-xs text-text-tertiary">
                Also add videos from every folder inside the one you select.
              </p>
            </div>
          )}

          {showStorageMode && (
            <fieldset className="space-y-2 border-t border-border px-5 py-3">
              <legend className="sr-only">How the videos reach the project</legend>
              {STORAGE_MODE_CHOICES.map((choice) => {
                const hintFor = `${modeName}-${choice.value}`
                return (
                  <div key={choice.value} className="space-y-0.5">
                    <label className="flex cursor-pointer items-center gap-2 text-sm text-text-primary">
                      <input
                        type="radio"
                        name={modeName}
                        value={choice.value}
                        checked={storageMode === choice.value}
                        onChange={() => setStorageMode(choice.value)}
                        aria-describedby={hintFor}
                        className="h-4 w-4 shrink-0 cursor-pointer accent-accent [color-scheme:auto] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      />
                      {choice.label}
                    </label>
                    <p id={hintFor} className="pl-6 text-xs text-text-tertiary">
                      {choice.hint}
                    </p>
                  </div>
                )
              })}
            </fieldset>
          )}

          {selectError && (
            <p role="alert" className="border-t border-border px-5 pt-3 text-xs text-status-error">
              {selectError}
            </p>
          )}

          <div className="flex items-center justify-end gap-2 border-t border-border px-5 py-3">
            <Button variant="secondary" size="sm" onClick={() => onOpenChange(false)} disabled={selecting}>
              Cancel
            </Button>
            <Button size="sm" onClick={() => void select()} disabled={!data || !!error} loading={selecting}>
              {confirmLabel}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
