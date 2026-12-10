import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import * as React from 'react'
import { render, screen, fireEvent } from '@testing-library/react'

vi.mock('@/lib/api', () => ({ api: { get: vi.fn(async () => ({ data: {} })) } }))
vi.mock('../review-provider', () => ({
  useReview: () => ({ registerPauseHandler: () => {}, registerTogglePlayHandler: () => () => {} }),
}))
const quality = vi.hoisted(() => ({
  levels: [] as { index: number; label: string; height: number; bitrate: number }[],
  current: -1,
  selected: -1,
  set: vi.fn(),
}))
const player = vi.hoisted(() => ({ togglePlay: vi.fn(), fullscreen: false }))

vi.mock('@/hooks/use-video-player', () => ({
  useVideoPlayer: () => ({
    videoRef: { current: null }, hlsRef: { current: null },
    isPlaying: false, currentTime: 0, duration: 100, buffered: 0,
    volume: 1, isMuted: false, playbackRate: 1,
    qualityLevels: quality.levels, currentQuality: quality.current, selectedQuality: quality.selected, isLoading: false, isFullscreen: player.fullscreen, error: null,
    pause: () => {}, togglePlay: player.togglePlay, seek: () => {}, setPlaybackRate: () => {},
    setQuality: quality.set, setVolume: () => {}, toggleMute: () => {}, toggleFullscreen: () => {},
  }),
}))

import { VideoPlayer } from '../video-player'

/**
 * `use-media-query` caches each MediaQueryList at module scope, which is right
 * in a browser because a real list is live, but means a stub returning a frozen
 * `matches` would be read once and reused for the rest of the file. So this
 * returns a list whose `matches` is a getter over a mutable width.
 */
let width = 1024
function stubWidth(px: number) { width = px }

vi.stubGlobal('matchMedia', (query: string) => {
  const m = query.match(/min-width:\s*(\d+)px/)
  return {
    get matches() { return m ? width >= Number(m[1]) : false },
    media: query, onchange: null,
    addEventListener() {}, removeEventListener() {},
    addListener() {}, removeListener() {}, dispatchEvent: () => false,
  }
})

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  Element.prototype.scrollIntoView = vi.fn()
})
afterEach(() => {
  vi.clearAllMocks()
  quality.levels = []
  quality.current = -1
  quality.selected = -1
  player.fullscreen = false
})

const props = { assetId: 'a1', versionId: 'v1', comments: [], initialStreamUrl: 'x.m3u8' } as unknown as React.ComponentProps<typeof VideoPlayer>

// The review page puts the Thumbnail menu in the transport bar (#703), beside
// the playhead its "Use current frame" reads.
describe('extra transport controls', () => {
  const extra = ({ compact }: { compact: boolean }) => <button aria-label={`extra ${compact}`} />

  it('renders them in the transport bar above sm', () => {
    stubWidth(1024)
    render(<VideoPlayer {...props} transportExtra={extra} />)
    expect(screen.getByLabelText('extra false')).toBeTruthy()
  })

  it('tells them when the row is compact, on a phone', () => {
    stubWidth(390)
    render(<VideoPlayer {...props} transportExtra={extra} />)
    expect(screen.getByLabelText('extra true')).toBeTruthy()
  })

  it('hides them in fullscreen, where a portalled menu would open behind it', () => {
    stubWidth(1024)
    player.fullscreen = true
    render(<VideoPlayer {...props} transportExtra={() => <button aria-label="extra" />} />)
    expect(screen.queryByLabelText('extra')).toBeNull()
  })

  it('renders nothing extra without them', () => {
    stubWidth(1024)
    render(<VideoPlayer {...props} />)
    expect(screen.queryByLabelText(/^extra/)).toBeNull()
  })
})

// Before playback the player shows the version's thumbnail rather than the
// first frame, which is often black or a slate (#703).
describe('poster', () => {
  it('shows the thumbnail before playback', () => {
    stubWidth(1024)
    const { container } = render(<VideoPlayer {...props} poster="https://s3/thumb.jpg" />)
    expect(container.querySelector('video')!.getAttribute('poster')).toBe('https://s3/thumb.jpg')
  })

  it('leaves the browser default without one', () => {
    stubWidth(1024)
    const { container } = render(<VideoPlayer {...props} poster={null} />)
    expect(container.querySelector('video')!.hasAttribute('poster')).toBe(false)
  })
})
