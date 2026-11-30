import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  linkCanCarryOriginal,
  originalBitrateBps,
  probeOriginalPlayable,
  resetOriginalProbeCache,
  type OriginalSource,
} from '../original-playback'

const source: OriginalSource = {
  url: 'https://s3.example/raw.mp4?sig=x',
  content_type: 'video/mp4',
  size_bytes: 500_000_000,
  duration_seconds: 80,
}

function videoInBody(): HTMLVideoElement | null {
  return document.body.querySelector('video')
}

afterEach(() => {
  resetOriginalProbeCache()
  document.body.innerHTML = ''
  vi.useRealTimers()
})

describe('originalBitrateBps', () => {
  it('uses the bitrate the server worked out', () => {
    expect(originalBitrateBps({ ...source, bitrate_bps: 12_345_678 })).toBe(12_345_678)
  })

  it('derives it from size and duration when the server did not', () => {
    expect(originalBitrateBps(source)).toBe(50_000_000)
  })

  it('refuses to invent one without a duration or a size', () => {
    expect(originalBitrateBps({ ...source, duration_seconds: null })).toBeNull()
    expect(originalBitrateBps({ ...source, duration_seconds: 0 })).toBeNull()
    expect(originalBitrateBps({ ...source, size_bytes: 0 })).toBeNull()
  })
})

describe('linkCanCarryOriginal', () => {
  it('needs headroom over the average, because a VBR master peaks above it', () => {
    expect(linkCanCarryOriginal(50_000_000, source)).toBe(false)
    expect(linkCanCarryOriginal(75_000_000, source)).toBe(true)
  })

  it('never treats a missing measurement as a pass', () => {
    expect(linkCanCarryOriginal(null, source)).toBe(false)
    expect(linkCanCarryOriginal(undefined, source)).toBe(false)
    expect(linkCanCarryOriginal(0, source)).toBe(false)
  })

  it('cannot pass a file with no bitrate to compare against', () => {
    expect(linkCanCarryOriginal(1_000_000_000, { ...source, duration_seconds: null })).toBe(false)
  })
})

describe('probeOriginalPlayable', () => {
  it('answers yes once the browser has decoded a frame', async () => {
    const result = probeOriginalPlayable('https://s3.example/a.mp4?sig=1', 200)
    const video = videoInBody()!
    Object.defineProperty(video, 'videoWidth', { value: 1920 })
    Object.defineProperty(video, 'videoHeight', { value: 1080 })
    video.dispatchEvent(new Event('loadeddata'))

    expect(await result).toBe(true)
    expect(videoInBody()).toBeNull()
  })

  it('answers no when the browser reports it cannot decode the file', async () => {
    const result = probeOriginalPlayable('https://s3.example/b.mp4?sig=1', 200)
    videoInBody()!.dispatchEvent(new Event('error'))

    expect(await result).toBe(false)
  })

  it('answers no when nothing has decoded within the timeout', async () => {
    vi.useFakeTimers()
    const result = probeOriginalPlayable('https://s3.example/c.mp4?sig=1', 50)
    await vi.advanceTimersByTimeAsync(50)

    expect(await result).toBe(false)
  })

  it('remembers the answer for the file, not for one signature', async () => {
    const first = probeOriginalPlayable('https://s3.example/d.mp4?sig=1', 200)
    const video = videoInBody()!
    Object.defineProperty(video, 'videoWidth', { value: 640 })
    Object.defineProperty(video, 'videoHeight', { value: 360 })
    video.dispatchEvent(new Event('loadeddata'))
    await first

    const second = probeOriginalPlayable('https://s3.example/d.mp4?sig=2', 200)
    expect(await second).toBe(true)
    expect(videoInBody()).toBeNull()
  })
})
