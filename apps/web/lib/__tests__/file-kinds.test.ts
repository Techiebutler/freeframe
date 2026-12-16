/**
 * Which icon a file that is not media gets: its kind, from its extension
 * first and its MIME type second.
 */
import { describe, it, expect } from 'vitest'

import {
  assetFileHint, assetFileKind, assetTypeLabel, fileExtension, fileKindFor, FILE_KIND_LABELS,
  type FileKind,
} from '../file-kinds'

describe('fileExtension', () => {
  it('is the last extension, lower case and without its dot', () => {
    expect(fileExtension('Brief.ZIP')).toBe('zip')
    expect(fileExtension('archive.tar.gz')).toBe('gz')
    expect(fileExtension('Q3 Budget (final).xlsx')).toBe('xlsx')
  })

  it('takes an extension on its own only with its dot', () => {
    expect(fileExtension('.zip')).toBe('zip')
    // Without a dot it is a file's name: README, Makefile, a file called "pdf".
    expect(fileExtension('zip')).toBe('')
    expect(fileExtension('README')).toBe('')
  })

  it('is empty for a name without one', () => {
    expect(fileExtension('a name with no extension')).toBe('')
    expect(fileExtension('')).toBe('')
    expect(fileExtension(null)).toBe('')
    expect(fileExtension(undefined)).toBe('')
  })
})

describe('fileKindFor', () => {
  it.each<[string, FileKind]>([
    ['contract.pdf', 'pdf'],
    ['notes.docx', 'document'],
    ['budget.xlsx', 'spreadsheet'],
    ['shots.csv', 'spreadsheet'],
    ['pitch.pptx', 'presentation'],
    ['pitch.key', 'presentation'],
    ['readme.txt', 'text'],
    ['rushes.zip', 'archive'],
    ['rushes.7z', 'archive'],
    ['rushes.tar.gz', 'archive'],
    ['timeline.json', 'code'],
    ['Inter.woff2', 'font'],
    ['poster.psd', 'design'],
    ['logo.svg', 'design'],
    ['cut.prproj', 'project'],
    ['grade.cube', 'project'],
    ['captions.srt', 'subtitle'],
    ['captions.vtt', 'subtitle'],
  ])('%s is %s', (name, kind) => {
    expect(fileKindFor(name)).toBe(kind)
  })

  it('goes by the extension whatever its case', () => {
    expect(fileKindFor('RUSHES.ZIP')).toBe('archive')
  })

  it('goes by the extension before the MIME type', () => {
    // What a browser reports for most of these is no evidence at all.
    expect(fileKindFor('cut.prproj', 'application/octet-stream')).toBe('project')
    expect(fileKindFor('rushes.zip', 'text/plain')).toBe('archive')
  })

  it('falls back to the MIME type for an extension it does not know', () => {
    expect(fileKindFor('download', 'application/pdf')).toBe('pdf')
    expect(fileKindFor('thing.bin', 'application/zip')).toBe('archive')
    expect(fileKindFor(null, 'font/woff2')).toBe('font')
    expect(fileKindFor(null, 'text/markdown')).toBe('text')
    expect(fileKindFor(null, 'IMAGE/SVG+XML')).toBe('design')
  })

  // Media FreeFrame does not transcode uploads as a file. A .ts there is an
  // MPEG transport stream, not TypeScript, whatever type the browser declared.
  it.each(['feed.ts', 'feed.mts', 'feed.m2ts'])('%s, a transport stream, is generic', (name) => {
    expect(fileKindFor(name)).toBe('generic')
    expect(fileKindFor(name, 'video/mp2t')).toBe('generic')
    expect(fileKindFor(name, 'application/octet-stream')).toBe('generic')
    expect(fileKindFor(name, '')).toBe('generic')
  })

  it('is generic when nothing says otherwise', () => {
    expect(fileKindFor('thing.xyz', 'application/octet-stream')).toBe('generic')
    expect(fileKindFor(null, null)).toBe('generic')
    expect(fileKindFor()).toBe('generic')
  })

  it('has a label for every kind', () => {
    for (const label of Object.values(FILE_KIND_LABELS)) expect(label).not.toBe('')
  })
})

describe('an asset\'s file', () => {
  const teamAsset = {
    asset_type: 'file',
    latest_version: { files: [{ original_filename: 'rushes.zip', mime_type: 'application/zip' }] },
  }

  it('is read from the latest version in a team listing', () => {
    expect(assetFileHint(teamAsset)).toEqual({ name: 'rushes.zip', mimeType: 'application/zip' })
    expect(assetFileKind(teamAsset)).toBe('archive')
  })

  it('is read from the extension in a share listing', () => {
    expect(assetFileHint({ asset_type: 'file', file_extension: 'pdf' })).toEqual({ name: '.pdf', mimeType: null })
    expect(assetFileKind({ asset_type: 'file', file_extension: 'pdf' })).toBe('pdf')
  })

  it('is generic for a transport stream in a share listing, which sends only the extension', () => {
    expect(assetFileKind({ asset_type: 'file', file_extension: 'ts' })).toBe('generic')
    expect(assetTypeLabel({ asset_type: 'file', file_extension: 'ts' })).toBe('File')
  })

  it('is generic for an asset that carries neither', () => {
    expect(assetFileKind({ asset_type: 'file' })).toBe('generic')
    expect(assetFileKind({ asset_type: 'file', latest_version: null, file_extension: null })).toBe('generic')
  })
})

describe('assetTypeLabel', () => {
  it('names a file that is not media by its kind', () => {
    expect(assetTypeLabel({ asset_type: 'file', file_extension: 'zip' })).toBe('Archive')
    expect(assetTypeLabel({ asset_type: 'file', file_extension: 'pdf' })).toBe('PDF')
    expect(assetTypeLabel({ asset_type: 'file' })).toBe('File')
  })

  it('names media by its type, as before', () => {
    expect(assetTypeLabel({ asset_type: 'video' })).toBe('Video')
    expect(assetTypeLabel({ asset_type: 'image_carousel' })).toBe('Image carousel')
  })
})

describe('assetDisplayName', () => {
  it('leaves the name of a media asset as it is', async () => {
    const { assetDisplayName } = await import('../file-kinds')
    expect(
      assetDisplayName({
        name: 'Hero Spot',
        asset_type: 'video',
        latest_version: { files: [{ original_filename: 'Hero Spot.mp4' }] },
      }),
    ).toBe('Hero Spot')
  })

  it('adds the extension of the uploaded file to a file that is not media', async () => {
    const { assetDisplayName } = await import('../file-kinds')
    expect(
      assetDisplayName({
        name: 'Budget Q2',
        asset_type: 'file',
        latest_version: { files: [{ original_filename: 'Budget Q2.XLSX' }] },
      }),
    ).toBe('Budget Q2.xlsx')
  })

  it('keeps the extension after a rename, and reads the one a share listing sends', async () => {
    const { assetDisplayName } = await import('../file-kinds')
    expect(
      assetDisplayName({
        name: 'Final budget',
        asset_type: 'file',
        latest_version: { files: [{ original_filename: 'Budget Q2.xlsx' }] },
      }),
    ).toBe('Final budget.xlsx')
    expect(assetDisplayName({ name: 'Call Sheet', asset_type: 'file', file_extension: 'pdf' })).toBe('Call Sheet.pdf')
  })

  it('does not add an extension twice, or one that is not there', async () => {
    const { assetDisplayName, nameWithExtension } = await import('../file-kinds')
    expect(assetDisplayName({ name: 'notes.TXT', asset_type: 'file', file_extension: 'txt' })).toBe('notes.TXT')
    expect(assetDisplayName({ name: 'Makefile', asset_type: 'file', file_extension: null })).toBe('Makefile')
    expect(nameWithExtension('Makefile', null)).toBe('Makefile')
  })

  it.each(['README', 'LICENSE', 'Makefile', 'notes', 'pdf'])(
    'shows a file named %s, with no dot, under its own name and no kind',
    async (filename) => {
      const { assetDisplayName } = await import('../file-kinds')
      const asset = {
        name: filename,
        asset_type: 'file',
        latest_version: { files: [{ original_filename: filename, mime_type: 'application/octet-stream' }] },
      }
      expect(assetDisplayName(asset)).toBe(filename)
      expect(assetFileKind(asset)).toBe('generic')
    },
  )
})
