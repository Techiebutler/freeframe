'use client'

/**
 * Icons for files that are not media: one page outline, and inside it a mark
 * for the kind of file (a zip's teeth, a sheet's grid, a document's lines).
 *
 * Drawn here and not taken from the icon set, so every kind shares one
 * outline and reads as one family at 16 pixels and at 64. The outline takes
 * `currentColor`, as an icon from the set does; the mark takes the kind's own
 * colour, which is what tells two files apart in a list.
 */
import * as React from 'react'
import { Film, Music, Image as ImageIcon, Images } from 'lucide-react'

import { assetFileKind, type FileBearing, type FileKind } from '@/lib/file-kinds'

/** Mid-tone hues that hold on the light and the dark theme alike. */
const KIND_COLORS: Readonly<Record<FileKind, string>> = {
  pdf: '#ef4444',
  document: '#3b82f6',
  spreadsheet: '#22c55e',
  presentation: '#f97316',
  text: '#94a3b8',
  archive: '#eab308',
  code: '#a855f7',
  font: '#ec4899',
  design: '#06b6d4',
  project: '#8b5cf6',
  subtitle: '#14b8a6',
  generic: '#94a3b8',
}

/** The mark inside the page, in a 24 by 24 box. The page's body runs from
 *  x 5 to 19 and y 10 to 21 below the fold. */
function KindMark({ kind }: { kind: FileKind }) {
  switch (kind) {
    case 'pdf':
      // A filled band, as a PDF's label is drawn, with two lines over it.
      return (
        <>
          <path d="M8 11h8M8 13.5h5" />
          <rect x="7.5" y="16" width="9" height="3.5" rx="0.75" fill="currentColor" stroke="none" />
        </>
      )
    case 'document':
      return <path d="M8 11.5h8M8 14.5h8M8 17.5h5" />
    case 'text':
      return <path d="M8 12h8M8 15h6M8 18h7" />
    case 'spreadsheet':
      return (
        <>
          <rect x="7.5" y="11" width="9" height="8" rx="0.75" />
          <path d="M7.5 15h9M12 11v8" />
        </>
      )
    case 'presentation':
      // Three bars of a chart on a slide.
      return <path d="M8.5 19v-3M12 19v-7M15.5 19v-5" />
    case 'archive':
      // A zip's teeth down the middle, and its pull.
      return (
        <>
          <path d="M12 3.5v1M12 6.5v1M12 9.5v1M12 12.5v1" />
          <rect x="10.5" y="15" width="3" height="4" rx="0.75" />
        </>
      )
    case 'code':
      return <path d="M10 12.5 7.5 15l2.5 2.5M14 12.5l2.5 2.5-2.5 2.5" />
    case 'font':
      // A capital A.
      return <path d="M8.5 19 12 11l3.5 8M9.8 16.2h4.4" />
    case 'design':
      // A square and a circle that overlap.
      return (
        <>
          <rect x="7.5" y="11.5" width="5.5" height="5.5" rx="0.5" />
          <circle cx="14" cy="16.5" r="2.75" />
        </>
      )
    case 'project':
      // Clips on the tracks of a timeline.
      return <path d="M7.5 12h5M10 15h6.5M7.5 18h3.5M13 18h3.5" />
    case 'subtitle':
      // A frame with two lines of text at its foot.
      return (
        <>
          <rect x="7.5" y="11" width="9" height="8" rx="0.75" />
          <path d="M9.5 15h5M10.5 17h3" />
        </>
      )
    default:
      return null
  }
}

export interface FileTypeIconProps extends Omit<React.SVGProps<SVGSVGElement>, 'children'> {
  kind: FileKind
  /** Names the icon for assistive tech. Left out, the icon is decoration and
   *  hidden from it, as it is beside the file's name. */
  title?: string
}

/** A page with the mark of a kind of file. Sized by `className`, as an icon
 *  from the icon set is (`h-4 w-4`). */
export function FileTypeIcon({ kind, title, ...props }: FileTypeIconProps) {
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.5}
      strokeLinecap="round"
      strokeLinejoin="round"
      data-file-kind={kind}
      role={title ? 'img' : undefined}
      aria-label={title}
      aria-hidden={title ? undefined : true}
      {...props}
    >
      {/* The page, with its corner folded down. */}
      <path d="M14 2.5H7A2 2 0 0 0 5 4.5v15a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-12z" />
      <path d="M14 2.5v5h5" />
      <g color={KIND_COLORS[kind]} stroke="currentColor">
        <KindMark kind={kind} />
      </g>
    </svg>
  )
}

const MEDIA_ICONS: Readonly<Record<string, React.ElementType>> = {
  video: Film,
  audio: Music,
  image: ImageIcon,
  image_carousel: Images,
}

/**
 * The icon that stands for an asset where it has no thumbnail: the icon of
 * its media type, or for a file that is not media the icon of its kind.
 */
export function AssetTypeIcon({ asset, className }: { asset: FileBearing; className?: string }) {
  if (asset.asset_type === 'file') {
    return <FileTypeIcon kind={assetFileKind(asset)} className={className} />
  }
  const Icon = MEDIA_ICONS[asset.asset_type] ?? ImageIcon
  return <Icon className={className} />
}
