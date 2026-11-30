/**
 * Direct playback of the uploaded file.
 *
 * The server says who may have the master and how fast it is on average. Two
 * questions remain, and both belong to the client:
 *
 *  - Can this browser decode this file? Codec support is not a property of the
 *    file: the same ProRes master plays in one browser and errors in another,
 *    and Chrome's H.264 support excludes profiles Safari accepts. A hidden
 *    <video> answering `loadeddata` is the only honest test, and it costs a
 *    frame's worth of data rather than the whole file.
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

// One probe per file, not per presigned URL: the signature changes on every
// request while the object behind it does not.
const probeResults = new Map<string, Promise<boolean>>()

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
 * which fire `error` and never `loadeddata`). The element is muted and hidden,
 * so no autoplay policy applies, and it is torn down as soon as the answer is
 * known.
 */
export function probeOriginalPlayable(url: string, timeoutMs = 8000): Promise<boolean> {
  const key = probeKey(url)
  const cached = probeResults.get(key)
  if (cached) return cached

  const result = new Promise<boolean>((resolve) => {
    if (typeof document === 'undefined') {
      resolve(false)
      return
    }

    const video = document.createElement('video')
    video.preload = 'auto'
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
    const finish = (playable: boolean) => {
      if (settled) return
      settled = true
      window.clearTimeout(timer)
      video.removeEventListener('loadeddata', onLoadedData)
      video.removeEventListener('error', onError)
      video.removeAttribute('src')
      video.load()
      video.remove()
      resolve(playable)
    }
    const onLoadedData = () => finish(video.videoWidth > 0 && video.videoHeight > 0)
    const onError = () => finish(false)
    const timer = window.setTimeout(() => finish(false), timeoutMs)

    video.addEventListener('loadeddata', onLoadedData)
    video.addEventListener('error', onError)
    document.body.appendChild(video)
    video.src = url
    video.load()
  })

  probeResults.set(key, result)
  return result
}

/** Test hook: forget every remembered answer. */
export function resetOriginalProbeCache(): void {
  probeResults.clear()
}
