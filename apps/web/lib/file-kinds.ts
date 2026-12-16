/**
 * What kind of file an asset that is not media holds, for its icon.
 *
 * Decided from the file's extension first and its MIME type second. The
 * extension is the better evidence: a browser reports "" or
 * `application/octet-stream` for most of the formats a production passes
 * around (a project file, a LUT, a font), and the server records what the
 * browser said.
 */

export type FileKind =
  | 'pdf'
  | 'document'
  | 'spreadsheet'
  | 'presentation'
  | 'text'
  | 'archive'
  | 'code'
  | 'font'
  | 'design'
  | 'project'
  | 'subtitle'
  | 'generic'

const KIND_BY_EXTENSION: Readonly<Record<string, FileKind>> = {
  pdf: 'pdf',
  doc: 'document', docx: 'document', odt: 'document', rtf: 'document', pages: 'document',
  xls: 'spreadsheet', xlsx: 'spreadsheet', csv: 'spreadsheet', tsv: 'spreadsheet',
  ods: 'spreadsheet', numbers: 'spreadsheet',
  ppt: 'presentation', pptx: 'presentation', odp: 'presentation', key: 'presentation',
  txt: 'text', md: 'text', log: 'text',
  zip: 'archive', rar: 'archive', '7z': 'archive', tar: 'archive', gz: 'archive',
  tgz: 'archive', bz2: 'archive', xz: 'archive', dmg: 'archive', iso: 'archive',
  // No `ts`: in a media review tool a .ts is an MPEG transport stream far more
  // often than TypeScript, so it is a plain file, like .mts and .m2ts.
  json: 'code', xml: 'code', html: 'code', htm: 'code', css: 'code', js: 'code',
  py: 'code', sh: 'code', yaml: 'code', yml: 'code',
  ttf: 'font', otf: 'font', woff: 'font', woff2: 'font',
  psd: 'design', psb: 'design', ai: 'design', eps: 'design', svg: 'design',
  sketch: 'design', fig: 'design', indd: 'design', xd: 'design',
  prproj: 'project', aep: 'project', drp: 'project', fcpxml: 'project', edl: 'project',
  aaf: 'project', otio: 'project', cube: 'project', lut: 'project',
  srt: 'subtitle', vtt: 'subtitle', ass: 'subtitle', sbv: 'subtitle', scc: 'subtitle',
}

/** Exact MIME types, for a file whose extension says nothing. */
const KIND_BY_MIME: Readonly<Record<string, FileKind>> = {
  'application/pdf': 'pdf',
  'application/msword': 'document',
  'application/rtf': 'document',
  'application/vnd.oasis.opendocument.text': 'document',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'document',
  'application/vnd.ms-excel': 'spreadsheet',
  'application/vnd.oasis.opendocument.spreadsheet': 'spreadsheet',
  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'spreadsheet',
  'text/csv': 'spreadsheet',
  'application/vnd.ms-powerpoint': 'presentation',
  'application/vnd.oasis.opendocument.presentation': 'presentation',
  'application/vnd.openxmlformats-officedocument.presentationml.presentation': 'presentation',
  'application/zip': 'archive',
  'application/x-zip-compressed': 'archive',
  'application/x-7z-compressed': 'archive',
  'application/vnd.rar': 'archive',
  'application/x-rar-compressed': 'archive',
  'application/x-tar': 'archive',
  'application/gzip': 'archive',
  'application/json': 'code',
  'application/xml': 'code',
  'text/xml': 'code',
  'text/html': 'code',
  'text/css': 'code',
  'text/javascript': 'code',
  'image/svg+xml': 'design',
  'image/vnd.adobe.photoshop': 'design',
  'application/postscript': 'design',
  'text/vtt': 'subtitle',
}

/** `name`'s extension, lower case and without its dot; '' when it has none.
 *  A name without a dot has none: "README" is a file name, not the extension
 *  "readme". An extension on its own is passed with its dot (".zip"); see
 *  `assetFileHint`, which turns a share listing's bare `file_extension` into one. */
export function fileExtension(name: string | null | undefined): string {
  if (!name) return ''
  const dot = name.lastIndexOf('.')
  if (dot < 0) return ''
  return name.slice(dot + 1).toLowerCase()
}

/** A share listing's bare `file_extension` ("zip") as a name the helpers here
 *  read (".zip"), or null when there is none. */
export function extensionAsFileName(extension: string | null | undefined): string | null {
  return extension ? `.${extension}` : null
}

/** The kind of a file, from its name (or ".ext") and its MIME type. */
export function fileKindFor(name?: string | null, mimeType?: string | null): FileKind {
  const byExtension = KIND_BY_EXTENSION[fileExtension(name)]
  if (byExtension) return byExtension
  const mime = (mimeType ?? '').toLowerCase()
  const byMime = KIND_BY_MIME[mime]
  if (byMime) return byMime
  if (mime.startsWith('font/')) return 'font'
  if (mime.startsWith('text/')) return 'text'
  return 'generic'
}

/** What a kind is called where the type of an asset is written out. */
export const FILE_KIND_LABELS: Readonly<Record<FileKind, string>> = {
  pdf: 'PDF',
  document: 'Document',
  spreadsheet: 'Spreadsheet',
  presentation: 'Presentation',
  text: 'Text',
  archive: 'Archive',
  code: 'Code',
  font: 'Font',
  design: 'Design file',
  project: 'Project file',
  subtitle: 'Subtitles',
  generic: 'File',
}

/** The parts of an asset, in any of the shapes the API sends one, that say
 *  what file it holds. */
export interface FileBearing {
  asset_type: string
  /** Team listings: the latest version's file. */
  latest_version?: { files?: Array<{ original_filename?: string | null; mime_type?: string | null }> } | null
  /** Share listings, which send the extension (no dot) and nothing else of the name. */
  file_extension?: string | null
}

/** The name (or ".ext", from a share listing) and MIME type of the file an
 *  asset holds. */
export function assetFileHint(asset: FileBearing): { name: string | null; mimeType: string | null } {
  const file = asset.latest_version?.files?.[0]
  return {
    name: file?.original_filename ?? extensionAsFileName(asset.file_extension),
    mimeType: file?.mime_type ?? null,
  }
}

/**
 * `name` with the extension of `fileName` (a file's name, or ".ext") on its
 * end, unless it is there already or there is none.
 */
export function nameWithExtension(name: string, fileName: string | null | undefined): string {
  const extension = fileExtension(fileName)
  if (!extension || name.toLowerCase().endsWith(`.${extension}`)) return name
  return `${name}.${extension}`
}

/**
 * The name an asset is shown under. An asset's own name carries no extension.
 * For media that is right: the thumbnail says what it is. A file that is not
 * media has no thumbnail, and "Budget" could be a sheet or a PDF, so it is
 * shown with the extension it was uploaded with: "Budget.xlsx". A name is
 * still stored, renamed and searched without it.
 */
export function assetDisplayName(asset: FileBearing & { name: string }): string {
  if (asset.asset_type !== 'file') return asset.name
  return nameWithExtension(asset.name, assetFileHint(asset).name)
}

/** The kind of file an asset that is not media holds. */
export function assetFileKind(asset: FileBearing): FileKind {
  const { name, mimeType } = assetFileHint(asset)
  return fileKindFor(name, mimeType)
}

/** How an asset's type reads in a details panel: "Video", "Image carousel",
 *  and for a file that is not media its kind ("Archive", "PDF"). */
export function assetTypeLabel(asset: FileBearing): string {
  if (asset.asset_type === 'file') return FILE_KIND_LABELS[assetFileKind(asset)]
  const words = asset.asset_type.replace(/_/g, ' ')
  return words.charAt(0).toUpperCase() + words.slice(1)
}
