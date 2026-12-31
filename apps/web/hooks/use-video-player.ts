'use client'

import Hls, { type Level } from 'hls.js'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useReviewStore } from '@/stores/review-store'
import { hlsStartConfig, saveBandwidth } from '@/lib/hls-bandwidth'
import {
  AUTO_QUALITY,
  ORIGINAL_QUALITY,
  hasDirectPlayAudio,
  hasTimelineOffset,
  linkCanCarryOriginal,
  prefersReducedData,
  probeOriginalPlayable,
  type OriginalSource,
} from '@/lib/original-playback'

// ─── Types ────────────────────────────────────────────────────────────────────

export interface QualityLevel {
  index: number
  height: number
  bitrate: number
  label: string
}

/** Which file the element is showing: the HLS ladder or the uploaded master. */
export type PlaybackSource = 'hls' | 'original'

/**
 * The browser probe's answer. Only `playable` puts Original on offer:
 * `idle` has not asked yet (the menu asks when it opens), `probing` is waiting
 * for the browser, and `unplayable` is a definite decode refusal.
 */
export type OriginalPlaybackState = 'idle' | 'probing' | 'playable' | 'unplayable'

export interface VideoPlayerControls {
  play: () => void
  pause: () => void
  togglePlay: () => void
  seek: (time: number) => void
  setPlaybackRate: (rate: number) => void
  setQuality: (levelIndex: number) => void
  /** Ask the browser about the original, e.g. when the quality menu opens. */
  requestOriginalProbe: () => void
  /** Convert a value read from the element into the ladder's canonical time. */
  toLadderTime: (time: number) => number
  /** Convert a ladder time into the active source element's own clock. */
  fromLadderTime: (time: number) => number
  setVolume: (volume: number) => void
  toggleMute: () => void
  toggleFullscreen: (containerEl: HTMLElement) => void
}

export interface VideoPlayerState {
  isPlaying: boolean
  currentTime: number
  duration: number
  buffered: number
  volume: number
  isMuted: boolean
  playbackRate: number
  qualityLevels: QualityLevel[]
  currentQuality: number
  selectedQuality: number
  isLoading: boolean
  isFullscreen: boolean
  error: string | null
  /** Which file is actually playing. */
  activeSource: PlaybackSource
  /** What the browser probe said about the original. */
  originalState: OriginalPlaybackState
  /** hls.js's last measured throughput, in bits per second. */
  bandwidthEstimate: number | null
}

export interface UseVideoPlayerReturn extends VideoPlayerControls, VideoPlayerState {
  videoRef: React.RefObject<HTMLVideoElement | null>
  hlsRef: React.RefObject<Hls | null>
}

// ─── Hook ─────────────────────────────────────────────────────────────────────

export interface UseVideoPlayerOptions {
  /** Compare panes: don't touch global review-store signals (seekTarget/playheadTime/activeAnnotation). */
  detached?: boolean
  /**
   * The uploaded file, when the server says this caller may have it.
   * Whether it plays is decided here: codec support by the browser's own
   * probe, connection speed by hls.js's measurement.
   */
  original?: OriginalSource | null
}

// Long enough that a normal buffer refill is not a failure, short enough that a
// link which cannot carry the master falls back to the ladder without feeling
// broken. The fallback has to re-attach the ladder, so it costs a short
// rebuffer rather than a seek; it is still better than a permanent spinner.
const ORIGINAL_STALL_TIMEOUT_MS = 6000

export function useVideoPlayer(
  src: string | null,
  options?: UseVideoPlayerOptions,
): UseVideoPlayerReturn {
  const detached = options?.detached === true
  const original = options?.original ?? null
  const originalIsMeasured = original
    ? Boolean(original.url) && hasTimelineOffset(original) && hasDirectPlayAudio(original)
    : false
  const videoRef = useRef<HTMLVideoElement>(null)
  const hlsRef = useRef<Hls | null>(null)
  const syncIntervalRef = useRef<ReturnType<typeof setInterval> | null>(null)
  // The armed `canplay` retry of a rejected play() (see togglePlay), together
  // with the element it was armed on. The <video> is reused across source and
  // version changes and an already-paused element fires no `pause` event, so
  // nothing but an explicit disarm stops a stale retry from starting playback
  // the user did not ask for.
  const playRetryRef = useRef<{ video: HTMLVideoElement; onCanPlay: () => void } | null>(null)
  // Bumped whenever the intent to play ends. A play() that is still pending
  // when the user pauses rejects (AbortError) only AFTER that pause, and must
  // not arm a retry from its own rejection.
  const playIntentRef = useRef(0)

  const { setPlayheadTime, seekTarget, setActiveAnnotation } = useReviewStore()

  const [isPlaying, setIsPlaying] = useState(false)
  const [currentTime, setCurrentTime] = useState(0)
  const [duration, setDuration] = useState(0)
  // The ladder's duration, read from the element. Kept in a ref so event
  // handlers built before a state update still clamp against the right clock.
  const durationRef = useRef(0)
  const [buffered, setBuffered] = useState(0)
  const [volume, setVolumeState] = useState(1)
  const [isMuted, setIsMuted] = useState(false)
  const [playbackRate, setPlaybackRateState] = useState(1)
  // Loading a new source resets the element to its default rate without a
  // `ratechange` the label could follow, so the chosen rate is put back on it.
  const playbackRateRef = useRef(1)
  // When the frame clock last wrote the display, as a `performance.now()`
  // stamp. `timeupdate` reads it to tell a running clock from a stalled one.
  // -Infinity until the first frame, so a clock that has never run never looks
  // alive, whatever the page's clock reads.
  const lastFrameRef = useRef(Number.NEGATIVE_INFINITY)
  const [qualityLevels, setQualityLevels] = useState<QualityLevel[]>([])
  const [currentQuality, setCurrentQuality] = useState(-1) // -1 = no active rung reported
  const [selectedQuality, setSelectedQuality] = useState(-1) // -1 = auto
  const [isLoading, setIsLoading] = useState(false)
  const [isFullscreen, setIsFullscreen] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [activeSource, setActiveSource] = useState<PlaybackSource>('hls')
  const [originalState, setOriginalState] = useState<OriginalPlaybackState>('idle')
  const [bandwidthEstimate, setBandwidthEstimate] = useState<number | null>(null)

  // Where playback resumes when the element is pointed at a different file.
  // A quality switch must not send the viewer back to the beginning; a version
  // change must, and clears this by never setting it.
  const resumeRef = useRef<{ time: number; playing: boolean; rate: number } | null>(null)
  // Automatic upgrades stop after one failed attempt. The menu can still force
  // Original again; only the "decide for the viewer" path gives up.
  const originalFailedRef = useRef(false)
  const stallTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  // The canonical (ladder) time the current stall window started at. A
  // back-seek restarts the window rather than being judged against the old
  // forward position.
  const stallBaselineRef = useRef(0)
  // The effect callbacks close over `activeSource`; the timer and the event
  // handlers need the value as it is when they fire, not when they were built.
  const activeSourceRef = useRef<PlaybackSource>('hls')
  // The offered file as it is when an event fires. The media effect is keyed
  // on the URL, so a re-render that only changes the offset must still reach
  // the handlers.
  const originalRef = useRef<OriginalSource | null>(original)
  useEffect(() => {
    originalRef.current = original
  }, [original])
  // A probe is in flight; only one runs at a time. A definite answer is
  // remembered, an indefinite one leaves the state idle so the menu can retry.
  const probingRef = useRef(false)
  const probeAbortRef = useRef<AbortController | null>(null)
  // Auto asks at most once per offered file. A timeout is not a decode
  // verdict; the menu may ask again, but a playing video must not sit in a
  // probe/retry loop.
  const autoProbeAttemptedRef = useRef(false)
  // A rung the viewer picked while the original was playing. The HLS instance
  // does not exist then, so it is applied when the new manifest is parsed.
  const pendingLevelRef = useRef<number | null>(null)

  // Ends the current intent to play: disarms an armed retry and invalidates a
  // play() that has not settled yet. Removes the listener from the element the
  // retry was armed on and never reads videoRef.current, which React has
  // already nulled by the time a passive effect cleanup runs on unmount.
  const cancelPlayRetry = useCallback(() => {
    playIntentRef.current += 1
    const armed = playRetryRef.current
    if (!armed) return
    playRetryRef.current = null
    armed.video.removeEventListener('canplay', armed.onCanPlay)
  }, [])

  const clearStallTimer = useCallback(() => {
    if (stallTimerRef.current === null) return
    clearTimeout(stallTimerRef.current)
    stallTimerRef.current = null
  }, [])

  // The two files run on different clocks. Comments and annotations are kept
  // in the ladder's time, so a value read from the element is converted on the
  // way in and converted back on the way out. `timeline_offset_seconds` is
  // `ladder_time - original_time`, measured once by the transcoder.
  const clampLadderTime = useCallback((time: number): number => {
    if (!Number.isFinite(time)) return 0
    const ladderDuration = durationRef.current
    const max = Number.isFinite(ladderDuration) && ladderDuration > 0
      ? ladderDuration
      : Number.POSITIVE_INFINITY
    return Math.max(0, Math.min(time, max))
  }, [])

  const sourceTime = useCallback((source: PlaybackSource, time: number): number => {
    if (source !== 'original') return time
    const offset = originalRef.current?.timeline_offset_seconds
    const mapped = typeof offset === 'number' && Number.isFinite(offset)
      ? time + offset
      : time
    return clampLadderTime(mapped)
  }, [clampLadderTime])

  const ladderTimeForSource = useCallback((source: PlaybackSource, time: number): number => {
    if (source !== 'original') return time
    const offset = originalRef.current?.timeline_offset_seconds
    return typeof offset === 'number' && Number.isFinite(offset) ? time - offset : time
  }, [])

  const toLadderTime = useCallback(
    (time: number): number => sourceTime(activeSourceRef.current, time),
    [sourceTime],
  )

  const fromLadderTime = useCallback(
    (time: number): number => ladderTimeForSource(activeSourceRef.current, time),
    [ladderTimeForSource],
  )

  // Point the element at the other file without losing where the viewer was.
  // The media effect tears down whichever player was attached and builds the
  // other one; `resumeRef` is what makes that a quality switch rather than a
  // restart. A pending resume is kept: an original that errors before its
  // metadata resets `currentTime` to zero, and that zero must not overwrite
  // the position the viewer came from.
  const switchSource = useCallback((next: PlaybackSource) => {
    if (activeSourceRef.current === next) return
    const video = videoRef.current
    if (video && resumeRef.current === null) {
      resumeRef.current = {
        time: sourceTime(activeSourceRef.current, video.currentTime),
        playing: !video.paused,
        rate: video.playbackRate,
      }
    }
    clearStallTimer()
    activeSourceRef.current = next
    setActiveSource(next)
  }, [clearStallTimer, sourceTime])

  // A master that cannot keep up is a quality decision, not an error: fall
  // back to the ladder at the same position and stop auto-upgrading this
  // playback. The menu can still retry it.
  const fallBackToHls = useCallback(() => {
    originalFailedRef.current = true
    pendingLevelRef.current = null
    setSelectedQuality(AUTO_QUALITY)
    switchSource('hls')
  }, [switchSource])

  // Arm the "too slow" timer against the canonical position. It is armed when
  // the original is attached, not only when `waiting` fires: a slow first byte
  // can leave Chrome spinning on `loadstart` and `stalled` without ever
  // firing `waiting`, and then nothing would bring the viewer back.
  const armStallTimer = useCallback((baseline: number) => {
    clearStallTimer()
    stallBaselineRef.current = baseline
    stallTimerRef.current = setTimeout(() => {
      stallTimerRef.current = null
      if (activeSourceRef.current !== 'original') return
      const video = videoRef.current
      if (!video) return
      // A paused player never moves: picking Original from the quality menu on
      // a frame is a deliberate pause, not a stalled download.
      if (video.paused && video.readyState >= 2) return
      if (sourceTime('original', video.currentTime) > stallBaselineRef.current + 0.5) return
      fallBackToHls()
    }, ORIGINAL_STALL_TIMEOUT_MS)
  }, [clearStallTimer, fallBackToHls, sourceTime])

  // A seek inside the original is not evidence that a stalled forward play
  // has resumed: a back-seek can leave `currentTime` below the old baseline
  // and trip a false fallback. Restart the window from where the viewer
  // actually is.
  const restartStallTimer = useCallback(() => {
    if (stallTimerRef.current === null) return
    const video = videoRef.current
    if (!video) return
    armStallTimer(sourceTime(activeSourceRef.current, video.currentTime))
  }, [armStallTimer, sourceTime])

  // Reset the playback to the ladder whenever the offered file changes (a new
  // version). Asking the browser is lazy: it happens when Auto has a measured
  // link to switch on, or when the quality menu opens. Probing every view
  // downloads several megabytes for an upgrade that may never be possible.
  useEffect(() => {
    originalFailedRef.current = false
    pendingLevelRef.current = null
    resumeRef.current = null
    probingRef.current = false
    autoProbeAttemptedRef.current = false
    probeAbortRef.current?.abort()
    const controller = new AbortController()
    probeAbortRef.current = controller
    activeSourceRef.current = 'hls'
    setActiveSource('hls')
    setSelectedQuality(AUTO_QUALITY)
    setBandwidthEstimate(null)
    setOriginalState(
      original?.url && !originalIsMeasured ? 'unplayable' : 'idle',
    )
    return () => controller.abort()
  }, [original?.url, originalIsMeasured])

  const requestOriginalProbe = useCallback(() => {
    if (!original?.url) return
    if (!hasTimelineOffset(original) || !hasDirectPlayAudio(original)) {
      setOriginalState('unplayable')
      return
    }
    // A definite answer stands; an indefinite one left the state idle and is
    // deliberately allowed to try again.
    if (probingRef.current || originalState === 'playable'
        || originalState === 'unplayable') {
      return
    }
    probingRef.current = true
    const controller = new AbortController()
    const parent = probeAbortRef.current
    if (parent && !parent.signal.aborted) {
      parent.signal.addEventListener('abort', () => controller.abort(), { once: true })
    }
    probeAbortRef.current = controller
    setOriginalState('probing')
    probeOriginalPlayable(original.url, { signal: controller.signal }).then((answer) => {
      probingRef.current = false
      if (controller.signal.aborted) return
      if (answer.definite) setOriginalState(answer.playable ? 'playable' : 'unplayable')
      else setOriginalState('idle')
    })
  }, [original, originalState])

  // The automatic half of the feature: once hls.js has measured enough
  // throughput to carry the file, ask the browser, then move. Left to Auto
  // only -- a chosen rung is the viewer's decision, a pause has no current
  // bandwidth to judge, and saveData turns the automatic upgrade off while
  // leaving the menu's explicit choice alone.
  useEffect(() => {
    if (detached) return
    if (!original) return
    if (!hasTimelineOffset(original) || !hasDirectPlayAudio(original)) return
    if (activeSource !== 'hls') return
    if (selectedQuality !== AUTO_QUALITY) return
    if (originalFailedRef.current) return
    if (!isPlaying) return
    if (prefersReducedData()) return
    if (!linkCanCarryOriginal(bandwidthEstimate, original)) return
    if (originalState === 'playable') {
      switchSource('original')
      return
    }
    // Deferred out of the effect body: the probe's own state update is the
    // result of an external measurement, not a synchronous render loop. One
    // automatic ask per file; a timeout leaves the state idle and the menu
    // can still retry, but playback must not loop on it.
    if (originalState === 'idle' && !autoProbeAttemptedRef.current) {
      autoProbeAttemptedRef.current = true
      queueMicrotask(requestOriginalProbe)
    }
  }, [
    detached, original, originalState, activeSource, selectedQuality,
    isPlaying, bandwidthEstimate, switchSource, requestOriginalProbe,
  ])

  // Sync playhead to store at ~4fps to avoid excessive re-renders
  useEffect(() => {
    if (detached) return
    syncIntervalRef.current = setInterval(() => {
      const video = videoRef.current
      if (video && !video.paused) {
        setPlayheadTime(sourceTime(activeSourceRef.current, video.currentTime))
      }
    }, 250)
    return () => {
      if (syncIntervalRef.current) clearInterval(syncIntervalRef.current)
    }
  }, [setPlayheadTime, detached, sourceTime])

  // Follow the picture frame by frame while playing. `timeupdate` alone fires
  // only every 250-330 ms in Chrome (7-8 frames at 25 fps), so the timecode
  // moved in steps and jumped when the final update on pause caught up.
  // requestVideoFrameCallback reports each presented frame; requestAnimationFrame
  // is the fallback where it is missing.
  //
  // A detached pane is skipped: no compare code reads its time, so the clock
  // would re-render both panes once per frame for nothing.
  useEffect(() => {
    if (!isPlaying || detached) return
    const video = videoRef.current as (HTMLVideoElement & {
      requestVideoFrameCallback?: (cb: (now: number, meta: { mediaTime: number }) => void) => number
      cancelVideoFrameCallback?: (handle: number) => void
    }) | null
    if (!video) return
    let stopped = false
    if (typeof video.requestVideoFrameCallback === 'function') {
      let handle = 0
      const onFrame = (_now: number, meta: { mediaTime: number }) => {
        if (stopped) return
        lastFrameRef.current = performance.now()
        setCurrentTime(sourceTime(activeSourceRef.current, meta.mediaTime))
        handle = video.requestVideoFrameCallback!(onFrame)
      }
      handle = video.requestVideoFrameCallback(onFrame)
      return () => {
        stopped = true
        video.cancelVideoFrameCallback?.(handle)
      }
    }
    let raf = 0
    const tick = () => {
      if (stopped) return
      lastFrameRef.current = performance.now()
      setCurrentTime(sourceTime(activeSourceRef.current, video.currentTime))
      raf = requestAnimationFrame(tick)
    }
    raf = requestAnimationFrame(tick)
    return () => {
      stopped = true
      cancelAnimationFrame(raf)
    }
  }, [isPlaying, detached, sourceTime])

  // React to external seek requests (e.g. clicking comment timecode)
  useEffect(() => {
    if (detached) return
    if (!seekTarget) return
    const video = videoRef.current
    if (!video) return
    // The comment's time is in the ladder's clock; clamp there against the
    // ladder's duration, then seek the file's own clock. The original's own
    // reported duration is not the ladder's timeline (a nonzero start makes
    // them differ), so clamping against it would land on the wrong frame.
    const seekInSource = (time: number) => {
      const source = activeSourceRef.current
      const ladderTarget = clampLadderTime(time)
      const target = Math.max(0, ladderTimeForSource(source, ladderTarget))
      video.currentTime = target
      setCurrentTime(sourceTime(source, target))
    }
    const dur = video.duration
    // Allow seek even if duration isn't fully resolved yet (NaN/0)
    if (dur && Number.isFinite(dur)) {
      seekInSource(seekTarget.time)
      if (seekTarget.pause) {
        cancelPlayRetry()
        video.pause()
        setIsPlaying(false)
      }
    } else {
      // Queue seek for after metadata loads
      const onLoaded = () => {
        const d = video.duration
        if (d && Number.isFinite(d)) {
          seekInSource(seekTarget.time)
          if (seekTarget.pause) {
            cancelPlayRetry()
            video.pause()
            setIsPlaying(false)
          }
        }
        video.removeEventListener('loadedmetadata', onLoaded)
      }
      video.addEventListener('loadedmetadata', onLoaded)
      return () => video.removeEventListener('loadedmetadata', onLoaded)
    }
  }, [seekTarget, detached, cancelPlayRetry, ladderTimeForSource, sourceTime, clampLadderTime])

  // Fullscreen change listener.
  //
  // Three sources, because the modes report differently: the standard event,
  // Safari's prefixed one (iPadOS, desktop), and the video element's own
  // begin/end events, which are the ONLY signal on an iPhone, where the
  // picture goes fullscreen through the native player rather than the document.
  useEffect(() => {
    const doc = document as Document & { webkitFullscreenElement?: Element | null }
    const video = videoRef.current
    const readDoc = () => setIsFullscreen(!!(document.fullscreenElement || doc.webkitFullscreenElement))
    const enter = () => setIsFullscreen(true)
    const leave = () => setIsFullscreen(false)
    document.addEventListener('fullscreenchange', readDoc)
    document.addEventListener('webkitfullscreenchange', readDoc)
    video?.addEventListener('webkitbeginfullscreen', enter)
    video?.addEventListener('webkitendfullscreen', leave)
    return () => {
      document.removeEventListener('fullscreenchange', readDoc)
      document.removeEventListener('webkitfullscreenchange', readDoc)
      video?.removeEventListener('webkitbeginfullscreen', enter)
      video?.removeEventListener('webkitendfullscreen', leave)
    }
  }, [])

  // HLS + video element setup
  useEffect(() => {
    const video = videoRef.current
    const playbackSrc = activeSource === 'original' && original?.url ? original.url : src
    if (!video || !playbackSrc) return

    setError(null)
    setIsLoading(true)
    // A slow first byte can spin without ever firing `waiting`, so the
    // fallback clock starts when the original is attached. The baseline is
    // the ladder time the viewer is resuming at, not the element's zero.
    if (activeSource === 'original') {
      const wasPlaying = resumeRef.current
        ? resumeRef.current.playing
        : !video.paused
      if (wasPlaying) {
        armStallTimer(
          resumeRef.current?.time ?? sourceTime('original', video.currentTime),
        )
      }
    }

    const onLoadedMetadata = () => {
      video.playbackRate = playbackRateRef.current
      const source = activeSourceRef.current
      // The progress bar and the comment markers stay on the ladder's clock.
      // The original's own container can report a different length (audio
      // past the picture, or a nonzero start), and copying that here would
      // move every marker on screen. The ladder is the canonical timeline.
      if (source !== 'original') {
        durationRef.current = video.duration
        setDuration(video.duration)
      }
      setIsLoading(false)
      // A quality switch resumes where the other file left off. A version
      // change never set this, so it still starts at the beginning.
      const resume = resumeRef.current
      if (resume) {
        resumeRef.current = null
        // `resume.time` is ladder time; clamp it against the ladder's own
        // duration first, then convert to the file being opened. Clamping
        // against the original's duration would clip a nonzero-start master.
        const ladderTarget = clampLadderTime(resume.time)
        const target = Math.max(0, ladderTimeForSource(source, ladderTarget))
        if (target > 0) video.currentTime = target
        video.playbackRate = resume.rate
        if (resume.playing) {
          video.play().catch(() => {
            // The gesture that started the previous file still covers this
            // one; a rejection here means the viewer paused during the swap.
          })
        }
      }
    }

    const onTimeUpdate = () => {
      // Two writers would otherwise set the same display: the frame clock
      // writes the presented frame's `mediaTime`, and `video.currentTime` here
      // can be up to a frame behind it, so the label stepped back on screen.
      // While the clock is running this only skips the display; `timeupdate`
      // stays the writer whenever the clock cannot run. `video.paused` covers
      // the reverse shuttle, which walks `currentTime` on a paused element,
      // and the 300 ms threshold covers a hidden tab, where neither
      // requestVideoFrameCallback nor requestAnimationFrame fires.
      if (video.paused || performance.now() - lastFrameRef.current > 300) {
        setCurrentTime(sourceTime(activeSourceRef.current, video.currentTime))
      }
      // Update buffered end, on the same clock as the display.
      if (video.buffered.length > 0) {
        setBuffered(sourceTime(
          activeSourceRef.current,
          video.buffered.end(video.buffered.length - 1),
        ))
      }
    }

    const onPlay = () => {
      setIsPlaying(true)
      if (!detached) setActiveAnnotation(null)
      if (activeSourceRef.current === 'original' && stallTimerRef.current === null) {
        armStallTimer(sourceTime('original', video.currentTime))
      }
    }
    // Settle the display AND the store on the paused position at once, within
    // a frame of the picture, so a comment written now is anchored there
    // rather than wherever a later update lands. The player's own store sync
    // is throttled and can drop this last value.
    const onPause = () => {
      setIsPlaying(false)
      const time = sourceTime(activeSourceRef.current, video.currentTime)
      setCurrentTime(time)
      if (!detached) setPlayheadTime(time)
      clearStallTimer()
    }
    const onWaiting = () => {
      setIsLoading(true)
      // Only the original can be "too slow": the ladder is already chosen to
      // fit the link. Each stall starts a fresh window at the position where
      // playback stopped; whether it was a refill or a trickle is judged at
      // the end by how far playback actually moved.
      if (activeSourceRef.current !== 'original') return
      armStallTimer(sourceTime('original', video.currentTime))
    }
    const onSeeked = () => {
      // A back-seek can leave the position below the old baseline; a false
      // fallback would then stop auto-upgrading for the rest of the playback.
      restartStallTimer()
    }
    const onCanPlay = () => setIsLoading(false)
    const onVolumeChange = () => {
      setVolumeState(video.volume)
      setIsMuted(video.muted)
    }
    const onEnded = () => {
      setIsPlaying(false)
      if (!detached) {
        setPlayheadTime(sourceTime(activeSourceRef.current, video.duration))
      }
    }
    const onError = () => {
      setIsLoading(false)
      // A file this browser cannot decode is a failed direct-play attempt, not
      // a broken player: the ladder is right there.
      if (activeSourceRef.current === 'original') {
        fallBackToHls()
        return
      }
      setError('Video playback error')
    }
    const onProgress = () => {
      if (video.buffered.length > 0) {
        setBuffered(sourceTime(
          activeSourceRef.current,
          video.buffered.end(video.buffered.length - 1),
        ))
      }
    }

    video.addEventListener('loadedmetadata', onLoadedMetadata)
    video.addEventListener('timeupdate', onTimeUpdate)
    video.addEventListener('play', onPlay)
    video.addEventListener('pause', onPause)
    video.addEventListener('waiting', onWaiting)
    video.addEventListener('seeked', onSeeked)
    video.addEventListener('canplay', onCanPlay)
    video.addEventListener('volumechange', onVolumeChange)
    video.addEventListener('ended', onEnded)
    video.addEventListener('error', onError)
    video.addEventListener('progress', onProgress)

    const isHlsSource = playbackSrc.includes('.m3u8')

    if (isHlsSource && Hls.isSupported()) {
      const hls = new Hls({
        enableWorker: true,
        lowLatencyMode: false,
        ...hlsStartConfig(),
      })
      hlsRef.current = hls
      hls.loadSource(playbackSrc)
      hls.attachMedia(video)

      hls.on(Hls.Events.MANIFEST_PARSED, (_event, data) => {
        const levels: QualityLevel[] = data.levels.map((level: Level, index: number) => ({
          index,
          height: level.height,
          bitrate: level.bitrate,
          // Named by the short side, as the ladder sizes a rung: a portrait
          // 1080x1920 level is 1080p (#452).
          label: level.height
            ? `${Math.min(level.width || level.height, level.height)}p`
            : `${Math.round(level.bitrate / 1000)}kbps`,
        }))
        setQualityLevels(levels)
        setCurrentQuality(-1) // wait for the first active rung
        if (pendingLevelRef.current !== null) {
          // The viewer picked this rung while the original was playing; the
          // ladder did not exist then, so apply it now.
          hls.currentLevel = pendingLevelRef.current
          setSelectedQuality(pendingLevelRef.current)
          pendingLevelRef.current = null
        } else {
          setSelectedQuality(AUTO_QUALITY) // each new manifest starts in auto mode
        }
        setIsLoading(false)
      })

      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (!data.fatal) return
        // A destroyed instance can emit while the master is playing; that is
        // teardown noise, not a reason to swap back.
        if (activeSourceRef.current !== 'hls') return
        setError(`HLS error: ${data.type}`)
        setIsLoading(false)
      })

      hls.on(Hls.Events.LEVEL_SWITCHED, (_event, data) => {
        setCurrentQuality(data.level)
      })

      // Remember the measured bandwidth so the next video starts at the right
      // rung. hls.js samples on the same fragments, in a listener registered
      // before this one, so the estimate here already includes this fragment.
      // Compare panes don't save: two players share the link, so each measures
      // about half of it, and whichever saved last would win.
      hls.on(Hls.Events.FRAG_BUFFERED, (_event, { frag }) => {
        if (frag.type !== 'main' || frag.sn === 'initSegment' || frag.stats.aborted) return
        setBandwidthEstimate(hls.bandwidthEstimate)
        if (detached) return
        saveBandwidth(hls.bandwidthEstimate)
      })
    } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
      // Safari native HLS
      video.src = playbackSrc
    } else {
      // Direct URL (mp4, mp3, etc.)
      video.src = playbackSrc
    }

    return () => {
      // The element outlives this source, so a retry armed for it must not.
      cancelPlayRetry()
      clearStallTimer()
      video.removeEventListener('loadedmetadata', onLoadedMetadata)
      video.removeEventListener('timeupdate', onTimeUpdate)
      video.removeEventListener('play', onPlay)
      video.removeEventListener('pause', onPause)
      video.removeEventListener('waiting', onWaiting)
      video.removeEventListener('seeked', onSeeked)
      video.removeEventListener('canplay', onCanPlay)
      video.removeEventListener('volumechange', onVolumeChange)
      video.removeEventListener('ended', onEnded)
      video.removeEventListener('error', onError)
      video.removeEventListener('progress', onProgress)

      if (hlsRef.current) {
        hlsRef.current.destroy()
        hlsRef.current = null
      }
    }
  }, [
    src, activeSource, original?.url, setPlayheadTime, cancelPlayRetry,
    clearStallTimer, fallBackToHls, armStallTimer, restartStallTimer,
    sourceTime, ladderTimeForSource, clampLadderTime, detached,
  ])

  // ─── Controls ───────────────────────────────────────────────────────────────

  const play = useCallback(() => {
    videoRef.current?.play().catch(() => {
      // Autoplay may be blocked; ignore
    })
  }, [])

  const pause = useCallback(() => {
    cancelPlayRetry()
    videoRef.current?.pause()
  }, [cancelPlayRetry])

  const togglePlay = useCallback(() => {
    const video = videoRef.current
    if (!video) return
    // Every toggle supersedes the previous one: never two listeners, and a
    // toggle to pause takes the retry with it.
    cancelPlayRetry()
    if (video.paused) {
      const intent = playIntentRef.current
      video.play().catch(() => {
        // Paused, re-toggled, or moved to another source while play() was
        // still pending: this rejection is not a first tap that needs a retry.
        if (intent !== playIntentRef.current) return
        // iOS/ManagedMediaSource: the first gesture often only starts buffering,
        // play() rejects without buffered data. Retry once as soon as
        // data is available, otherwise mobile always needs a second tap.
        const onCanPlay = () => {
          playRetryRef.current = null
          video.play().catch(() => {})
        }
        playRetryRef.current = { video, onCanPlay }
        video.addEventListener('canplay', onCanPlay, { once: true })
        hlsRef.current?.startLoad()
      })
    } else {
      video.pause()
    }
  }, [cancelPlayRetry])

  const seek = useCallback((time: number) => {
    const video = videoRef.current
    if (!video) return
    // The caller's time is in the ladder's clock, the same as a comment's.
    // Clamp against the ladder's duration, not the original's own duration,
    // then convert to the active file's clock.
    const source = activeSourceRef.current
    const ladderTarget = clampLadderTime(time)
    const target = Math.max(0, ladderTimeForSource(source, ladderTarget))
    video.currentTime = target
    const canonical = sourceTime(source, target)
    setCurrentTime(canonical)
    if (!detached) setPlayheadTime(canonical)
  }, [setPlayheadTime, detached, ladderTimeForSource, sourceTime, clampLadderTime])

  const setPlaybackRate = useCallback((rate: number) => {
    const video = videoRef.current
    if (!video) return
    video.playbackRate = rate
    playbackRateRef.current = rate
    setPlaybackRateState(rate)
  }, [])

  const setQuality = useCallback((levelIndex: number) => {
    if (levelIndex === ORIGINAL_QUALITY) {
      if (!original?.url) return
      if (originalState !== 'playable') {
        // The menu asks when it opens, so this is only reached from a very
        // fast click or a programmatic choice. Ask, then let the answer show
        // the entry; do not claim a source the browser has not accepted.
        requestOriginalProbe()
        return
      }
      setSelectedQuality(ORIGINAL_QUALITY)
      switchSource('original')
      return
    }
    if (activeSourceRef.current === 'original') {
      // No HLS instance exists while the master plays. Remember the rung and
      // let MANIFEST_PARSED apply it when the ladder comes back.
      pendingLevelRef.current = levelIndex
      setSelectedQuality(levelIndex)
      switchSource('hls')
      return
    }
    const hls = hlsRef.current
    if (!hls) return
    hls.currentLevel = levelIndex // -1 = auto
    setSelectedQuality(levelIndex)
  }, [original?.url, originalState, switchSource, requestOriginalProbe])

  const setVolume = useCallback((vol: number) => {
    const video = videoRef.current
    if (!video) return
    const clamped = Math.max(0, Math.min(1, vol))
    video.volume = clamped
    video.muted = clamped === 0
  }, [])

  const toggleMute = useCallback(() => {
    const video = videoRef.current
    if (!video) return
    video.muted = !video.muted
  }, [])

  // An iPhone has no element fullscreen at all: `Element.requestFullscreen` is
  // undefined there, so this threw "not a function" and the button did nothing.
  // Safari on iPadOS and the desktop has the prefixed element API; an iPhone
  // has only the video element's own native player. Try them in that order.
  //
  // The iPhone path shows the system player, so the annotation overlay and our
  // transport are not visible while it is up. That is a platform limit, not a
  // choice: there is no way to put custom chrome over a fullscreen video there.
  const toggleFullscreen = useCallback((containerEl: HTMLElement) => {
    const doc = document as Document & {
      webkitFullscreenElement?: Element | null
      webkitExitFullscreen?: () => Promise<void> | void
    }
    const el = containerEl as HTMLElement & { webkitRequestFullscreen?: () => Promise<void> | void }
    const video = videoRef.current as (HTMLVideoElement & {
      webkitEnterFullscreen?: () => void
      webkitDisplayingFullscreen?: boolean
    }) | null

    const active = !!(document.fullscreenElement || doc.webkitFullscreenElement)
    if (!active && !video?.webkitDisplayingFullscreen) {
      if (typeof el.requestFullscreen === 'function') {
        void Promise.resolve(el.requestFullscreen()).catch(() => {})
      } else if (typeof el.webkitRequestFullscreen === 'function') {
        void Promise.resolve(el.webkitRequestFullscreen()).catch(() => {})
      } else if (video && typeof video.webkitEnterFullscreen === 'function') {
        video.webkitEnterFullscreen()
      }
      return
    }
    if (typeof document.exitFullscreen === 'function') {
      void Promise.resolve(document.exitFullscreen()).catch(() => {})
    } else if (typeof doc.webkitExitFullscreen === 'function') {
      void Promise.resolve(doc.webkitExitFullscreen()).catch(() => {})
    }
  }, [])

  return {
    videoRef,
    hlsRef,
    // state
    isPlaying,
    currentTime,
    duration,
    buffered,
    volume,
    isMuted,
    playbackRate,
    qualityLevels,
    currentQuality,
    selectedQuality,
    isLoading,
    isFullscreen,
    error,
    activeSource,
    originalState,
    bandwidthEstimate,
    // controls
    play,
    pause,
    togglePlay,
    seek,
    setPlaybackRate,
    setQuality,
    requestOriginalProbe,
    toLadderTime,
    fromLadderTime,
    setVolume,
    toggleMute,
    toggleFullscreen,
  }
}
