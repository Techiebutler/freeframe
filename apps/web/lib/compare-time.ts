/** Pure time math for the version-compare overlay. All times in seconds. */

export interface SideTiming {
  /** Leading padding before this side starts on the shared timeline (>= 0). */
  offset: number
  /** Media duration of this side. */
  duration: number
}

export function tMax(a: SideTiming, b: SideTiming): number {
  return Math.max(a.offset + a.duration, b.offset + b.duration)
}

/** Transport time -> this side's local media time (holds first/last frame). */
export function localTime(t: number, side: SideTiming): number {
  return Math.min(Math.max(t - side.offset, 0), side.duration)
}

export function sideNotStarted(t: number, side: SideTiming): boolean {
  return t < side.offset
}

export function sideEnded(t: number, side: SideTiming): boolean {
  return t >= side.offset + side.duration
}

/** Position of a comment marker on the shared scrubber, clamped to [0, 1]. */
export function markerPosition(tc: number, side: SideTiming, total: number): number {
  if (total <= 0) return 0
  return Math.min(Math.max((tc + side.offset) / total, 0), 1)
}

/** Seconds per frame; 0.04 (~25fps) when fps is unknown (pre-backfill files). */
export function frameStep(fps?: number | null): number {
  return fps && fps > 0 ? 1 / fps : 0.04
}

/**
 * Transport time one frame before (dir -1) or after (dir 1) `t`, for frame
 * stepping. Lands in the MIDDLE of the target frame, never on its edge: a
 * seek to an exact frame boundary (k / fps) can show frame k - 1 when the
 * float lands a hair short, which would put the two panes a frame apart.
 * Clamped to the first and last frame of a timeline `total` seconds long.
 */
export function frameStepTime(t: number, dir: -1 | 1, fps: number | null | undefined, total: number): number {
  const f = frameStep(fps)
  if (total <= 0) return 0
  // The small epsilon keeps a time already in the middle of frame k (which
  // the float may store a hair low) counted as frame k, not k - 1.
  const index = Math.floor(t / f + 1e-6)
  const last = Math.max(Math.ceil(total / f - 1e-6) - 1, 0)
  const target = Math.min(Math.max(index + dir, 0), last)
  return Math.min((target + 0.5) * f, total)
}

/**
 * The middle of the frame `t` falls in, clamped to the timeline. Pausing
 * parks both sides here, so they stop on the same frame, not up to one
 * frame apart as two independently running videos can be.
 */
export function frameMidTime(t: number, fps: number | null | undefined, total: number): number {
  return frameMiddle(t, frameStep(fps), total)
}

/**
 * The middle of the frame `time` falls in, for frames `frameDuration` long,
 * clamped to [0, max]. The forced seeks use it per side, with each side's own
 * frame length, so a version at another frame rate than the timecode's also
 * lands mid-frame rather than on an edge.
 */
export function frameMiddle(time: number, frameDuration: number, max: number): number {
  if (max <= 0 || frameDuration <= 0) return Math.max(Math.min(time, max), 0)
  const last = Math.max(Math.ceil(max / frameDuration - 1e-6) - 1, 0)
  const index = Math.min(Math.max(Math.floor(time / frameDuration + 1e-6), 0), last)
  return Math.min((index + 0.5) * frameDuration, max)
}

/** True when a slaved video has drifted past the correction threshold. */
export function driftedBeyond(expected: number, actual: number, thresholdSec = 0.05): boolean {
  return Math.abs(actual - expected) > thresholdSec
}

export function parseOffsetParam(v: string | null): number {
  const n = v === null ? NaN : Number.parseFloat(v)
  return Number.isFinite(n) && n >= 0 ? n : 0
}

/**
 * Key of the version pair a set of sync offsets was calibrated for. Written to
 * the URL as `offFor` next to `offA`/`offB`, so the offsets say which pair they
 * belong to instead of relying on being cleared in step with a version switch.
 */
export function offsetPairKey(leftId: string | null | undefined, rightId: string): string {
  return `${leftId ?? ''}:${rightId}`
}

/**
 * Sync offsets that are valid for the pair currently shown. Offsets tagged for a
 * different pair are stale and resolve to 0. A URL with no `offFor` (a link shared
 * before the tag existed) was calibrated for the pair that was on screen when the
 * overlay opened, so `legacyPair` stands in for the missing tag: its offsets apply
 * to that pair and to no other.
 */
export function resolveOffsets(
  params: { offA: string | null; offB: string | null; offFor: string | null },
  pairKey: string,
  legacyPair: string,
): { offA: number; offB: number } {
  if ((params.offFor ?? legacyPair) !== pairKey) return { offA: 0, offB: 0 }
  return { offA: parseOffsetParam(params.offA), offB: parseOffsetParam(params.offB) }
}

/** Compare button gating: video/image asset with >= 2 ready versions. */
export function canCompare(
  assetType: string,
  versions: Array<{ processing_status: string }>,
): boolean {
  if (assetType !== 'video' && assetType !== 'image') return false
  return versions.filter((v) => v.processing_status === 'ready').length >= 2
}
