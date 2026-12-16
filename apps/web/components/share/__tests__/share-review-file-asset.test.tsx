import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { cleanup, render, screen, within } from '@testing-library/react'
import { ShareReviewScreen } from '../share-review-screen'
import { resetShareRequestState } from '@/lib/share-request'

// A share link's stream data sends a file asset's extension bare ("docx"), and
// the review screen turns it into ".docx" before FileViewer reads its kind.
// Without that, a shared DOCX shows as a generic "File" with no extension.

const VERSIONS = [
  { id: 'v1', asset_id: 'a1', version_number: 1, processing_status: 'ready', created_at: '2026-11-18T10:00:00Z' },
]

beforeEach(() => {
  localStorage.clear()
  resetShareRequestState()
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: string) => {
      const url = new URL(input)
      if (url.pathname.endsWith('/auth/refresh')) {
        return { ok: false, status: 401, json: async () => ({ detail: 'Invalid refresh token' }) }
      }
      let body: unknown = {}
      // The same body with or without `version_id`: the provider fetches the
      // stream again for the version on screen and keeps that one's extension.
      if (url.pathname.endsWith('/stream/a1')) {
        body = { name: 'Brief', asset_type: 'file', version_id: 'v1', file_extension: 'docx' }
      } else if (url.pathname.endsWith('/assets/a1/versions')) {
        body = VERSIONS
      } else if (url.pathname.endsWith('/comments') || url.pathname.endsWith('/verdicts')) {
        body = []
      }
      return { ok: true, status: 200, json: async () => body }
    }),
  )
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: true, media: query, onchange: null,
    addEventListener() {}, removeEventListener() {},
    addListener() {}, removeListener() {}, dispatchEvent: () => false,
  }))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  localStorage.clear()
})

describe('ShareReviewScreen on a file asset', () => {
  it('reads the kind from the extension the stream data sends bare', async () => {
    render(<ShareReviewScreen token="t" assetId="a1" assetName="Brief" permission="view" allowDownload showVersions={false} />)

    const viewer = await screen.findByTestId('file-viewer', {}, { timeout: 3000 })
    expect(within(viewer).getByText('Document · DOCX')).toBeInTheDocument()
    expect(viewer.querySelector('svg[data-file-kind="document"]')).not.toBeNull()
  })
})
