/**
 * The share review screen on a portrait phone with the comment textarea
 * focused (#591). Opening the keyboard can make the phone briefly match
 * `(orientation: landscape)` at the same width. That must not switch the layout:
 * the sheet would unmount with its focused textarea and close the keyboard.
 *
 * Everything here is real: ShareReviewScreen, the review store, the sheet and
 * useLandscapeLayout. Only the network, the media queries and the resize event
 * are faked. The media stub reads its state live, as useMediaQuery caches one
 * MediaQueryList per query for the whole module.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react'
import { useReviewStore } from '@/stores/review-store'
import { ShareReviewScreen } from '../share-review-screen'

const LANDSCAPE = '(orientation: landscape)'
const mediaState: Record<string, boolean> = {}
const listeners = new Set<(e: { matches: boolean }) => void>()
const originalWidth = window.innerWidth

function respond(status: number, body: unknown) {
  return { ok: status >= 200 && status < 300, status, json: async () => body }
}

/** Sets the width and orientation together, then fires the change and resize events a rotation or keyboard causes. */
function viewport(width: number, landscape: boolean) {
  window.innerWidth = width
  mediaState[LANDSCAPE] = landscape
  act(() => {
    listeners.forEach((fn) => fn({ matches: landscape }))
    window.dispatchEvent(new Event('resize'))
  })
}

beforeEach(() => {
  useReviewStore.getState().reset()
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.includes('/share/tok/stream/a1')) {
      return respond(200, { name: 'Clip.mp4', asset_type: 'video', url: 'http://example.test/v1.mp4', version_id: 'v1' })
    }
    if (url.includes('/share/tok/assets/a1/versions')) {
      return respond(200, [{ id: 'v1', version_number: 1, processing_status: 'ready', created_at: '' }])
    }
    if (url.includes('/share/tok/comments')) return respond(200, [])
    return respond(404, {})
  }))
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.stubGlobal('matchMedia', (query: string) => ({
    get matches() { return !!mediaState[query] },
    media: query,
    onchange: null,
    addEventListener: (_: string, fn: (e: { matches: boolean }) => void) => listeners.add(fn),
    removeEventListener: (_: string, fn: (e: { matches: boolean }) => void) => listeners.delete(fn),
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  }))
  Element.prototype.scrollIntoView = vi.fn()
  // A portrait phone at 393px: no query matches.
  mediaState[LANDSCAPE] = false
  window.innerWidth = 393
})

afterEach(() => {
  vi.unstubAllGlobals()
  listeners.clear()
  window.innerWidth = originalWidth
  mediaState[LANDSCAPE] = false
})

async function openCommentsOnPhone() {
  render(
    <ShareReviewScreen
      token="tok" assetId="a1" assetName="Clip.mp4"
      permission="comment" allowDownload={false} showVersions={false}
    />,
  )
  await waitFor(() => expect(document.querySelector('video')).not.toBeNull(), { timeout: 3000 })
  fireEvent.click(screen.getByRole('button', { name: 'Open comments' }))
  expect(screen.getByTestId('mobile-comment-sheet')).toHaveAttribute('data-state', 'half')
  // The composer loads after the screen does.
  await waitFor(() => expect(screen.getByPlaceholderText('Leave your comment...')).toBeInTheDocument())
}

describe('the share review screen with the comment textarea focused on a phone (#591)', () => {
  it('keeps the sheet and the focused textarea when the keyboard reads as a landscape flip', async () => {
    await openCommentsOnPhone()
    const textarea = screen.getByPlaceholderText('Leave your comment...')
    act(() => textarea.focus())

    viewport(393, true)

    expect(textarea.isConnected).toBe(true)
    expect(document.activeElement).toBe(textarea)
    expect(screen.getByTestId('mobile-comment-sheet')).toHaveAttribute('data-state', 'half')
  })

  it('switches to the side column on a real rotation made while the textarea is focused', async () => {
    await openCommentsOnPhone()
    act(() => screen.getByPlaceholderText('Leave your comment...').focus())

    viewport(852, true)

    expect(screen.queryByTestId('mobile-comment-sheet')).toBeNull()
  })
})
