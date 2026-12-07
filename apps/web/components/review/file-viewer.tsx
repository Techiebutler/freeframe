'use client'

/**
 * What the review screen shows for an asset that is not media: the icon of
 * its kind, its name and size, and a Download button.
 *
 * There is no preview. The file is stored as it was uploaded and nothing
 * renders it, so a download is the only way to see what is in it. Comments
 * work as on any asset, without a timecode or a drawing.
 */
import * as React from 'react'
import { Download } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { FileTypeIcon } from '@/components/shared/file-type-icon'
import { FILE_KIND_LABELS, fileExtension, fileKindFor } from '@/lib/file-kinds'
import { cn, formatBytes } from '@/lib/utils'

export interface FileViewerProps {
  /** The name shown: the uploaded file's own name where it is known, else the asset's. */
  name: string
  /** The uploaded file's name or bare extension, which decides the icon. */
  fileName?: string | null
  mimeType?: string | null
  sizeBytes?: number | null
  /** Left out where the viewer may not download, and the button with it. */
  onDownload?: () => void | Promise<void>
  className?: string
}

export function FileViewer({ name, fileName, mimeType, sizeBytes, onDownload, className }: FileViewerProps) {
  const [busy, setBusy] = React.useState(false)
  const kind = fileKindFor(fileName, mimeType)
  const extension = fileExtension(fileName)
  const details = [
    FILE_KIND_LABELS[kind],
    extension ? extension.toUpperCase() : null,
    sizeBytes != null && sizeBytes > 0 ? formatBytes(sizeBytes) : null,
  ].filter((part, i, all) => part && all.indexOf(part) === i)

  const download = async () => {
    if (!onDownload || busy) return
    setBusy(true)
    try {
      await onDownload()
    } finally {
      setBusy(false)
    }
  }

  return (
    <div
      data-testid="file-viewer"
      className={cn('flex flex-1 min-h-0 items-center justify-center overflow-auto p-6', className)}
    >
      <div className="flex max-w-sm flex-col items-center gap-4 text-center">
        <div className="flex h-28 w-28 items-center justify-center rounded-3xl bg-bg-tertiary text-text-secondary">
          <FileTypeIcon kind={kind} className="h-16 w-16" />
        </div>
        <div className="min-w-0 max-w-full">
          <p className="break-words text-sm font-medium text-text-primary">{name}</p>
          <p className="mt-1 text-xs text-text-tertiary">{details.join(' · ')}</p>
        </div>
        <p className="text-xs text-text-tertiary">
          This file has no preview.{onDownload ? ' Download it to open it.' : ''}
        </p>
        {onDownload && (
          <Button size="sm" onClick={() => void download()} loading={busy}>
            {!busy && <Download className="h-4 w-4" />}
            Download
          </Button>
        )}
      </div>
    </div>
  )
}
