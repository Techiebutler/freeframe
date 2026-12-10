/** The thumbnail URL the thumbnail menu got back, for the version it changed. */
export interface PosterAfterChange {
  versionId: string
  url: string | null
}

/**
 * The player's poster on the review page.
 *
 * The asset's `thumbnail_url` belongs to its current version, so it is the
 * poster only while that version is on screen. After the thumbnail menu
 * changes that version's thumbnail, the URL loaded with the page names an
 * object the server has just deleted; the URL the menu got back replaces it,
 * for that version only, so switching versions and back keeps it.
 */
export function videoPoster(
  version: { id: string; is_current?: boolean | null } | null | undefined,
  assetThumbnailUrl: string | null | undefined,
  afterChange: PosterAfterChange | null,
): string | undefined {
  if (!version?.is_current) return undefined
  if (afterChange && afterChange.versionId === version.id) return afterChange.url ?? undefined
  return assetThumbnailUrl ?? undefined
}
