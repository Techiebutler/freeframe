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
const player = vi.hoisted(() => ({ togglePlay: vi.fn() }))
const originalPlayback = vi.hoisted(() => ({
  state: 'idle' as 'idle' | 'probing' | 'playable' | 'unplayable',
  source: 'hls' as 'hls' | 'original',
}))

vi.mock('@/hooks/use-video-player', () => ({
  useVideoPlayer: () => ({
    videoRef: { current: null }, hlsRef: { current: null },
    isPlaying: false, currentTime: 0, duration: 100, buffered: 0,
    volume: 1, isMuted: false, playbackRate: 1,
    qualityLevels: quality.levels, currentQuality: quality.current, selectedQuality: quality.selected, isLoading: false, isFullscreen: false, error: null,
    activeSource: originalPlayback.source, originalState: originalPlayback.state, bandwidthEstimate: null,
    pause: () => {}, togglePlay: player.togglePlay, seek: () => {}, setPlaybackRate: () => {},
    setQuality: quality.set, requestOriginalProbe: vi.fn(), setVolume: () => {}, toggleMute: () => {}, toggleFullscreen: () => {},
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
  originalPlayback.state = 'idle'
  originalPlayback.source = 'hls'
})

const props = { assetId: 'a1', versionId: 'v1', comments: [], initialStreamUrl: 'x.m3u8' } as unknown as React.ComponentProps<typeof VideoPlayer>

describe('the transport row below sm', () => {
  it('moves loop, speed and mute behind an overflow menu on a phone', () => {
    stubWidth(390)
    render(<VideoPlayer {...props} />)

    expect(screen.getByLabelText('More controls')).toBeTruthy()
    // The three that moved. Their inline buttons must be gone, not merely
    // hidden, or a screen reader still reaches two of each.
    expect(screen.queryByLabelText('Loop')).toBeNull()
    expect(screen.queryByLabelText('Playback speed')).toBeNull()
    expect(screen.queryByLabelText('Mute')).toBeNull()
  })

  it('keeps every control inline above sm, with no overflow menu', () => {
    stubWidth(1024)
    render(<VideoPlayer {...props} />)

    expect(screen.queryByLabelText('More controls')).toBeNull()
    expect(screen.getByLabelText('Loop')).toBeTruthy()
    expect(screen.getByLabelText('Playback speed')).toBeTruthy()
  })

  it('gives the play button a 44px target when compact and 28px when not', () => {
    stubWidth(390)
    const { unmount } = render(<VideoPlayer {...props} />)
    expect(screen.getByLabelText('Play').className).toContain('h-11')
    unmount()

    stubWidth(1024)
    render(<VideoPlayer {...props} />)
    expect(screen.getByLabelText('Play').className).toContain('h-7')
  })

  it('gives the fullscreen button the same 44px target when compact, and 28px when not', () => {
    stubWidth(390)
    const { unmount } = render(<VideoPlayer {...props} />)
    const compactClasses = screen.getByLabelText('Enter fullscreen').className.split(/\s+/)
    expect(compactClasses).toContain('h-11')
    expect(compactClasses).toContain('w-11')
    unmount()

    stubWidth(1024)
    render(<VideoPlayer {...props} />)
    const wideClasses = screen.getByLabelText('Enter fullscreen').className.split(/\s+/)
    expect(wideClasses).toContain('h-7')
    expect(wideClasses).toContain('w-7')
  })
})

describe('the quality selector', () => {
  const ladder = [
    { index: 0, label: '1080p', height: 1080, bitrate: 5_000_000 },
    { index: 1, label: '720p', height: 720, bitrate: 2_500_000 },
  ]

  it('is not inline in the compact row, which has no room for it at 360px', () => {
    quality.levels = ladder
    stubWidth(360)
    render(<VideoPlayer {...props} />)

    expect(screen.queryByRole('combobox', { name: 'Quality' })).toBeNull()
  })

  it('lists every rung, plus Auto, as 44px rows in the overflow menu', () => {
    quality.levels = ladder
    stubWidth(360)
    render(<VideoPlayer {...props} />)

    fireEvent.click(screen.getByLabelText('More controls'))
    const row = screen.getByRole('button', { name: /^Quality/ })
    // Closed until asked for, so the menu stays short.
    expect(screen.queryByLabelText('Quality 720p')).toBeNull()

    fireEvent.click(row)
    for (const label of ['Auto', '1080p', '720p']) {
      expect(screen.getByLabelText(`Quality ${label}`).className.split(/\s+/)).toContain('h-11')
    }

    fireEvent.click(screen.getByLabelText('Quality 720p'))
    expect(quality.set).toHaveBeenCalledWith(1)
    // Picking a rung closes the menu, like the other overflow rows.
    expect(screen.queryByLabelText('Quality 1080p')).toBeNull()
  })

  it('swaps the menu rows for the rung list instead of appending to it', () => {
    // The menu opens upward from a transport row that sits only ~190-245px
    // below the top of the player on a portrait phone. Four 44px rows fit
    // there; appending the list to Loop, Speed, Mute and Quality made eight and
    // ran the top of the menu under the page header, out of reach.
    quality.levels = ladder
    stubWidth(360)
    render(<VideoPlayer {...props} />)

    fireEvent.click(screen.getByLabelText('More controls'))
    for (const name of [/^Loop/, /^Speed/, /^Mute/, /^Quality/]) {
      expect(screen.queryByRole('button', { name })).not.toBeNull()
    }

    fireEvent.click(screen.getByRole('button', { name: /^Quality/ }))
    for (const name of [/^Loop/, /^Speed/, /^Mute/]) {
      expect(screen.queryByRole('button', { name })).toBeNull()
    }
    // Auto plus each rung, and nothing else in the menu: this is also what
    // shows the Quality row itself has gone, since its name and the Auto
    // row's are both "Quality Auto".
    const menu = screen.getByLabelText('Quality Auto').parentElement as HTMLElement
    expect(Array.from(menu.querySelectorAll('button')).map((b) => b.getAttribute('aria-label')))
      .toEqual(['Quality Auto', 'Quality 1080p', 'Quality 720p'])
  })

  it('keeps Auto selected while adaptive playback uses a rung in the compact picker', () => {
    quality.levels = ladder
    quality.current = 0
    quality.selected = -1
    stubWidth(360)
    render(<VideoPlayer {...props} />)

    fireEvent.click(screen.getByLabelText('More controls'))
    const qualitySummary = screen.getAllByRole('button').find(
      (button) => button.textContent?.includes('Auto (1080p)'),
    )
    expect(qualitySummary).toBeTruthy()
    fireEvent.click(qualitySummary!)

    const auto = screen.getByLabelText('Quality Auto (1080p)')
    const manual = screen.getByLabelText('Quality 1080p')
    expect(auto.querySelector('svg')).not.toBeNull()
    expect(manual.querySelector('svg')).toBeNull()
  })

  it('keeps Auto selected and shows the active rung in the desktop select', () => {
    quality.levels = ladder
    quality.current = 0
    quality.selected = -1
    stubWidth(1024)
    render(<VideoPlayer {...props} />)

    const select = screen.getByRole('combobox', { name: 'Quality' }) as HTMLSelectElement
    expect(select.value).toBe('-1')
    expect(select.selectedOptions[0].textContent).toBe('Auto (1080p)')
  })

  it('stays an inline select above sm, with no overflow menu', () => {
    quality.levels = ladder
    stubWidth(1024)
    render(<VideoPlayer {...props} />)

    expect(screen.getByRole('combobox', { name: 'Quality' })).toBeTruthy()
    expect(screen.queryByLabelText('More controls')).toBeNull()
  })

  it('has no Quality row in the overflow menu when there is no ladder', () => {
    stubWidth(360)
    render(<VideoPlayer {...props} />)

    fireEvent.click(screen.getByLabelText('More controls'))
    expect(screen.queryByRole('button', { name: /^Quality/ })).toBeNull()
  })

  it('offers Original above the rungs when the browser can play it', () => {
    quality.levels = ladder
    originalPlayback.state = 'playable'
    stubWidth(360)
    render(<VideoPlayer {...props} />)

    fireEvent.click(screen.getByLabelText('More controls'))
    fireEvent.click(screen.getByRole('button', { name: /^Quality/ }))

    expect(
      screen.getByLabelText('Quality Original').className.split(/\s+/),
    ).toContain('h-11')
    fireEvent.click(screen.getByLabelText('Quality Original'))
    expect(quality.set).toHaveBeenCalledWith(-2)
  })

  it('keeps Auto as the choice while Auto is playing the original', () => {
    quality.levels = ladder
    quality.selected = -1
    quality.current = 1
    originalPlayback.state = 'playable'
    originalPlayback.source = 'original'
    stubWidth(1024)
    render(<VideoPlayer {...props} />)

    const select = screen.getByRole('combobox', { name: 'Quality' }) as HTMLSelectElement
    expect(select.value).toBe('-1')
    expect(select.selectedOptions[0].textContent).toBe('Auto (Original)')
    expect(screen.getByRole('option', { name: 'Original' })).toBeTruthy()
  })
})

describe('the stage on a touch screen', () => {
  it('sets touch-action: manipulation, so a tap on the picture is a tap and not the start of a double-tap zoom', () => {
    const { container } = render(<VideoPlayer {...props} />)
    // The stage is the click target around the <video>: a tap on it toggles play.
    const stage = container.querySelector('video')?.parentElement
    expect(stage?.className.split(/\s+/)).toContain('touch-manipulation')
  })
})

describe('dismissing player menus on the stage', () => {
  it('does not toggle playback when a stage press closes the compact overflow menu', () => {
    stubWidth(390)
    const { container } = render(<VideoPlayer {...props} />)

    fireEvent.click(screen.getByLabelText('More controls'))
    expect(screen.getByRole('button', { name: 'Loop' })).toBeTruthy()

    const stage = container.querySelector('video')?.parentElement
    expect(stage).toBeTruthy()
    fireEvent.pointerDown(stage!)
    fireEvent.click(stage!)

    expect(screen.queryByRole('button', { name: 'Loop' })).toBeNull()
    expect(player.togglePlay).not.toHaveBeenCalled()

    fireEvent.click(stage!)
    expect(player.togglePlay).toHaveBeenCalledTimes(1)
  })

  it('does not toggle playback when a stage press closes the time-format dropdown', () => {
    stubWidth(1024)
    const { container } = render(<VideoPlayer {...props} />)

    const timeFormatTrigger = container.querySelector('.font-mono')?.closest('button')
    expect(timeFormatTrigger).toBeTruthy()
    fireEvent.click(timeFormatTrigger!)
    expect(screen.getByText('Time Format')).toBeTruthy()

    const stage = container.querySelector('video')?.parentElement
    expect(stage).toBeTruthy()
    fireEvent.mouseDown(stage!)
    fireEvent.click(stage!)

    expect(screen.queryByText('Time Format')).toBeNull()
    expect(player.togglePlay).not.toHaveBeenCalled()

    fireEvent.click(stage!)
    expect(player.togglePlay).toHaveBeenCalledTimes(1)
  })

  it('does not let a right-click without a click swallow the next stage click', () => {
    stubWidth(390)
    const { container } = render(<VideoPlayer {...props} />)

    fireEvent.click(screen.getByLabelText('More controls'))
    const stage = container.querySelector('video')?.parentElement
    expect(stage).toBeTruthy()

    // A right-button press can dismiss the menu without producing a stage click.
    fireEvent.pointerDown(stage!, { button: 2 })
    expect(screen.queryByRole('button', { name: 'Loop' })).toBeNull()

    fireEvent.pointerDown(stage!)
    fireEvent.click(stage!)
    expect(player.togglePlay).toHaveBeenCalledTimes(1)
  })

  it('does not swallow a stage click after a press outside the stage dismisses the menu', () => {
    stubWidth(390)
    const { container } = render(<VideoPlayer {...props} />)

    fireEvent.click(screen.getByLabelText('More controls'))
    const stage = container.querySelector('video')?.parentElement
    expect(stage).toBeTruthy()

    fireEvent.pointerDown(screen.getByLabelText('Play'))
    expect(screen.queryByRole('button', { name: 'Loop' })).toBeNull()

    // Isolate the stage guard: the outside press itself has no click event.
    fireEvent.click(stage!)
    expect(player.togglePlay).toHaveBeenCalledTimes(1)
  })


})
