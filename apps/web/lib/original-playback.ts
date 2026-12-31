/**
 * Direct playback of the uploaded file.
 *
 * The server says who may have the master, how fast it is on average, and how
 * its clock sits against the ladder's. Two questions remain, and both belong
 * to the client:
 *
 *  - Can this browser decode this file? Codec support is not a property of the
 *    file: the same ProRes master plays in one browser and errors in another,
 *    and Chrome's H.264 support excludes profiles Safari accepts. A hidden
 *    <video> answering `loadeddata` is the only honest test. It is run lazily,
 *    only when Auto has a measured link to switch on or the quality menu is
 *    opened, and it asks for metadata rather than the whole file.
 *
 *  - Can this connection carry it? The average bitrate is the file's size over
 *    its duration; the measurement is hls.js's own estimate from the segments
 *    already being played. Direct play needs headroom over the average because
 *    a VBR master peaks above it.
 */

export interface OriginalSource {
  url: string
  content_type: string
  size_bytes: number
  duration_seconds?: number | null
  bitrate_bps?: number | null
  width?: number | null
  height?: number | null
  /**
   * The measured difference between the ladder's clock and the file's:
   * `ladder_time = original_time + timeline_offset_seconds`.
   */
  timeline_offset_seconds?: number | null
  /** The first audio stream's codec, or "" when the file has no audio. */
  audio_codec?: string | null
}

/** The quality menu's value for the original; -1 is Auto, 0..n are HLS rungs. */
export const ORIGINAL_QUALITY = -2
export const AUTO_QUALITY = -1

/**
 * How much faster than the file's average the link must measure. Average
 * bitrate hides the peaks a VBR master was encoded with, and a switch that
 * stalls immediately is worse than the rung it left.
 */
export const ORIGINAL_HEADROOM = 1.5

/**
 * Audio codecs HTML media plays broadly enough to direct-play. A video-only
 * probe passes an AC-3 master in Chrome and then plays it silent, so the
 * server refuses anything outside this list. Kept here as well because a
 * payload from an older server must not slip through without the check.
 */
const DIRECT_PLAY_AUDIO_CODECS = new Set([
  'aac', 'mp3', 'opus',
  'pcm_s16le', 'pcm_s24le', 'pcm_s32le',
  'pcm_s16be', 'pcm_s24be',
  'pcm_f32le', 'pcm_u8',
])

/** The file's average bitrate, or null when nothing here can establish it. */
export function originalBitrateBps(source: OriginalSource): number | null {
  if (typeof source.bitrate_bps === 'number' && source.bitrate_bps > 0) {
    return source.bitrate_bps
  }
  const duration = source.duration_seconds
  if (typeof duration !== 'number' || !Number.isFinite(duration) || duration <= 0) {
    return null
  }
  if (!Number.isFinite(source.size_bytes) || source.size_bytes <= 0) {
    return null
  }
  return (source.size_bytes * 8) / duration
}

/**
 * Whether a measured link can carry the original with the headroom it needs.
 * No measurement is not a pass: a guess is how a fast-looking switch ends in a
 * spinner.
 */
export function linkCanCarryOriginal(
  measuredBps: number | null | undefined,
  source: OriginalSource,
  headroom = ORIGINAL_HEADROOM,
): boolean {
  if (typeof measuredBps !== 'number' || !Number.isFinite(measuredBps) || measuredBps <= 0) {
    return false
  }
  const bitrate = originalBitrateBps(source)
  if (bitrate === null) return false
  return measuredBps >= bitrate * headroom
}

/**
 * Whether the file's audio is one a browser can be expected to play. `null`
 * or `undefined` means the server did not measure it, which is not a pass;
 * the empty string means a file with no audio, which is.
 */
export function hasDirectPlayAudio(source: OriginalSource): boolean {
  if (typeof source.audio_codec !== 'string') return false
  if (source.audio_codec === '') return true
  return DIRECT_PLAY_AUDIO_CODECS.has(source.audio_codec)
}

/**
 * Whether the server measured how the two clocks relate. Without it the
 * player cannot keep a comment on the same frame, so direct play is refused.
 */
export function hasTimelineOffset(source: OriginalSource): boolean {
  return typeof source.timeline_offset_seconds === 'number'
    && Number.isFinite(source.timeline_offset_seconds)
}

/**
 * Whether the viewer asked to save data. Automatic direct play is off then;
 * picking Original from the menu still works, because that is explicit.
 */
export function prefersReducedData(): boolean {
  if (typeof navigator === 'undefined') return false
  const connection = (navigator as Navigator & {
    connection?: { saveData?: boolean }
  }).connection
  return connection?.saveData === true
}

export interface ProbeOriginalOptions {
  /** How long to wait for a frame before giving up. */
  timeoutMs?: number
  /** Cancels the probe when the viewer leaves or the offered file changes. */
  signal?: AbortSignal
}

export interface ProbeOriginalResult {
  playable: boolean
  /**
   * Whether the answer is a decode verdict (`loadeddata`, or a decode error)
   * rather than a timeout or a network failure. Only a definite answer is
   * remembered; a slow first load must not hide Original for the session.
   */
  definite: boolean
}

// One probe per file, not per presigned URL: the signature changes on every
// request while the object behind it does not. Indefinite answers are removed
// as soon as they settle, so a later attempt can try again.
const probeResults = new Map<string, Promise<ProbeOriginalResult>>()

function probeKey(url: string): string {
  try {
    return new URL(url, 'http://localhost').pathname
  } catch {
    return url
  }
}

/**
 * Whether this browser can decode this file, tested by asking it to.
 *
 * `loadeddata` is deliberately the success signal rather than `loadedmetadata`:
 * a container can be parsed, and a duration reported, while the video decoder
 * still has no way to produce a frame (measured with FFV1 and MPEG-2, both of
 * which fire `error` and never `loadeddata`). With `preload='metadata'` Chrome
 * still fires it after fetching far less than a full preload.
 *
 * The element is muted and hidden, so no autoplay policy applies. It is torn
 * down as soon as the answer is known, and an abort removes it at once rather
 * than letting it keep downloading after the viewer has left.
 */
export function probeOriginalPlayable(
  url: string,
  options: ProbeOriginalOptions = {},
): Promise<ProbeOriginalResult> {
  const key = probeKey(url)
  const cached = probeResults.get(key)
  if (cached) return cached

  const { timeoutMs = 8000, signal } = options
  const result = new Promise<ProbeOriginalResult>((resolve) => {
    if (typeof document === 'undefined') {
      resolve({ playable: false, definite: false })
      return
    }
    if (signal?.aborted) {
      resolve({ playable: false, definite: false })
      return
    }

    const video = document.createElement('video')
    video.preload = 'metadata'
    video.muted = true
    video.playsInline = true
    video.setAttribute('aria-hidden', 'true')
    video.style.position = 'fixed'
    video.style.left = '-9999px'
    video.style.width = '1px'
    video.style.height = '1px'
    video.style.opacity = '0'
    video.style.pointerEvents = 'none'

    let settled = false
    let gotMetadata = false
    const finish = (playable: boolean, definite: boolean) => {
      if (settled) return
      settled = true
      window.clearTimeout(timer)
      signal?.removeEventListener('abort', onAbort)
      video.removeEventListener('loadedmetadata', onLoadedMetadata)
      video.removeEventListener('loadeddata', onLoadedData)
      video.removeEventListener('error', onError)
      video.removeAttribute('src')
      video.load()
      video.remove()
      resolve({ playable, definite })
    }
    const onLoadedMetadata = () => { gotMetadata = true }
    const onLoadedData = () => finish(video.videoWidth > 0 && video.videoHeight > 0, true)
    const onError = () => {
      // MEDIA_ERR_DECODE (3) is always a decode verdict. Chrome and WebKit
      // both report MEDIA_ERR_SRC_NOT_SUPPORTED (4) for an HTTP 404 or a
      // refused connection too, so code 4 is only remembered once the element
      // has actually parsed metadata; a failed fetch is not a codec verdict.
      const code = video.error?.code
      finish(false, code === 3 || (code === 4 && gotMetadata))
    }
    const onAbort = () => finish(false, false)
    const timer = window.setTimeout(() => finish(false, false), timeoutMs)

    video.addEventListener('loadedmetadata', onLoadedMetadata)
    video.addEventListener('loadeddata', onLoadedData)
    video.addEventListener('error', onError)
    signal?.addEventListener('abort', onAbort, { once: true })
    document.body.appendChild(video)
    video.src = url
    video.load()
  })

  probeResults.set(key, result)
  void result.then((answer) => {
    if (!answer.definite) probeResults.delete(key)
  })
  return result
}

/** Test hook: forget every remembered answer. */
export function resetOriginalProbeCache(): void {
  probeResults.clear()
}
