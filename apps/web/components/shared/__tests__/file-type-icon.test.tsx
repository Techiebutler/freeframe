/**
 * The icons of files that are not media, and the one icon every listing draws
 * for an asset with no thumbnail.
 */
import { describe, it, expect } from 'vitest'
import { render } from '@testing-library/react'

import { AssetTypeIcon, FileTypeIcon } from '../file-type-icon'
import { FILE_KIND_LABELS, type FileKind } from '@/lib/file-kinds'

const KINDS = Object.keys(FILE_KIND_LABELS) as FileKind[]
const svgOf = (container: HTMLElement) => container.querySelector('svg')!

describe('FileTypeIcon', () => {
  it.each(KINDS)('draws the %s icon as a vector', (kind) => {
    const { container } = render(<FileTypeIcon kind={kind} className="h-4 w-4" />)
    const svg = svgOf(container)

    expect(svg).toBeInTheDocument()
    expect(svg.getAttribute('viewBox')).toBe('0 0 24 24')
    expect(svg.getAttribute('data-file-kind')).toBe(kind)
    // Sized by its class, as an icon from the icon set is.
    expect(svg).toHaveClass('h-4', 'w-4')
    // No bitmap and no text: shapes only, so it holds at any size.
    expect(svg.querySelector('image, text')).toBeNull()
    // The page outline every kind shares.
    expect(svg.querySelectorAll(':scope > path')).toHaveLength(2)
  })

  it('gives every kind but the generic one a mark of its own', () => {
    const marks = new Map<string, FileKind>()
    for (const kind of KINDS) {
      const { container, unmount } = render(<FileTypeIcon kind={kind} />)
      const mark = svgOf(container).querySelector('g')!.innerHTML
      if (kind === 'generic') {
        expect(mark).toBe('')
      } else {
        expect(mark).not.toBe('')
        expect({ kind, sameAs: marks.get(mark) }).toEqual({ kind, sameAs: undefined })
        marks.set(mark, kind)
      }
      unmount()
    }
  })

  it.each(KINDS)('draws the %s mark in the brand colour, not a colour of its own', (kind) => {
    const { container } = render(<FileTypeIcon kind={kind} />)
    const mark = svgOf(container).querySelector('g')!
    // `--accent` is what Branding's primary colour sets, so the icon follows it.
    expect(mark.style.color).toBe('var(--accent)')
    expect(mark.getAttribute('color')).toBeNull()
    expect(container.innerHTML).not.toMatch(/#[0-9a-f]{3,8}\b/i)
  })

  it('is decoration beside a name, and an image when it stands alone', () => {
    const plain = render(<FileTypeIcon kind="archive" />)
    expect(svgOf(plain.container).getAttribute('aria-hidden')).toBe('true')
    plain.unmount()

    const named = render(<FileTypeIcon kind="archive" title="Archive" />)
    expect(named.getByRole('img', { name: 'Archive' })).toBeInTheDocument()
  })
})

describe('AssetTypeIcon', () => {
  it('draws the icon of the kind for a file that is not media', () => {
    const { container } = render(
      <AssetTypeIcon
        asset={{ asset_type: 'file', latest_version: { files: [{ original_filename: 'rushes.zip' }] } }}
      />,
    )
    expect(svgOf(container).getAttribute('data-file-kind')).toBe('archive')
  })

  it('reads the extension a share listing sends', () => {
    const { container } = render(<AssetTypeIcon asset={{ asset_type: 'file', file_extension: 'pdf' }} />)
    expect(svgOf(container).getAttribute('data-file-kind')).toBe('pdf')
  })

  it.each(['video', 'audio', 'image', 'image_carousel'])('keeps the %s icon for media', (type) => {
    const { container } = render(<AssetTypeIcon asset={{ asset_type: type }} className="h-6 w-6" />)
    const svg = svgOf(container)
    expect(svg.hasAttribute('data-file-kind')).toBe(false)
    expect(svg).toHaveClass('h-6', 'w-6')
  })

  it('draws something for a type it does not know', () => {
    const { container } = render(<AssetTypeIcon asset={{ asset_type: 'hologram' }} />)
    expect(svgOf(container)).toBeInTheDocument()
  })
})
