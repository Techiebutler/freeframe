import { act, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useReviewStore } from '@/stores/review-store'
import {
  ORIGINAL_QUALITY,
  type OriginalSource,
} from '@/lib/original-playback'
import { useVideoPlayer, type UseVideoPlayerReturn } from '../use-video-player'

const probe = vi.hoisted(() => ({ playable: true, calls: [] as string[] }))

vi.mock('@/lib/original-playback', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/original-playback')>()
  return {
    ...actual,
    probeOriginalPlayable: vi.fn(async (url: string) => {
      probe.calls.push(url)
      return probe.playable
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
}

function renderPlayer(original: OriginalSource | null = ORIGINAL) {
  let player!: UseVideoPlayerReturn
  let video!: HTMLVideoElement

  function Harness() {
    player = useVideoPlayer(SRC, { original })
    return (
      <video
        ref={(el) => {
          player.videoRef.current = el
          if (el) video = el
        }}
      />
    )
  }

  render(<Harness />)
  return {
    get player() { return player },
    get video() { return video },
    get hls() { return hls.instances[hls.instances.length - 1] },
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

async function probeAnswered() {
  await act(async () => { await Promise.resolve() })
}

beforeEach(() => {
  hls.instances.length = 0
  probe.playable = true
  probe.calls.length = 0
  window.localStorage.clear()
  useReviewStore.getState().reset()
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('direct playback of the original', () => {
  it('asks the browser whether it can play the offered file', async () => {
    const rendered = renderPlayer()
    await probeAnswered()

    expect(probe.calls).toEqual([ORIGINAL.url])
    expect(rendered.player.originalState).toBe('playable')
  })

  it('stays on the ladder until the link has been measured to carry the file', async () => {
    const rendered = renderPlayer()
    await probeAnswered()
    play(rendered.video)
    measure(rendered.hls, 20_000_000) // well under 50 Mbps × 1.5

    expect(rendered.player.activeSource).toBe('hls')
    expect(rendered.player.bandwidthEstimate).toBe(20_000_000)
  })

  it('moves to the original once the measured link has the headroom', async () => {
    const rendered = renderPlayer()
    await probeAnswered()
    play(rendered.video)
    measure(rendered.hls, 100_000_000)

    expect(rendered.player.activeSource).toBe('original')
    expect(rendered.video.getAttribute('src')).toBe(ORIGINAL.url)
  })

  it('lets the viewer force it even before a measurement', async () => {
    const rendered = renderPlayer()
    await probeAnswered()

    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))

    expect(rendered.player.activeSource).toBe('original')
    expect(rendered.player.selectedQuality).toBe(ORIGINAL_QUALITY)
  })

  it('does not offer a file the browser cannot decode', async () => {
    probe.playable = false
    const rendered = renderPlayer()
    await probeAnswered()

    expect(rendered.player.originalState).toBe('unplayable')

    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    expect(rendered.player.activeSource).toBe('hls')
  })

  it('falls back to the ladder if the original errors, without reporting an error', async () => {
    const rendered = renderPlayer()
    await probeAnswered()
    play(rendered.video)
    measure(rendered.hls, 100_000_000)
    expect(rendered.player.activeSource).toBe('original')

    act(() => { rendered.video.dispatchEvent(new Event('error')) })

    expect(rendered.player.activeSource).toBe('hls')
    expect(rendered.player.selectedQuality).toBe(-1)
    expect(rendered.player.error).toBeNull()
  })

  it('falls back when the original only trickles, even if bytes keep arriving', async () => {
    const rendered = renderPlayer()
    await probeAnswered()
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
    await probeAnswered()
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
    await probeAnswered()
    play(rendered.video)
    measure(rendered.hls, 100_000_000)
    act(() => { rendered.video.dispatchEvent(new Event('error')) })
    expect(rendered.player.activeSource).toBe('hls')

    measure(rendered.hls, 100_000_000)
    expect(rendered.player.activeSource).toBe('hls')

    act(() => rendered.player.setQuality(ORIGINAL_QUALITY))
    expect(rendered.player.activeSource).toBe('original')
  })
})
