'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import type { UseVideoPlayerReturn } from './use-video-player'

/** The speeds J and L step through on each press, as in an edit suite. */
export const SHUTTLE_RATES = [1, 2, 4, 8] as const

/** The next shuttle speed above `rate`, holding at the fastest. */
export function nextShuttleRate(rate: number): number {
  return SHUTTLE_RATES.find((r) => r > rate) ?? SHUTTLE_RATES[SHUTTLE_RATES.length - 1]
}

type ShuttlePlayer = Pick<
  UseVideoPlayerReturn,
  'videoRef' | 'playbackRate' | 'play' | 'pause' | 'togglePlay' | 'seek' | 'setPlaybackRate'
> & {
  /** The real player supplies these; a stand-in without them is on the ladder. */
  toLadderTime?: (time: number) => number
  fromLadderTime?: (time: number) => number
}

export interface UseShuttleReturn {
  /** Speed of reverse playback, or 0 when not playing in reverse. */
  reverseRate: number
  /** L: play forward, or one step faster if already playing forward. */
  shuttleForward: () => void
  /** J: play in reverse, or one step faster if already playing in reverse. */
  shuttleReverse: () => void
  /** K, Space and the play button: stops either direction, else toggles play. */
  togglePlay: () => void
  /** Pause requests (a comment taking focus): stops either direction in place. */
  pause: () => void
  /** The speed menu: a speed picked there is kept when K stops playback. */
  setPlaybackRate: (rate: number) => void
  /** The speed button during reverse: the next shuttle speed, back to 1x after 8x. */
  cycleReverseRate: () => void
}

/**
 * J/K/L shuttle on top of the video player.
 *
 * A media element can't play backwards: Chrome and Firefox refuse a negative
 * playbackRate. So reverse keeps the element paused and walks currentTime back
 * once per animation frame, by the wall-clock time since the last step times
 * the speed. It only steps when the previous seek has finished, carrying the
 * time owed over, so the speed holds even when seeks are slower than frames
 * and they never queue up behind each other.
 *
 * Steps write the element directly, not through the player's seek(), which
 * also writes the review store's playhead: the asset page re-renders on every
 * store write, and at frame rate that is several times what forward playback
 * costs. The element's `timeupdate` moves the transport as it does forward,
 * and seek() runs once when reverse stops, so the store ends where the
 * element did.
 */
export function useShuttle(player: ShuttlePlayer): UseShuttleReturn {
  const { videoRef, playbackRate, play, seek, toLadderTime, fromLadderTime } = player
  const { pause: playerPause, togglePlay: playerTogglePlay, setPlaybackRate: setRate } = player
  const [reverseRate, setReverseRate] = useState(0)
  // Set while the forward speed came from L rather than the speed menu, so a
  // stop drops back to 1x instead of leaving the next play running at 8x.
  const forwardShuttledRef = useRef(false)
  // The pending reverse step. Stopping cancels it on the spot rather than on
  // the next render, so no step lands after a pause request and moves the
  // playhead off the time it asked for.
  const rafRef = useRef(0)

  // Read from the element, not the isPlaying state: that only updates on the
  // `play` event, so two quick presses of L would both see a paused player.
  const playingNow = useCallback(() => {
    const video = videoRef.current
    return !!video && !video.paused
  }, [videoRef])

  useEffect(() => {
    if (!reverseRate) return
    const video = videoRef.current
    if (!video) return

    let last = performance.now()
    let owed = 0
    // The ladder's start, on the active file's own clock. A master with a
    // nonzero start cannot go below its container start; floor reverse there
    // rather than at the element's zero.
    const floor = Math.max(0, fromLadderTime ? fromLadderTime(0) : 0)
    rafRef.current = requestAnimationFrame(function step(now) {
      owed += ((now - last) / 1000) * reverseRate
      last = now
      if (!video.seeking) {
        const next = Math.max(floor, video.currentTime - owed)
        owed = 0
        video.currentTime = next
        if (next === floor) {
          setReverseRate(0)
          return
        }
      }
      rafRef.current = requestAnimationFrame(step)
    })

    // Forward playback from anywhere (the scrubber, the mobile sheet, a
    // comment) ends reverse, and so does the element moving to another source.
    // After a source change the element's time is the new source's, so the
    // playhead is left where it was rather than synced to it.
    let sourceChanged = false
    const stop = () => setReverseRate(0)
    const onEmptied = () => {
      sourceChanged = true
      stop()
    }
    video.addEventListener('play', stop)
    video.addEventListener('emptied', onEmptied)
    return () => {
      cancelAnimationFrame(rafRef.current)
      video.removeEventListener('play', stop)
      video.removeEventListener('emptied', onEmptied)
      if (!sourceChanged) {
        // The direct reverse steps run on the file's own clock; the store and
        // every comment are on the ladder's.
        seek(toLadderTime ? toLadderTime(video.currentTime) : video.currentTime)
      }
    }
  }, [reverseRate, videoRef, seek, toLadderTime, fromLadderTime])

  const stopReverse = useCallback(() => {
    cancelAnimationFrame(rafRef.current)
    setReverseRate(0)
  }, [])

  const resetForwardShuttle = useCallback(() => {
    if (!forwardShuttledRef.current) return
    forwardShuttledRef.current = false
    setRate(1)
  }, [setRate])

  // However forward playback stops (K, the end of the clip, a comment taking
  // focus), an L speed-up ends with it. A source change stops playback too,
  // but fires no `pause`, only `emptied`.
  useEffect(() => {
    const video = videoRef.current
    if (!video) return
    video.addEventListener('pause', resetForwardShuttle)
    video.addEventListener('emptied', resetForwardShuttle)
    return () => {
      video.removeEventListener('pause', resetForwardShuttle)
      video.removeEventListener('emptied', resetForwardShuttle)
    }
  }, [videoRef, resetForwardShuttle])

  const shuttleForward = useCallback(() => {
    if (reverseRate || !playingNow()) {
      stopReverse()
      forwardShuttledRef.current = false
      setRate(1)
      play()
      return
    }
    const next = nextShuttleRate(playbackRate)
    forwardShuttledRef.current = next > 1
    setRate(next)
  }, [reverseRate, playingNow, stopReverse, playbackRate, play, setRate])

  const shuttleReverse = useCallback(() => {
    if (reverseRate) {
      setReverseRate(nextShuttleRate(reverseRate))
      return
    }
    if (playingNow()) playerPause()
    resetForwardShuttle()
    setReverseRate(1)
  }, [reverseRate, playingNow, playerPause, resetForwardShuttle])

  const togglePlay = useCallback(() => {
    if (reverseRate) {
      stopReverse()
      return
    }
    playerTogglePlay()
  }, [reverseRate, stopReverse, playerTogglePlay])

  const pause = useCallback(() => {
    stopReverse()
    playerPause()
  }, [stopReverse, playerPause])

  const setPlaybackRate = useCallback((rate: number) => {
    forwardShuttledRef.current = false
    setRate(rate)
  }, [setRate])

  const cycleReverseRate = useCallback(() => {
    setReverseRate((rate) => {
      if (!rate) return rate
      const i = SHUTTLE_RATES.indexOf(rate as (typeof SHUTTLE_RATES)[number])
      return SHUTTLE_RATES[(i + 1) % SHUTTLE_RATES.length]
    })
  }, [])

  return {
    reverseRate,
    shuttleForward,
    shuttleReverse,
    togglePlay,
    pause,
    setPlaybackRate,
    cycleReverseRate,
  }
}
