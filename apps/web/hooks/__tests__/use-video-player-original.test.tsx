import { act, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useReviewStore } from '@/stores/review-store'
import {
  ORIGINAL_QUALITY,
  type OriginalSource,
} from '@/lib/original-playback'
import { useVideoPlayer, type UseVideoPlayerReturn } from '../use-video-player'

const probe = vi.hoisted(() => ({
  playable: true,
  definite: true,
  calls: [] as string[],
  signals: [] as AbortSignal[],
}))

vi.mock('@/lib/original-playback', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/original-playback')>()
  return {
    ...actual,
    probeOriginalPlayable: vi.fn(async (url: string, options?: { signal?: AbortSignal }) => {
      probe.calls.push(url)
      if (options?.signal) probe.signals.push(options.signal)
      return { playable: probe.playable, definite: probe.definite }
    }),
  }
})

const hls = vi.hoisted(() => {
  const instances: Array<{
    bandwidthEstimate: number
    currentLevel: number
    emit: (event: string, data: unknown) => void
  }> = []
  const Events = {
    MANIFEST_PARSED: 'manifestParsed',
    ERROR: 'error',
    LEVEL_SWITCHED: 'levelSwitched',
    FRAG_BUFFERED: 'fragBuffered',
  }

  class FakeHls {
    static Events = Events
    static isSupported = () => true
    bandwidthEstimate = 0
    currentLevel = -1
    private handlers = new Map<string, (event: string, data: unknown) => void>()

    constructor() {
      instances.push(this as never)
    }
    on(event: string, cb: (event: string, data: unknown) => void) { this.handlers.set(event, cb) }
    emit(event: string, data: unknown) { this.handlers.get(event)?.(event, data) }
    loadSource() {}
    attachMedia() {}
    destroy() {}
    startLoad() {}
  }

  return { Events, FakeHls, instances }
})

vi.mock('hls.js', () => ({ default: hls.FakeHls, Events: hls.Events }))

const SRC = 'http://example.test/video.m3u8'
const ORIGINAL: OriginalSource = {
  url: 'https://s3.example/original.mp4?sig=x',
  content_type: 'video/mp4',
  size_bytes: 500_000_000,
  duration_seconds: 80,
  bitrate_bps: 50_000_000,
  timeline_offset_seconds: 0,
  audio_codec: 'aac',
}

function renderPlayer(
  original: OriginalSource | null = ORIGINAL,
  src = SRC,
) {
  let player!: UseVideoPlayerReturn
  let video!: HTMLVideoElement

  function Harness({ offered, stream }: { offered: OriginalSource | null; stream: string }) {
    player = useVideoPlayer(stream, { original: offered })
    return (
      <video
        ref={(el) => {
          player.videoRef.current = el
          if (el) video = el
        }}
      />
    )
  }

  const view = render(<Harness offered={original} stream={src} />)
  return {
    get player() { return player },
    get video() { return video },
    get hls() { return hls.instances[hls.instances.length - 1] },
    rerender(offered: OriginalSource | null, stream = src) {
      view.rerender(<Harness offered={offered} stream={stream} />)
    },
  }
}

function play(video: HTMLVideoElement) {
  act(() => { video.dispatchEvent(new Event('play')) })
}

function measure(instance: { bandwidthEstimate: number; emit: (e: string, d: unknown) => void }, bps: number) {
  instance.bandwidthEstimate = bps
  act(() => {
    instance.emit(hls.Events.FRAG_BUFFERED, {
      frag: { type: 'main', sn: 3, stats: { aborted: false } },
    })
  })
}

async function settle() {
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })
}

async function askForOriginal(player: UseVideoPlayerReturn) {
  act(() => player.requestOriginalProbe())
  await settle()
}

function setDuration(video: HTMLVideoElement, seconds: number) {
  Object.defineProperty(video, 'duration', { value: seconds, configurable: true })
}

beforeEach(() => {
  hls.instances.length = 0
  probe.playable = true
  probe.definite = true
  probe.calls.length = 0
  probe.signals.length = 0
  window.localStorage.clear()
  useReviewStore.getState().reset()
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.useRealTimers()
  delete (navigator as Navigator & { connection?: unknown }).connection
})

describe('direct playback of the original', () => {
  it('does not ask the browser until Auto can act or the menu opens', async () => {
    const rendered = renderPlayer()
    await settle()

    expect(probe.calls).toEqual([])
    expect(rendered.player.originalState).toBe('idle')

    act(() => rendered.player.requestOriginalProbe())
    await settle()

    expect(probe.calls).toEqual([ORIGINAL.url])
    expect(rendered.player.originalState).toBe('playable')
  })

  it('stays on the ladder until the link has been measured to carry the file', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    play(rendered.video)
    measure(rendered.hls, 20_000_000) // well under 50 Mbps × 1.5

    expect(rendered.player.activeSource).toBe('hls')
    expect(rendered.player.bandwidthEstimate).toBe(20_000_000)
  })

  it('moves to the original once the measured link has the headroom', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    play(rendered.video)
    measure(rendered.hls, 100_000_000)
    await settle()

    expect(rendered.player.activeSource).toBe('original')
    expect(rendered.video.getAttribute('src')).toBe(ORIGINAL.url)
  })

  it('asks the browser itself the first time Auto has a link that could carry it', async () => {
    const rendered = renderPlayer()
    play(rendered.video)
    measure(rendered.hls, 100_000_000)
    await settle()

    expect(probe.calls).toEqual([ORIGINAL.url])
    expect(rendered.player.activeSource).toBe('original')
  })

  it('lets the viewer force it even before a measurement', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)

    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))

    expect(rendered.player.activeSource).toBe('original')
    expect(rendered.player.selectedQuality).toBe(ORIGINAL_QUALITY)
  })

  it('does not offer a file the browser cannot decode', async () => {
    probe.playable = false
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)

    expect(rendered.player.originalState).toBe('unplayable')

    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    expect(rendered.player.activeSource).toBe('hls')
  })

  it('does not offer a file whose audio the browser cannot decode', async () => {
    const rendered = renderPlayer({ ...ORIGINAL, audio_codec: 'ac3' })

    act(() => rendered.player.requestOriginalProbe())
    await settle()

    expect(probe.calls).toEqual([])
    expect(rendered.player.originalState).toBe('unplayable')
  })

  it('does not offer a file without a measured timeline', async () => {
    const rendered = renderPlayer({ ...ORIGINAL, timeline_offset_seconds: null })

    act(() => rendered.player.requestOriginalProbe())
    await settle()

    expect(probe.calls).toEqual([])
    expect(rendered.player.originalState).toBe('unplayable')
  })

  it('does not loop on a probe that timed out, but the menu can retry', async () => {
    probe.definite = false
    const rendered = renderPlayer()
    play(rendered.video)
    measure(rendered.hls, 100_000_000)
    await settle()

    expect(rendered.player.originalState).toBe('idle')
    expect(probe.calls).toHaveLength(1)

    measure(rendered.hls, 100_000_000)
    await settle()
    expect(probe.calls).toHaveLength(1)

    await askForOriginal(rendered.player)
    expect(probe.calls).toHaveLength(2)
  })

  it('does not auto-upgrade while paused', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    measure(rendered.hls, 100_000_000)
    await settle()

    expect(rendered.player.activeSource).toBe('hls')
  })

  it('does not auto-upgrade after the viewer picked a rung', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    play(rendered.video)
    act(() => rendered.player.setQuality(1))
    measure(rendered.hls, 100_000_000)
    await settle()

    expect(rendered.player.activeSource).toBe('hls')
    expect(rendered.player.selectedQuality).toBe(1)
  })

  it('falls back to the ladder if the original errors, without reporting an error', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    play(rendered.video)
    measure(rendered.hls, 100_000_000)
    await settle()
    expect(rendered.player.activeSource).toBe('original')

    act(() => { rendered.video.dispatchEvent(new Event('error')) })

    expect(rendered.player.activeSource).toBe('hls')
    expect(rendered.player.selectedQuality).toBe(-1)
    expect(rendered.player.error).toBeNull()
  })

  it('falls back when the original only trickles, even if bytes keep arriving', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    expect(rendered.player.activeSource).toBe('original')

    vi.useFakeTimers()
    try {
      act(() => {
        rendered.video.currentTime = 10
        rendered.video.dispatchEvent(new Event('waiting'))
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(6000) })
      expect(rendered.player.activeSource).toBe('hls')
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps the original when a buffer refill actually resumes playback', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    expect(rendered.player.activeSource).toBe('original')

    vi.useFakeTimers()
    try {
      act(() => {
        rendered.video.currentTime = 10
        rendered.video.dispatchEvent(new Event('waiting'))
      })
      act(() => { rendered.video.currentTime = 12 })
      await act(async () => { await vi.advanceTimersByTimeAsync(6000) })
      expect(rendered.player.activeSource).toBe('original')
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not auto-upgrade again after a fallback, but still allows a manual retry', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    play(rendered.video)
    measure(rendered.hls, 100_000_000)
    await settle()
    act(() => { rendered.video.dispatchEvent(new Event('error')) })
    expect(rendered.player.activeSource).toBe('hls')

    measure(rendered.hls, 100_000_000)
    await settle()
    expect(rendered.player.activeSource).toBe('hls')

    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    expect(rendered.player.activeSource).toBe('original')
  })

  it('starts the slow-first-byte clock when the original is attached', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    Object.defineProperty(rendered.video, 'paused', { value: false, configurable: true })
    vi.useFakeTimers()
    try {
      act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
      expect(rendered.player.activeSource).toBe('original')
      await act(async () => { await vi.advanceTimersByTimeAsync(6000) })
      expect(rendered.player.activeSource).toBe('hls')
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps the original when picked from the menu while paused', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    vi.useFakeTimers()
    try {
      act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
      expect(rendered.player.activeSource).toBe('original')
      await act(async () => { await vi.advanceTimersByTimeAsync(7000) })
      expect(rendered.player.activeSource).toBe('original')
      expect(rendered.player.selectedQuality).toBe(ORIGINAL_QUALITY)
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps the pending position when the original fails before metadata', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    setDuration(rendered.video, 100)
    act(() => { rendered.video.currentTime = 10 })
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    expect(rendered.player.activeSource).toBe('original')

    // The browser resets the element when `src` changes; the fallback must
    // resume from the position the viewer left, not from this zero.
    act(() => {
      rendered.video.currentTime = 0
      rendered.video.dispatchEvent(new Event('error'))
    })
    expect(rendered.player.activeSource).toBe('hls')

    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })
    expect(rendered.video.currentTime).toBe(10)
  })

  it('does not let a back-seek trip a false fallback', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    expect(rendered.player.activeSource).toBe('original')

    vi.useFakeTimers()
    try {
      act(() => {
        rendered.video.currentTime = 60
        rendered.video.dispatchEvent(new Event('waiting'))
      })
      // The viewer scrubs back into a buffered range; the timer restarts at
      // the new position rather than comparing against 60.
      act(() => {
        rendered.video.currentTime = 10
        rendered.video.dispatchEvent(new Event('seeked'))
      })
      act(() => { rendered.video.currentTime = 12 })
      await act(async () => { await vi.advanceTimersByTimeAsync(6000) })
      expect(rendered.player.activeSource).toBe('original')
    } finally {
      vi.useRealTimers()
    }
  })

  it('maps a switch between the two clocks', async () => {
    const offset = 2.9768
    const rendered = renderPlayer({ ...ORIGINAL, timeline_offset_seconds: offset })
    await askForOriginal(rendered.player)
    setDuration(rendered.video, 100)
    act(() => { rendered.video.currentTime = 10 })
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))

    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })
    // Ladder time 10 is original time 10 - 2.9768.
    expect(rendered.video.currentTime).toBeCloseTo(10 - offset, 3)
    expect(rendered.player.toLadderTime(rendered.video.currentTime)).toBeCloseTo(10, 3)

    // And back again, at the ladder's canonical position.
    act(() => { rendered.video.currentTime = 15 })
    expect(rendered.player.toLadderTime(15)).toBeCloseTo(15 + offset, 3)
    act(() => rendered.player.setQuality(1))
    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })
    expect(rendered.video.currentTime).toBeCloseTo(15 + offset, 3)
  })

  it('keeps the ladder duration when the original reports a different one', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    setDuration(rendered.video, 100)
    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })
    expect(rendered.player.duration).toBe(100)

    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    setDuration(rendered.video, 120)
    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })

    expect(rendered.player.duration).toBe(100)
  })

  it('resumes playing after the switch when it was playing before', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    Object.defineProperty(rendered.video, 'paused', { value: false, configurable: true })
    const playSpy = vi.spyOn(rendered.video, 'play').mockResolvedValue(undefined)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))

    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })
    expect(playSpy).toHaveBeenCalled()
  })

  it('turns automatic upgrading off under saveData but keeps the menu choice', async () => {
    Object.defineProperty(navigator, 'connection', {
      value: { saveData: true },
      configurable: true,
    })
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    play(rendered.video)
    measure(rendered.hls, 100_000_000)
    await settle()

    expect(rendered.player.activeSource).toBe('hls')

    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    expect(rendered.player.activeSource).toBe('original')
  })

  it('applies a picked rung when the ladder comes back', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    act(() => rendered.player.setQuality(1))

    expect(rendered.player.activeSource).toBe('hls')
    expect(rendered.player.selectedQuality).toBe(1)

    act(() => {
      rendered.hls.emit(hls.Events.MANIFEST_PARSED, {
        levels: [
          { height: 1080, width: 1920, bitrate: 5_000_000 },
          { height: 720, width: 1280, bitrate: 2_500_000 },
        ],
      })
    })
    expect(rendered.hls.currentLevel).toBe(1)
    expect(rendered.player.selectedQuality).toBe(1)
  })

  it('ignores a fatal HLS error while the original is playing', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    act(() => { rendered.hls.emit(hls.Events.ERROR, { fatal: true, type: 'networkError' }) })

    expect(rendered.player.activeSource).toBe('original')
    expect(rendered.player.error).toBeNull()
  })

  it('resets to the ladder when the offered file changes', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    expect(rendered.player.activeSource).toBe('original')

    const next = { ...ORIGINAL, url: 'https://s3.example/next.mp4?sig=y' }
    rendered.rerender(next)
    act(() => {})

    expect(rendered.player.activeSource).toBe('hls')
    expect(rendered.player.selectedQuality).toBe(-1)
    expect(rendered.player.originalState).toBe('idle')
    expect(probe.calls).toEqual([ORIGINAL.url])
  })

  it('does not carry a pending resume into the next version', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    setDuration(rendered.video, 100)
    act(() => { rendered.video.currentTime = 10 })
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))

    // The version changes before the original's metadata arrives; the new
    // version must start at its own beginning, not the old position.
    rendered.rerender({ ...ORIGINAL, url: 'https://s3.example/next.mp4?sig=y' })
    act(() => {})
    // A real browser resets the element when the source changes.
    act(() => { rendered.video.currentTime = 0 })
    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })

    expect(rendered.video.currentTime).toBe(0)
  })

  it('clamps a switch in ladder time, not against the original duration', async () => {
    const offset = -2.92
    const rendered = renderPlayer({ ...ORIGINAL, timeline_offset_seconds: offset })
    await askForOriginal(rendered.player)
    setDuration(rendered.video, 20)
    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })
    act(() => { rendered.video.currentTime = 19 })
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))

    // The original reports its own (shorter) duration, as Chrome does for a
    // nonzero-start master; the target is ladder 19 converted, not clipped.
    setDuration(rendered.video, 20.02)
    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })

    expect(rendered.video.currentTime).toBeCloseTo(19 - offset, 3)
  })

  it('does not clamp a comment seek against the original duration', async () => {
    const offset = -2.92
    const rendered = renderPlayer({ ...ORIGINAL, timeline_offset_seconds: offset })
    await askForOriginal(rendered.player)
    setDuration(rendered.video, 20)
    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    setDuration(rendered.video, 20.02)

    act(() => { useReviewStore.getState().seekTo(19) })

    expect(rendered.video.currentTime).toBeCloseTo(19 - offset, 3)
    expect(rendered.player.currentTime).toBeCloseTo(19, 3)
  })

  it('clamps sourceTime to the ladder range', async () => {
    const rendered = renderPlayer({ ...ORIGINAL, timeline_offset_seconds: -2.92 })
    await askForOriginal(rendered.player)
    setDuration(rendered.video, 20)
    act(() => { rendered.video.dispatchEvent(new Event('loadedmetadata')) })
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))

    expect(rendered.player.toLadderTime(0)).toBe(0)
    expect(rendered.player.toLadderTime(30)).toBe(20)
  })

  it('keeps the store playhead non-negative when seeking before metadata', async () => {
    const rendered = renderPlayer({ ...ORIGINAL, timeline_offset_seconds: -2.92 })
    await askForOriginal(rendered.player)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    setDuration(rendered.video, 0)

    act(() => rendered.player.seek(0))

    expect(rendered.player.toLadderTime(rendered.video.currentTime)).toBeGreaterThanOrEqual(0)
    expect(useReviewStore.getState().playheadTime).toBeGreaterThanOrEqual(0)
  })

  it('writes the ladder playhead on the 250 ms store sync', async () => {
    vi.useFakeTimers()
    try {
      const rendered = renderPlayer({ ...ORIGINAL, timeline_offset_seconds: 2.5 })
      await askForOriginal(rendered.player)
      act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
      Object.defineProperty(rendered.video, 'paused', { value: false, configurable: true })
      act(() => { rendered.video.currentTime = 10 })
      await act(async () => { await vi.advanceTimersByTimeAsync(250) })
      expect(useReviewStore.getState().playheadTime).toBeCloseTo(12.5, 3)
    } finally {
      vi.useRealTimers()
    }
  })

  it('writes the ladder playhead when paused', async () => {
    const rendered = renderPlayer({ ...ORIGINAL, timeline_offset_seconds: 2.5 })
    await askForOriginal(rendered.player)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    act(() => {
      rendered.video.currentTime = 10
      rendered.video.dispatchEvent(new Event('pause'))
    })
    expect(useReviewStore.getState().playheadTime).toBeCloseTo(12.5, 3)
  })

  it('seeks the element from a comment timecode on the ladder clock', async () => {
    const rendered = renderPlayer({ ...ORIGINAL, timeline_offset_seconds: 2.5 })
    await askForOriginal(rendered.player)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    setDuration(rendered.video, 100)

    act(() => { useReviewStore.getState().seekTo(30) })

    expect(rendered.video.currentTime).toBeCloseTo(27.5, 3)
    expect(rendered.player.currentTime).toBeCloseTo(30, 3)
  })

  it('seek() converts a ladder time to the active source clock', async () => {
    const rendered = renderPlayer({ ...ORIGINAL, timeline_offset_seconds: 2.5 })
    await askForOriginal(rendered.player)
    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    setDuration(rendered.video, 100)

    act(() => rendered.player.seek(30))

    expect(rendered.video.currentTime).toBeCloseTo(27.5, 3)
    expect(rendered.player.currentTime).toBeCloseTo(30, 3)
    expect(useReviewStore.getState().playheadTime).toBeCloseTo(30, 3)
  })

  it('aborts a probe when the offered file changes', async () => {
    const rendered = renderPlayer()
    await askForOriginal(rendered.player)
    expect(probe.signals).toHaveLength(1)
    expect(probe.signals[0].aborted).toBe(false)

    rendered.rerender({ ...ORIGINAL, url: 'https://s3.example/next.mp4?sig=y' })
    act(() => {})

    expect(probe.signals[0].aborted).toBe(true)
  })
})
