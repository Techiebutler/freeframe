'use client'

import * as React from 'react'
import { FileText, Film, ImageIcon, Download, Trash2 } from 'lucide-react'
import { cn, formatBytes } from '@/lib/utils'
import type { CommentAttachmentInfo } from '@/hooks/use-comments'

// ─── Props ────────────────────────────────────────────────────────────────────

interface CommentAttachmentProps {
  attachment: CommentAttachmentInfo
  isOwn?: boolean
  onDelete?: (attachmentId: string) => Promise<void>
  className?: string
}

// ─── File type icon helper ─────────────────────────────────────────────────────

function FileIcon({ contentType, className }: { contentType: string; className?: string }) {
  if (contentType.startsWith('image/')) return <ImageIcon className={cn('h-5 w-5', className)} />
  if (contentType.startsWith('video/')) return <Film className={cn('h-5 w-5', className)} />
  return <FileText className={cn('h-5 w-5', className)} />
}

// ─── Component ────────────────────────────────────────────────────────────────

export function CommentAttachment({
  attachment,
  isOwn,
  onDelete,
  className,
}: CommentAttachmentProps) {
  const [deleting, setDeleting] = React.useState(false)
  const [imageError, setImageError] = React.useState(false)

  async function handleDelete() {
    if (!onDelete) return
    setDeleting(true)
    try {
      await onDelete(attachment.id)
    } finally {
      setDeleting(false)
    }
  }

  const isImage = attachment.content_type.startsWith('image/') && !imageError
  const isVideo = attachment.content_type.startsWith('video/')

  return (
    <div
      className={cn(
        'group relative overflow-hidden rounded-lg border border-border bg-bg-secondary',
        className,
      )}
    >
      {/* Image preview */}
      {isImage && (
        <div className="relative">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src={attachment.url}
            alt={attachment.file_name}
            className="max-h-48 w-full object-cover"
            onError={() => setImageError(true)}
          />
          {/* Overlay on hover */}
          <div className="absolute inset-0 flex items-center justify-center gap-2 bg-black/50 opacity-0 group-hover:opacity-100 pointer-coarse:opacity-100 transition-opacity">
            <a
              href={attachment.url}
              target="_blank"
              rel="noopener noreferrer"
              download={attachment.file_name}
              className="inline-flex h-8 w-8 items-center justify-center rounded-full bg-white/20 text-white hover:bg-white/30 transition-colors"
              title="Download"
            >
              <Download className="h-4 w-4" />
            </a>
            {isOwn && onDelete && (
              <button
                className="inline-flex h-8 w-8 items-center justify-center rounded-full bg-status-error/80 text-white hover:bg-status-error transition-colors disabled:opacity-50"
                onClick={handleDelete}
                disabled={deleting}
                title="Delete attachment"
              >
                <Trash2 className="h-4 w-4" />
              </button>
            )}
          </div>
        </div>
      )}

      {/* Video: plays inline, original file (no transcode) */}
      {isVideo && !isImage && (
        // eslint-disable-next-line no-restricted-syntax -- un-transcoded comment attachment preview
        <video
          src={attachment.url}
          className="block max-h-72 w-full bg-black object-contain"
          controls
          playsInline
          preload="metadata"
        />
      )}

      {/* File info row */}
      <div className="flex items-center gap-2 px-3 py-2">
        <div className="shrink-0 text-text-tertiary">
          <FileIcon contentType={attachment.content_type} />
        </div>

        <div className="flex-1 min-w-0">
          <p className="truncate text-xs font-medium text-text-primary">
            {attachment.file_name}
          </p>
          <p className="text-2xs text-text-tertiary">
            {formatBytes(attachment.file_size)}
          </p>
        </div>

        <div className="flex items-center gap-1 shrink-0">
          <a
            href={attachment.url}
            target="_blank"
            rel="noopener noreferrer"
            download={attachment.file_name}
            className="inline-flex h-7 w-7 items-center justify-center rounded text-text-tertiary hover:bg-bg-hover hover:text-text-secondary transition-colors"
            title="Download"
          >
            <Download className="h-3.5 w-3.5" />
          </a>
          {isOwn && onDelete && (
            <button
              className="inline-flex h-7 w-7 items-center justify-center rounded text-text-tertiary hover:bg-bg-hover hover:text-status-error transition-colors disabled:opacity-50"
              onClick={handleDelete}
              disabled={deleting}
              title="Delete attachment"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
