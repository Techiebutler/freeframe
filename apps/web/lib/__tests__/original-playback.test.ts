import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  hasDirectPlayAudio,
  hasTimelineOffset,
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

function decodeError(video: HTMLVideoElement, code: number) {
  Object.defineProperty(video, 'error', { value: { code }, configurable: true })
  video.dispatchEvent(new Event('error'))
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

describe('the two server facts direct play depends on', () => {
  it('accepts only audio the browser is expected to decode', () => {
    expect(hasDirectPlayAudio({ ...source, audio_codec: 'aac' })).toBe(true)
    expect(hasDirectPlayAudio({ ...source, audio_codec: 'mp3' })).toBe(true)
    expect(hasDirectPlayAudio({ ...source, audio_codec: 'pcm_s24le' })).toBe(true)
    expect(hasDirectPlayAudio({ ...source, audio_codec: 'pcm_s24be' })).toBe(true)
    expect(hasDirectPlayAudio({ ...source, audio_codec: 'pcm_f32le' })).toBe(true)
    // A file with no audio is fine; an AC-3 track is not.
    expect(hasDirectPlayAudio({ ...source, audio_codec: '' })).toBe(true)
    expect(hasDirectPlayAudio({ ...source, audio_codec: 'ac3' })).toBe(false)
    // These two big-endian PCM variants play silent in Chrome.
    expect(hasDirectPlayAudio({ ...source, audio_codec: 'pcm_s32be' })).toBe(false)
    expect(hasDirectPlayAudio({ ...source, audio_codec: 'pcm_f32be' })).toBe(false)
    // Not measured is not a pass.
    expect(hasDirectPlayAudio({ ...source, audio_codec: null })).toBe(false)
    expect(hasDirectPlayAudio(source)).toBe(false)
  })

  it('needs a measured timeline offset, including a measured zero', () => {
    expect(hasTimelineOffset({ ...source, timeline_offset_seconds: 0 })).toBe(true)
    expect(hasTimelineOffset({ ...source, timeline_offset_seconds: -2.9768 })).toBe(true)
    expect(hasTimelineOffset({ ...source, timeline_offset_seconds: null })).toBe(false)
    expect(hasTimelineOffset(source)).toBe(false)
    expect(hasTimelineOffset({ ...source, timeline_offset_seconds: NaN })).toBe(false)
  })
})

describe('probeOriginalPlayable', () => {
  it('answers yes once the browser has decoded a frame', async () => {
    const result = probeOriginalPlayable('https://s3.example/a.mp4?sig=1', { timeoutMs: 200 })
    const video = videoInBody()!
    expect(video.preload).toBe('metadata')
    Object.defineProperty(video, 'videoWidth', { value: 1920 })
    Object.defineProperty(video, 'videoHeight', { value: 1080 })
    video.dispatchEvent(new Event('loadeddata'))

    expect(await result).toEqual({ playable: true, definite: true })
    expect(videoInBody()).toBeNull()
  })

  it('answers no when the browser reports it cannot decode the file', async () => {
    const result = probeOriginalPlayable('https://s3.example/b.mp4?sig=1', { timeoutMs: 200 })
    const video = videoInBody()!
    video.dispatchEvent(new Event('loadedmetadata'))
    decodeError(video, 3)

    expect(await result).toEqual({ playable: false, definite: true })
  })

  it('answers no when an unsupported container was parsed but cannot play', async () => {
    const result = probeOriginalPlayable('https://s3.example/b2.mp4?sig=1', { timeoutMs: 200 })
    const video = videoInBody()!
    // Code 4 is only a codec verdict once metadata was parsed; before that it
    // is also what Chrome and WebKit report for an HTTP 404.
    video.dispatchEvent(new Event('loadedmetadata'))
    decodeError(video, 4)

    expect(await result).toEqual({ playable: false, definite: true })
  })

  it('does not remember an HTTP failure that reported code 4 before metadata', async () => {
    const first = probeOriginalPlayable('https://s3.example/http404.mp4?sig=1', { timeoutMs: 200 })
    decodeError(videoInBody()!, 4)
    expect(await first).toEqual({ playable: false, definite: false })

    // A retry gets a fresh element and can still answer yes.
    const second = probeOriginalPlayable('https://s3.example/http404.mp4?sig=2', { timeoutMs: 200 })
    const video = videoInBody()!
    Object.defineProperty(video, 'videoWidth', { value: 1920 })
    Object.defineProperty(video, 'videoHeight', { value: 1080 })
    video.dispatchEvent(new Event('loadeddata'))
    expect(await second).toEqual({ playable: true, definite: true })
  })

  it('does not remember a timeout or a network error as a decode verdict', async () => {
    vi.useFakeTimers()
    const first = probeOriginalPlayable('https://s3.example/c.mp4?sig=1', { timeoutMs: 50 })
    await vi.advanceTimersByTimeAsync(50)

    expect(await first).toEqual({ playable: false, definite: false })

    // A later attempt gets a fresh element, so a slow first byte does not hide
    // Original for the rest of the session.
    const second = probeOriginalPlayable('https://s3.example/c.mp4?sig=1', { timeoutMs: 50 })
    const video = videoInBody()!
    expect(video).not.toBeNull()
    video.dispatchEvent(new Event('loadedmetadata'))
    decodeError(video, 4)
    expect(await second).toEqual({ playable: false, definite: true })
  })

  it('treats a network error as indefinite, not as unsupported', async () => {
    const result = probeOriginalPlayable('https://s3.example/e.mp4?sig=1', { timeoutMs: 200 })
    const video = videoInBody()!
    video.dispatchEvent(new Event('loadedmetadata'))
    decodeError(video, 2)

    expect(await result).toEqual({ playable: false, definite: false })
  })

  it('remembers the answer for the file, not for one signature', async () => {
    const first = probeOriginalPlayable('https://s3.example/d.mp4?sig=1', { timeoutMs: 200 })
    const video = videoInBody()!
    Object.defineProperty(video, 'videoWidth', { value: 640 })
    Object.defineProperty(video, 'videoHeight', { value: 360 })
    video.dispatchEvent(new Event('loadeddata'))
    await first

    const second = probeOriginalPlayable('https://s3.example/d.mp4?sig=2', { timeoutMs: 200 })
    expect(await second).toEqual({ playable: true, definite: true })
    expect(videoInBody()).toBeNull()
  })

  it('stops the download when the viewer leaves', async () => {
    const controller = new AbortController()
    const result = probeOriginalPlayable('https://s3.example/f.mp4?sig=1', {
      timeoutMs: 8000,
      signal: controller.signal,
    })
    const video = videoInBody()!
    const remove = vi.spyOn(video, 'remove')

    controller.abort()

    expect(await result).toEqual({ playable: false, definite: false })
    expect(remove).toHaveBeenCalled()
    expect(videoInBody()).toBeNull()
  })
})
