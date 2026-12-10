'use client'

import * as React from 'react'
import { Camera, ImageIcon, ImageUp, Loader2, RotateCcw } from 'lucide-react'

import { api } from '@/lib/api'
import { cn, formatTimecode } from '@/lib/utils'
import { DotsMenu, MenuAction, MenuSeparator } from '@/components/shared/item-menu'
import { useToast } from '@/components/shared/toast'

interface ThumbnailResponse {
  thumbnail_url: string | null
  custom: boolean
}

/**
 * A video version's thumbnail, chosen by hand (#703), for the review page's
 * top bar. Editors and owners only; the page decides whether to show it.
 *
 * "Use current frame" is the main path: scrub, pause, set. It sends the
 * player's time and the server takes that frame from the original upload, so
 * the thumbnail never depends on which quality the player happened to be
 * streaming. "Upload image" takes a JPEG or PNG. "Reset to automatic" shows
 * only while a chosen thumbnail is in place, and is instant: the generated one
 * was kept.
 */
export function ThumbnailMenu({
  assetId,
  versionId,
  currentTime,
  hasCustom,
  onChanged,
  variant = 'button',
  compact = false,
}: {
  assetId: string
  versionId: string
  /** The player's position in seconds, read when the menu entry is picked. */
  currentTime: number
  hasCustom: boolean
  /** Refetch whatever shows the thumbnail. */
  onChanged: () => void
  /**
   * `icon` is a transport-bar button beside the player's other controls;
   * `button` the labelled top-bar button.
   */
  variant?: 'icon' | 'button'
  /** The player's touch size: its compact row uses 44px targets. */
  compact?: boolean
}) {
  const toast = useToast()
  const [busy, setBusy] = React.useState(false)
  const fileInput = React.useRef<HTMLInputElement>(null)
  const base = `/assets/${assetId}/versions/${versionId}/thumbnail`

  const run = async (work: () => Promise<ThumbnailResponse>, done: string) => {
    setBusy(true)
    try {
      await work()
      onChanged()
      toast.success(done)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Could not change the thumbnail')
    } finally {
      setBusy(false)
    }
  }

  const setFromFrame = () =>
    run(
      () => api.put<ThumbnailResponse>(base, { time_seconds: Math.max(0, currentTime) }),
      `Thumbnail set to the frame at ${formatTimecode(currentTime)}`,
    )

  const uploadImage = (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return run(() => api.upload<ThumbnailResponse>(`${base}/image`, form), 'Thumbnail image uploaded')
  }

  const reset = () => run(() => api.delete<ThumbnailResponse>(base), 'Thumbnail reset to automatic')

  return (
    <>
      <input
        ref={fileInput}
        type="file"
        accept="image/jpeg,image/png"
        className="hidden"
        data-testid="thumbnail-image-input"
        onChange={(e) => {
          const file = e.target.files?.[0]
          e.target.value = ''
          if (file) void uploadImage(file)
        }}
      />
      <DotsMenu
        items={
          <>
            <MenuAction icon={Camera} onSelect={() => void setFromFrame()}>
              Use current frame ({formatTimecode(currentTime)})
            </MenuAction>
            <MenuAction icon={ImageUp} onSelect={() => fileInput.current?.click()}>
              Upload image…
            </MenuAction>
            {hasCustom && (
              <>
                <MenuSeparator />
                <MenuAction icon={RotateCcw} onSelect={() => void reset()}>
                  Reset to automatic
                </MenuAction>
              </>
            )}
          </>
        }
      >
        {variant === 'icon' ? (
          <button
            type="button"
            disabled={busy}
            aria-label="Thumbnail"
            title="Set the thumbnail"
            className={cn(
              'flex items-center justify-center rounded text-text-tertiary hover:text-text-primary hover:bg-bg-hover transition-colors disabled:opacity-60',
              compact ? 'h-11 w-11' : 'h-7 w-7',
            )}
          >
            {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <ImageIcon className="h-4 w-4" />}
          </button>
        ) : (
          <button
            type="button"
            disabled={busy}
            className="inline-flex items-center gap-1.5 rounded-md px-2.5 h-8 text-xs font-medium border border-border text-text-secondary hover:text-text-primary hover:bg-bg-hover transition-colors disabled:opacity-60"
            title="Set the thumbnail"
          >
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <ImageIcon className="h-3.5 w-3.5" />}
            Thumbnail
          </button>
        )}
      </DotsMenu>
    </>
  )
}
