import { act, createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useSyncedTransport, type MasterCandidate, type SlavableVideo } from '../use-synced-transport'

const players = vi.hoisted(() => ({
  a: { videoRef: { current: null as unknown } },
  b: { videoRef: { current: null as unknown } },
}))
vi.mock('@/hooks/use-video-player', () => ({
  useVideoPlayer: (url: string) => url === 'a' ? players.a : players.b,
}))

// Model a decoder landing on the preceding frame rather than the exact seek
// time. A repeated assignment is observable even if it lands on the same frame.
function fakeVideo(fps: number): SlavableVideo & MasterCandidate & { seeks: number[] } {
  let currentTime = 8
  const seeks: number[] = []
  return {
    get currentTime() { return currentTime },
    set currentTime(time) {
      seeks.push(time)
      currentTime = Math.floor(time * fps) / fps
    },
    paused: true,
    play() { this.paused = false; return Promise.resolve() },
    pause() { this.paused = true },
    ended: false,
    error: null,
    seeks,
  }
}

type Args = Parameters<typeof useSyncedTransport>[0]
let root: Root
let callbacks: Map<number, FrameRequestCallback>
let now: number

function mountTransport(fpsA: number | null, fpsB: number | null, overrides: Partial<Args> = {}) {
  let current: ReturnType<typeof useSyncedTransport>
  function Probe(props: Args) {
    current = useSyncedTransport(props)
    return null
  }
  const args = {
    urlA: 'a', urlB: 'b',
    timingA: { offset: 0, duration: 60 },
    timingB: { offset: 0, duration: 60 },
    fpsA, fpsB,
    ...overrides,
  }
  const render = (props: Args) => act(() => root.render(createElement(Probe, props)))
  render(args)
  return {
    get current() { return current! },
    rerender: (next: Partial<Args>) => render({ ...args, ...next }),
  }
}

function frame() {
  now += 16
  const pending = [...callbacks.values()]
  callbacks.clear()
  act(() => pending.forEach((callback) => callback(now)))
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  callbacks = new Map()
  now = 0
  let id = 0
  vi.spyOn(performance, 'now').mockImplementation(() => now)
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    callbacks.set(++id, callback)
    return id
  })
  vi.stubGlobal('cancelAnimationFrame', (key: number) => callbacks.delete(key))
  root = createRoot(document.createElement('div'))
})

afterEach(() => {
  act(() => root.unmount())
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('useSyncedTransport native frame tolerances', () => {
  it.each([[24, 60], [60, 24]])('settles paused %ifps / %ifps panes independently', (fpsA, fpsB) => {
    const a = fakeVideo(fpsA)
    const b = fakeVideo(fpsB)
    players.a.videoRef.current = a
    players.b.videoRef.current = b
    const transport = mountTransport(fpsA, fpsB)

    act(() => transport.current.seekTo(8.02))
    frame()
    frame()
    frame()

    // 20ms is within one 24fps frame, but outside one 60fps frame. The
    // high-fps side seeks once and settles; the low-fps side never re-seeks.
    expect(a.seeks).toHaveLength(fpsA === 60 ? 1 : 0)
    expect(b.seeks).toHaveLength(fpsB === 60 ? 1 : 0)
  })

  it('updates the native tolerance after switching a pane to another frame rate', () => {
    const a = fakeVideo(24)
    const b = fakeVideo(60)
    players.a.videoRef.current = a
    players.b.videoRef.current = b
    const transport = mountTransport(24, 60)
    act(() => transport.current.seekTo(8.02))
    expect(a.seeks).toHaveLength(0)

    const replacement = fakeVideo(60)
    players.a.videoRef.current = replacement
    transport.rerender({ fpsA: 60 })
    frame()
    frame()
    expect(replacement.seeks).toHaveLength(1)
    expect(b.seeks).toHaveLength(1)
  })

  it('uses the unknown-fps fallback only for the pane with missing metadata', () => {
    const a = fakeVideo(25)
    const b = fakeVideo(60)
    players.a.videoRef.current = a
    players.b.videoRef.current = b
    const transport = mountTransport(null, 60)
    act(() => transport.current.seekTo(8.03))
    frame()
    frame()
    expect(a.seeks).toHaveLength(0)
    expect(b.seeks).toHaveLength(1)
  })
})

describe('useSyncedTransport playback', () => {
  function mountPair(overrides: Partial<Args> = {}) {
    const a = fakeVideo(25)
    const b = fakeVideo(25)
    players.a.videoRef.current = a
    players.b.videoRef.current = b
    return { a, b, transport: mountTransport(25, 25, overrides) }
  }

  it('toggle plays both sides on the next frame and pauses them again', () => {
    const { a, b, transport } = mountPair()
    frame()
    expect(a.paused && b.paused).toBe(true)

    act(() => transport.current.toggle())
    expect(transport.current.isPlaying).toBe(true)
    frame()
    expect(a.paused).toBe(false)
    expect(b.paused).toBe(false)
    // No audible side: the clock advances by wall time.
    expect(transport.current.t).toBeCloseTo(0.016, 6)

    act(() => transport.current.toggle())
    expect(transport.current.isPlaying).toBe(false)
    frame()
    expect(a.paused).toBe(true)
    expect(b.paused).toBe(true)
  })

  it('provides a stable idempotent pause using the live state before React commits', () => {
    const { a, b, transport } = mountPair()
    const pause = transport.current.pause

    // A saved callback must see a play request in the same batch. A closure
    // over the previous render's isPlaying would miss it.
    act(() => {
      transport.current.toggle()
      pause()
      pause()
    })
    expect(transport.current.isPlaying).toBe(false)
    frame()
    expect(transport.current.t).toBe(0)
    expect(a.paused && b.paused).toBe(true)

    act(() => transport.current.toggle())
    frame()
    expect(a.paused || b.paused).toBe(false)
    const heldTime = transport.current.t
    act(() => { pause(); pause() })
    expect(transport.current.pause).toBe(pause)
    expect(transport.current.isPlaying).toBe(false)
    frame()
    frame()
    expect(transport.current.t).toBe(heldTime)
    expect(a.paused && b.paused).toBe(true)

    // The one-way pause does not prevent a later intentional play request.
    act(() => transport.current.toggle())
    frame()
    expect(transport.current.isPlaying).toBe(true)
    expect(transport.current.t).toBeGreaterThan(heldTime)
  })

  it('leaves an already paused transport at its end without restarting it', () => {
    const { transport } = mountPair()
    act(() => transport.current.pause())
    expect(transport.current.isPlaying).toBe(false)
    act(() => transport.current.seekTo(60))
    act(() => { transport.current.pause(); transport.current.pause() })
    frame()
    expect(transport.current.t).toBe(60)
    expect(transport.current.isPlaying).toBe(false)
  })

  it('follows the audible side clock and hands off when the audible side switches', () => {
    const { a, b, transport } = mountPair({
      audibleSide: 'b',
      timingB: { offset: 2, duration: 60 },
    })
    act(() => transport.current.toggle())
    // Before its offset the audible side does not own the clock.
    b.currentTime = 20
    frame()
    expect(transport.current.t).toBeCloseTo(0.016, 6)

    act(() => transport.current.seekTo(2))
    b.currentTime = 20
    frame()
    expect(transport.current.t).toBe(22)
    expect(a.currentTime).toBe(22)

    transport.rerender({ audibleSide: 'a' })
    a.currentTime = 10
    frame()
    expect(transport.current.t).toBe(10)
    expect(b.currentTime).toBe(8)

    // An ended audible side releases the clock to wall time.
    transport.rerender({ audibleSide: 'b' })
    b.currentTime = 30
    b.ended = true
    frame()
    expect(transport.current.t).toBeCloseTo(10.016, 6)
  })

  it('stops at the end of the timeline and holds there', () => {
    const { a, b, transport } = mountPair({
      timingA: { offset: 0, duration: 0.04 },
      timingB: { offset: 0, duration: 0.04 },
    })
    act(() => transport.current.toggle())
    frame()
    frame()
    expect(transport.current.isPlaying).toBe(true)
    frame()
    expect(transport.current.t).toBe(0.04)
    expect(transport.current.isPlaying).toBe(false)
    frame()
    expect(transport.current.t).toBe(0.04)
    // This checks the ended-side freeze (both panes are past their end and
    // park on the last frame), not the auto-stop itself, which is the
    // isPlaying assertion above.
    expect(a.paused && b.paused).toBe(true)
  })

  it('restarts from 0 when toggled at the end', () => {
    const { transport } = mountPair({
      timingA: { offset: 0, duration: 0.04 },
      timingB: { offset: 0, duration: 0.04 },
    })
    act(() => transport.current.seekTo(0.04))
    act(() => transport.current.toggle())
    expect(transport.current.t).toBe(0)
    expect(transport.current.isPlaying).toBe(true)
    frame()
    expect(transport.current.t).toBeCloseTo(0.016, 6)
    expect(transport.current.isPlaying).toBe(true)
  })

  it('seekTo moves T and re-slaves both sides before the next frame', () => {
    const { a, b, transport } = mountPair({ timingB: { offset: 2, duration: 60 } })
    act(() => transport.current.seekTo(5))
    expect(transport.current.t).toBe(5)
    expect(a.seeks).toEqual([5])
    expect(b.seeks).toEqual([3])

    act(() => transport.current.seekTo(999))
    expect(transport.current.t).toBe(62)
    act(() => transport.current.seekTo(-1))
    expect(transport.current.t).toBe(0)
  })

  it('seekTo while playing keeps both sides playing at the new position', () => {
    const { a, b, transport } = mountPair()
    act(() => transport.current.toggle())
    frame()
    expect(a.paused).toBe(false)
    expect(b.paused).toBe(false)

    act(() => transport.current.seekTo(5))
    // No frame() yet: seekTo itself must re-slave with the live playing flag.
    expect(transport.current.t).toBe(5)
    expect(a.paused).toBe(false)
    expect(b.paused).toBe(false)
    expect(a.seeks.at(-1)).toBe(5)
    expect(b.seeks.at(-1)).toBe(5)
  })
})

describe('useSyncedTransport frame stepping', () => {
  function mountPair(fps: number, overrides: Partial<Args> = {}) {
    const a = fakeVideo(fps)
    const b = fakeVideo(fps)
    players.a.videoRef.current = a
    players.b.videoRef.current = b
    return { a, b, transport: mountTransport(fps, fps, overrides) }
  }
  // The frame a fake decoder is showing.
  const shown = (v: { currentTime: number }, fps: number) => Math.round(v.currentTime * fps)

  it('moves both paused sides one frame, although one frame is inside the paused tolerance', () => {
    const { a, b, transport } = mountPair(25)
    act(() => transport.current.seekTo(4.02)) // middle of frame 100
    frame()
    const seeksA = a.seeks.length
    const seeksB = b.seeks.length

    act(() => transport.current.stepFrame(1))
    expect(a.seeks.length).toBe(seeksA + 1)
    expect(b.seeks.length).toBe(seeksB + 1)
    expect(shown(a, 25)).toBe(101)
    expect(shown(b, 25)).toBe(101)

    act(() => transport.current.stepFrame(-1))
    act(() => transport.current.stepFrame(-1))
    expect(shown(a, 25)).toBe(99)
    expect(shown(b, 25)).toBe(99)
  })

  it('seeks a side even when one step is smaller than its own paused tolerance', () => {
    // A real <video> reads back the time it was set to. Stepping at 25fps
    // moves 40ms, inside a 24fps pane's ~41.7ms tolerance, so a step that
    // relied on the drift rule would leave that pane on the old frame.
    const exact = (): SlavableVideo & { seeks: number[] } => {
      let currentTime = 0
      const seeks: number[] = []
      return {
        get currentTime() { return currentTime },
        set currentTime(time) { seeks.push(time); currentTime = time },
        paused: true,
        play() { this.paused = false; return Promise.resolve() },
        pause() { this.paused = true },
        seeks,
      }
    }
    const a = exact()
    const b = exact()
    players.a.videoRef.current = a
    players.b.videoRef.current = b
    // Both panes 24fps; the timecode (and so the steps) at 25fps.
    const transport = mountTransport(24, 24, { fps: 25 })
    act(() => transport.current.stepFrame(1))
    act(() => transport.current.stepFrame(1))
    // t = 0.1s is 24fps frame 2: each pane is parked in that frame's middle.
    expect(a.currentTime).toBeCloseTo(2.5 / 24, 9)
    expect(b.currentTime).toBeCloseTo(2.5 / 24, 9)
    expect(a.seeks).toHaveLength(2)
    expect(b.seeks).toHaveLength(2)
  })

  it('parks a pane at another frame rate in the middle of its own frame, not on an edge', () => {
    // A 30fps timecode steps to the middle of a 30fps frame, which is exactly
    // the edge between two 60fps frames.
    const exact = () => {
      let currentTime = 0
      return {
        get currentTime() { return currentTime },
        set currentTime(time: number) { currentTime = time },
        paused: true,
        play() { this.paused = false; return Promise.resolve() },
        pause() { this.paused = true },
      }
    }
    const a = exact()
    const b = exact()
    players.a.videoRef.current = a
    players.b.videoRef.current = b
    const transport = mountTransport(30, 60, { fps: 30 })
    for (let i = 0; i < 3; i++) act(() => transport.current.stepFrame(1))
    // t = 3.5 / 30 = 7 / 60: A in the middle of its frame 3, B in the middle
    // of its frame 7 (the 60fps frame that starts at t), never on its edge.
    expect(a.currentTime).toBeCloseTo(3.5 / 30, 9)
    expect(b.currentTime).toBeCloseTo(7.5 / 60, 9)
  })

  it('keeps both sides on the same frame over many steps, with no drift', () => {
    const { a, b, transport } = mountPair(24)
    for (let i = 0; i < 48; i++) act(() => transport.current.stepFrame(1))
    frame()
    expect(shown(a, 24)).toBe(48)
    expect(shown(b, 24)).toBe(48)
    // The paused loop accepts the stepped frame and never re-seeks it.
    const settled = a.seeks.length
    frame()
    frame()
    expect(a.seeks.length).toBe(settled)
  })

  it('holds the offset between sides: B shows the frame its offset says', () => {
    const { a, b, transport } = mountPair(25, { timingB: { offset: 0.4, duration: 60 } })
    act(() => transport.current.seekTo(2.02)) // frame 50 on the shared timeline
    act(() => transport.current.stepFrame(1))
    expect(shown(a, 25)).toBe(51)
    expect(shown(b, 25)).toBe(41) // 0.4s = 10 frames later start
  })

  it('pausing from play parks both sides on the same frame', () => {
    const { a, b, transport } = mountPair(25)
    act(() => transport.current.toggle())
    for (let i = 0; i < 9; i++) frame() // 144ms of wall clock
    // Two running videos rarely stop on the same frame: leave B one frame on.
    b.currentTime = transport.current.t + 0.04
    act(() => transport.current.toggle())
    expect(transport.current.isPlaying).toBe(false)
    expect(transport.current.t).toBeCloseTo(0.14) // middle of frame 3
    expect(shown(a, 25)).toBe(3)
    expect(shown(b, 25)).toBe(3)
    frame()
    expect(shown(b, 25)).toBe(3)
  })

  it('pausing at the end of the timeline stays at the end', () => {
    const { transport } = mountPair(25)
    act(() => transport.current.seekTo(60))
    act(() => transport.current.toggle()) // restarts from 0 and plays
    act(() => transport.current.seekTo(60))
    act(() => transport.current.toggle())
    expect(transport.current.t).toBe(60)
  })

  it('pauses playback before stepping', () => {
    const { a, b, transport } = mountPair(25)
    act(() => transport.current.toggle())
    frame()
    expect(a.paused).toBe(false)
    act(() => transport.current.stepFrame(1))
    expect(transport.current.isPlaying).toBe(false)
    expect(a.paused).toBe(true)
    expect(b.paused).toBe(true)
  })
})
