'use client'

import * as React from 'react'
import { usePathname, useRouter, useSearchParams } from 'next/navigation'
import { Columns2, FlipHorizontal2, MessageSquare, Volume2, VolumeX, X } from 'lucide-react'
import { cn, versionFps } from '@/lib/utils'
import { useReviewStore } from '@/stores/review-store'
import { useAuthStore } from '@/stores/auth-store'
import { useComments } from '@/hooks/use-comments'
import { useStreamUrl } from '@/hooks/use-stream-url'
import { localTime, offsetPairKey, resolveOffsets, type SideTiming } from '@/lib/compare-time'
import { CompareVersionSelect } from './compare-version-select'
import { CompareScrubber, type ScrubberMarker } from './compare-scrubber'
import { useSyncedTransport } from './use-synced-transport'
import { useSharedTransform } from './use-shared-transform'
import { WipeDivider, WipeViewer } from './wipe-viewer'
import { AnnotationOverlay } from '@/components/review/annotation-overlay'
import { AnnotationCanvas } from '@/components/review/annotation-canvas'
import { VideoFrameConstraint } from '@/components/review/video-player'
import { ImageFrameConstraint } from '@/components/review/image-frame-constraint'
import { CommentPanel } from '@/components/review/comment-panel'
import { CommentInput } from '@/components/review/comment-input'
import type { AssetResponse, AssetVersion } from '@/types'

interface CompareOverlayProps {
  asset: AssetResponse
  versions: AssetVersion[]
  rightVersion: AssetVersion
  onClose(): void
  /** Mirror of the page's role gate — comment inputs render only when true. */
  canComment?: boolean
  /** Mirror of the page's owner gate: offers Delete on other people's comments. */
  canModerate?: boolean
}

interface CompareCommentPanelProps {
  assetId: string
  versionId: string
  side: 'a' | 'b'
  currentUserId?: string
  canModerate: boolean
  offset: number
  seekTo(time: number): void
  pause(): void
  showAnnotation(side: 'a' | 'b', drawing: Record<string, unknown> | null): void
}

// Keep the comment subscription and its mutation callbacks inside the memo
// boundary. The overlay also subscribes to the same SWR cache for markers and
// the composer, but its rAF clock must not reconcile the whole comment tree.
// Only pane configuration changes and actual comment updates enter.
const CompareCommentPanel = React.memo(function CompareCommentPanel({
  assetId, versionId, side, currentUserId, canModerate, offset,
  seekTo, pause, showAnnotation,
}: CompareCommentPanelProps) {
  const comments = useComments(assetId, versionId)
  return (
    <CommentPanel
      comments={comments.comments}
      currentUserId={currentUserId}
      canModerate={canModerate}
      onResolve={comments.resolveComment}
      onDelete={comments.deleteComment}
      onAddReaction={comments.addReaction}
      onRemoveReaction={comments.removeReaction}
      onReply={() => {}}
      onSubmitReply={async (parentId, body) => {
        await comments.createComment(body, undefined, undefined, undefined, parentId)
      }}
      onSeekToTimecode={(tc, shouldPause) => {
        seekTo(tc + offset)
        if (shouldPause) pause()
      }}
      onShowAnnotation={(drawing) => showAnnotation(side, drawing)}
      exportVersionId={versionId}
    />
  )
})

function mediaOf(v: AssetVersion | null | undefined): { fps?: number | null; duration_seconds?: number | null } {
  // AssetVersion embeds media metadata as `files` (MediaFile[], types/index.ts);
  // duration_seconds lives on the first entry. The frame rate goes through
  // versionFps: one that is really a time base would step 1/90000 s at a time.
  return { duration_seconds: v?.files?.[0]?.duration_seconds, fps: versionFps(v) }
}

/** Fullscreen two-version compare. Chrome: select A, (image mode toggle), select B, close. */
export function CompareOverlay({ asset, versions, rightVersion, onClose, canComment = true, canModerate = false }: CompareOverlayProps) {
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const setCurrentVersion = useReviewStore((s) => s.setCurrentVersion)
  const setActiveAnnotation = useReviewStore((s) => s.setActiveAnnotation)
  const setFocusedCommentId = useReviewStore((s) => s.setFocusedCommentId)
  // Remount key for the per-pane AnnotationOverlays (page.tsx idiom) so a
  // re-click on the same comment re-runs the canvas sizing effect.
  const focusedCommentId = useReviewStore((s) => s.focusedCommentId)
  const setIsDrawingMode = useReviewStore((s) => s.setIsDrawingMode)
  const setPendingAnnotation = useReviewStore((s) => s.setPendingAnnotation)
  const { user } = useAuthStore()

  // Isolate compare from the shared review store's annotation/drawing signals:
  // - on MOUNT clear isDrawingMode/pendingAnnotation so a stale unsubmitted
  //   drawing from the normal viewer can't leak into compare;
  // - on UNMOUNT clear everything CommentPanel may have written (it has no prop
  //   override for focusedCommentId/activeAnnotation) so the normal view's
  //   remounted AnnotationOverlay doesn't show a stale drawing. Unmount-scoped:
  //   covers ESC, the X button, and browser-back param stripping.
  React.useEffect(() => {
    setIsDrawingMode(false)
    setPendingAnnotation(null)
    return () => {
      setActiveAnnotation(null)
      setFocusedCommentId(null)
      setIsDrawingMode(false)
      setPendingAnnotation(null)
    }
  }, [setActiveAnnotation, setFocusedCommentId, setIsDrawingMode, setPendingAnnotation])

  const ready = React.useMemo(
    () => versions.filter((v) => v.processing_status === 'ready').sort((a, b) => a.version_number - b.version_number),
    [versions],
  )

  // Left = ?compare= param (fallback: nearest other ready version). Right = the
  // store's current version; ?right= names it so a reload restores it (#299).
  const compareParam = searchParams.get('compare')
  const leftFor = (r: AssetVersion) =>
    ready.find((v) => v.id === compareParam) ??
    [...ready].reverse().find((v) => v.version_number < r.version_number) ??
    ready.find((v) => v.id !== r.id) ?? null
  const left = leftFor(rightVersion)
  const right = rightVersion
  // The ready version ?right= names, if any. ReviewProvider opens on it, but only
  // when it mounts; see the restore effect below for an already-mounted page.
  const rightParam = searchParams.get('right')
  const urlRight = ready.find((v) => v.id === rightParam) ?? null

  const isVideo = asset.asset_type === 'video'
  // Images open in wipe and video side by side; `mode` in the URL overrides
  // either, so a shared link keeps the layout it was sent in.
  const modeParam = searchParams.get('mode')
  const mode: 'wipe' | 'sbs' = isVideo
    ? (modeParam === 'wipe' ? 'wipe' : 'sbs')
    : (modeParam === 'sbs' ? 'sbs' : 'wipe')
  // Offsets only apply to the pair they were calibrated for (`offFor`). The right
  // version lives in the store and changes before the URL write that clears its
  // offsets lands, so the pair is checked at render time instead of relying on
  // the two updates arriving together. A legacy URL has no `offFor`; its offsets
  // belong to the pair shown when the overlay opened, which is pinned in state.
  const pairKey = offsetPairKey(left?.id, right.id)
  // The pair the overlay opens on is the one the URL names, even while the store
  // still shows another right version for the commit before the restore lands.
  const [mountPair] = React.useState(() => {
    const openRight = urlRight ?? right
    return offsetPairKey(leftFor(openRight)?.id, openRight.id)
  })
  const { offA, offB } = resolveOffsets(
    { offA: searchParams.get('offA'), offB: searchParams.get('offB'), offFor: searchParams.get('offFor') },
    pairKey,
    mountPair,
  )

  // Every write names the right pane, so even a link opened without ?right=
  // describes its pair once anything in compare is changed.
  const writeParams = React.useCallback(
    (mutate: (p: URLSearchParams) => void) => {
      const p = new URLSearchParams(searchParams.toString())
      p.set('right', right.id)
      mutate(p)
      router.replace(`${pathname}?${p.toString()}`, { scroll: false })
    },
    [router, pathname, searchParams, right.id],
  )

  // ReviewProvider reads ?right= only when it mounts, so a soft navigation to a
  // compare URL on an already-open review page lands here with the store still
  // on another version. Restore the named version once, on mount. If the URL
  // names a version that is unknown or not ready, the store's version stays and
  // one write names it instead, so the URL matches the pair on screen (#299).
  // writeParams builds on this render's params, so the write keeps the rest of
  // the URL as it is now and cannot bring back a param removed earlier.
  const restoredRightRef = React.useRef(false)
  React.useEffect(() => {
    if (restoredRightRef.current) return
    restoredRightRef.current = true
    if (!rightParam) return
    if (!urlRight) writeParams(() => {})
    else if (urlRight.id !== right.id) setCurrentVersion(urlRight)
  }, [rightParam, urlRight, right.id, writeParams, setCurrentVersion])

  // Streams
  const { url: urlA, error: errA } = useStreamUrl(asset.id, left?.id ?? null)
  const { url: urlB, error: errB } = useStreamUrl(asset.id, right.id)

  // Timings — ONE source shared by the transport, scrubber, localTime and markers.
  // Stored metadata first; reactive element-duration fallback (below) for
  // pre-backfill files whose MediaFile rows lack duration_seconds.
  const mediaA = mediaOf(left)
  const mediaB = mediaOf(right)
  const fps = mediaB.fps ?? mediaA.fps ?? null

  const [elemDur, setElemDur] = React.useState<{ a: number | null; b: number | null }>({ a: null, b: null })

  const timingA: SideTiming = { offset: offA, duration: mediaA.duration_seconds ?? elemDur.a ?? 0 }
  const timingB: SideTiming = { offset: offB, duration: mediaB.duration_seconds ?? elemDur.b ?? 0 }

  // Exclusive-unmute audio: at most one side is ever audible. 'b' preserves
  // the pre-existing default (side B carried audio, hardcoded). Declared
  // before the transport: the audible side is the transport's clock master
  // (its media clock owns T, so it never receives audible corrective seeks).
  const [audioSide, setAudioSide] = React.useState<'a' | 'b' | 'none'>('b')

  const transport = useSyncedTransport({
    urlA: isVideo ? urlA : null,
    urlB: isVideo ? urlB : null,
    timingA,
    timingB,
    audibleSide: isVideo ? (audioSide === 'none' ? null : audioSide) : null,
    fpsA: mediaA.fps ?? null,
    fpsB: mediaB.fps ?? null,
    fps,
  })

  // Reactive element-duration fallback: re-render when metadata loads (a render-time
  // videoRef.current?.duration read would go stale while paused).
  const videoRefA = transport.playerA.videoRef
  const videoRefB = transport.playerB.videoRef
  React.useEffect(() => {
    if (!isVideo) return
    const sides: Array<['a' | 'b', HTMLVideoElement | null]> = [
      ['a', videoRefA.current],
      ['b', videoRefB.current],
    ]
    const cleanups: Array<() => void> = []
    for (const [side, el] of sides) {
      if (!el) continue
      const update = () => {
        const d = Number.isFinite(el.duration) ? el.duration : null
        setElemDur((prev) => (prev[side] === d ? prev : { ...prev, [side]: d }))
      }
      el.addEventListener('loadedmetadata', update)
      el.addEventListener('durationchange', update)
      update() // metadata may already be loaded
      cleanups.push(() => {
        el.removeEventListener('loadedmetadata', update)
        el.removeEventListener('durationchange', update)
      })
    }
    return () => cleanups.forEach((fn) => fn())
  }, [isVideo, urlA, urlB, videoRefA, videoRefB])

  // Per-side comments
  const sideA = useComments(asset.id, left?.id ?? null)
  const sideB = useComments(asset.id, right.id)
  const [panelAOpen, setPanelAOpen] = React.useState(false)
  const [panelBOpen, setPanelBOpen] = React.useState(true)

  // Annotation AUTHORING: at most one pane draws at a time (the Fabric canvas is
  // a module-level singleton — a second mounted AnnotationCanvas disposes the
  // first). `drawingSide` names that pane; the active pane's CommentInput shows
  // the drawing toolbar and an AnnotationCanvas mounts over that pane, in the
  // SAME VideoFrameConstraint / image container the display overlay uses, so the
  // saved drawing aligns with how it later renders. Available side by side
  // only; a wipe (image or video) is display-only, one stage showing two
  // versions, so which version a stroke belongs to would be ambiguous.
  const canAuthor = mode === 'sbs'
  // Per-pane image refs — ImageFrameConstraint measures these so each side's
  // annotations live in that image's frame, not the pane's letterboxed box.
  const imgARef = React.useRef<HTMLImageElement>(null)
  const imgBRef = React.useRef<HTMLImageElement>(null)
  const [drawingSide, setDrawingSide] = React.useState<'a' | 'b' | null>(null)
  const toggleDrawing = React.useCallback(
    (side: 'a' | 'b') => setDrawingSide((prev) => (prev === side ? null : side)),
    [],
  )
  // Drive the shared drawing store from drawingSide (AnnotationCanvas/useDrawing
  // read the store). Resetting pendingAnnotation on every change clears a stale
  // drawing when switching panes or exiting — so it can't attach to the next
  // comment on the other side.
  React.useEffect(() => {
    setIsDrawingMode(drawingSide !== null)
    setPendingAnnotation(null)
  }, [drawingSide, setIsDrawingMode, setPendingAnnotation])
  // Exit authoring when the surface it lived on goes away: playback starts (the
  // frame moves out from under a frame-anchored drawing), the active pane's panel
  // closes, or the image mode flips to wipe (no per-pane canvas there).
  React.useEffect(() => {
    if (!canAuthor) setDrawingSide(null)
    else if (drawingSide === 'a' && !panelAOpen) setDrawingSide(null)
    else if (drawingSide === 'b' && !panelBOpen) setDrawingSide(null)
  }, [canAuthor, drawingSide, panelAOpen, panelBOpen])

  // Per-side annotation DISPLAY. Component-local so it dies with the overlay:
  // never written to the store, whose activeAnnotation the normal view's overlay
  // reads. lastAnnotationSide picks which drawing the single wipe stage shows.
  // (Authoring is separate — see drawingSide above.)
  const [annotationA, setAnnotationA] = React.useState<Record<string, unknown> | null>(null)
  const [annotationB, setAnnotationB] = React.useState<Record<string, unknown> | null>(null)
  const [lastAnnotationSide, setLastAnnotationSide] = React.useState<'a' | 'b' | null>(null)
  const showAnnotationFor = React.useCallback(
    (side: 'a' | 'b', drawing: Record<string, unknown> | null) => {
      if (side === 'a') setAnnotationA(drawing)
      else setAnnotationB(drawing)
      // Showing a drawing claims the wipe stage for this side; clearing one
      // releases it only if this side held it (the other side keeps its claim).
      setLastAnnotationSide((prev) => (drawing ? side : prev === side ? null : prev))
    },
    [],
  )
  // Normal-player parity: starting playback clears the shown drawing — a
  // frame-anchored annotation must not sit over moving video. Every play
  // trigger (scrubber button, space key) funnels through transport.isPlaying.
  React.useEffect(() => {
    if (!transport.isPlaying) return
    setAnnotationA(null)
    setAnnotationB(null)
    setLastAnnotationSide(null)
    setDrawingSide(null)
  }, [transport.isPlaying])
  // Belt-and-braces: enforce exclusive audio directly on the elements every render.
  // React's muted prop updates are unreliable in some browsers (facebook/react#10389),
  // and HLS re-attachment must never resurrect audio on a muted side.
  React.useEffect(() => {
    const a = transport.playerA.videoRef.current
    const b = transport.playerB.videoRef.current
    if (a) a.muted = audioSide !== 'a'
    if (b) b.muted = audioSide !== 'b'
  })

  const markersA: ScrubberMarker[] = sideA.comments
    .filter((c) => c.timecode_start != null && !c.resolved)
    .map((c) => ({
      id: c.id, tc: c.timecode_start as number,
      authorName: c.author?.name ?? c.guest_author?.name ?? 'Unknown',
      avatarUrl: c.author?.avatar_url, avatarColor: c.author?.avatar_color,
      body: c.body, hasAnnotation: Boolean(c.annotation),
    }))
  const markersB: ScrubberMarker[] = sideB.comments
    .filter((c) => c.timecode_start != null && !c.resolved)
    .map((c) => ({
      id: c.id, tc: c.timecode_start as number,
      authorName: c.author?.name ?? c.guest_author?.name ?? 'Unknown',
      avatarUrl: c.author?.avatar_url, avatarColor: c.author?.avatar_color,
      body: c.body, hasAnnotation: Boolean(c.annotation),
    }))

  // Marker click (mirrors progress-bar.tsx's CommentMarker click, adapted to
  // compare's two panes): seek pane-local, pause if playing, focus the comment
  // (drives CommentItem's scrollIntoView/highlight in whichever panel holds
  // it), open that side's panel if closed, and show the comment's drawing in
  // that pane (or clear it for drawing-less comments).
  const handleMarkerClick = React.useCallback(
    (side: 'a' | 'b', marker: ScrubberMarker) => {
      transport.seekTo(marker.tc + (side === 'a' ? timingA.offset : timingB.offset))
      transport.pause()
      setFocusedCommentId(marker.id)
      if (side === 'a') setPanelAOpen(true)
      else setPanelBOpen(true)
      const comment = (side === 'a' ? sideA : sideB).comments.find((c) => c.id === marker.id)
      showAnnotationFor(side, comment?.annotation?.drawing_data ?? null)
    },
    [transport, timingA.offset, timingB.offset, setFocusedCommentId, setPanelAOpen, setPanelBOpen, sideA, sideB, showAnnotationFor],
  )

  // Version switch (either pane): offA/offB were calibrated for the OLD pair —
  // they no longer describe the new one, so drop them rather than silently
  // misapplying a stale sync offset to the new pair (#182). The switched
  // pane's shown drawing is likewise stale — it was frame-anchored to a
  // comment on the OLD version and must not hang over the new one (#181).
  //
  // focusedCommentId is global rather than per-pane, and the comment list and
  // progress bar both highlight from it. Clearing it on any switch would
  // unfocus a comment the reviewer opened on the OTHER pane, which did not
  // change — so only clear it when the drawing being dropped is the focused
  // one, which lastAnnotationSide tells us.
  const handleSwitchLeft = React.useCallback(
    (v: AssetVersion) => {
      writeParams((p) => { p.set('compare', v.id); p.delete('offA'); p.delete('offB'); p.delete('offFor') })
      setAnnotationA(null)
      if (lastAnnotationSide === 'a') {
        setLastAnnotationSide(null)
        setFocusedCommentId(null)
      }
    },
    [writeParams, lastAnnotationSide, setFocusedCommentId],
  )
  const handleSwitchRight = React.useCallback(
    (v: AssetVersion) => {
      // The right pane's version renders from the store (the URL only names it
      // for a reload), its offsets from the URL.
      // The store write is synchronous and router.replace commits later, and a
      // transition cannot batch the two, so for a commit or two the NEW version
      // renders next to the old URL offsets. Those offsets are tagged with the
      // pair they were calibrated for (offFor), so they no longer match the new
      // pair and resolve to 0 in that window; the write below then removes them.
      writeParams((p) => { p.set('right', v.id); p.delete('offA'); p.delete('offB'); p.delete('offFor') })
      setCurrentVersion(v)
      setAnnotationB(null)
      if (lastAnnotationSide === 'b') {
        setLastAnnotationSide(null)
        setFocusedCommentId(null)
      }
    },
    [writeParams, setCurrentVersion, lastAnnotationSide, setFocusedCommentId],
  )

  // Shared zoom/pan for image modes
  const transform = useSharedTransform()

  // Video wipe: divider position (percent of the stage) and the stage the
  // divider is dragged across.
  const [videoSplit, setVideoSplit] = React.useState(50)
  const videoStageRef = React.useRef<HTMLDivElement>(null)
  // Side by side each video renders at its own size when it fits (the HLS
  // rung it is playing). A wipe overlays the two, so both must fill the same
  // box: the stream rungs the panes pick on their own, or two versions of
  // different resolutions, would otherwise overlay at different sizes.
  // VideoFrameConstraint measures either box.
  const videoClass = mode === 'wipe' ? 'h-full w-full object-contain' : 'max-h-full max-w-full'

  // ESC closes; space toggles play (video). Ignore keys typed into comment
  // inputs — same guard idiom as the page's global keydown handler.
  React.useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement) return
      if (e.key === 'Escape') onClose()
      if (e.key === ' ' && isVideo) { e.preventDefault(); transport.toggle() }
      // Left/Right step both versions one frame. Not while a control that
      // uses the arrows itself has focus: the wipe divider (a slider), the
      // version pickers (listboxes), a menu, a dialog or a native select.
      if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight') && isVideo) {
        if (
          e.target instanceof Element &&
          e.target.closest('[role="slider"], [role="listbox"], [role="menu"], [role="dialog"], select')
        ) return
        e.preventDefault()
        transport.stepFrame(e.key === 'ArrowLeft' ? -1 : 1)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, isVideo, transport])

  if (!left) return null

  const badgeA = `v${left.version_number}`
  const badgeB = `v${right.version_number}`

  return (
    <div className="fixed inset-0 z-50 flex flex-col bg-bg-primary">
      {/* Top bar — minimalist chrome only */}
      <div className="flex items-center gap-3 border-b border-border px-4 py-2">
        <div className="shrink-0">
          <CompareVersionSelect
            testId="compare-select-a"
            versions={versions}
            value={left.id}
            excludeId={right.id}
            accentClass="text-sky-400"
            onChange={handleSwitchLeft}
          />
        </div>
        {/* Center: asset title (flex-1 min-w-0 truncates without pushing either
            side's chrome), plus the wipe / side-by-side toggle beside it. */}
        <div className="flex min-w-0 flex-1 items-center justify-center gap-3">
          <span className="min-w-0 flex-1 truncate text-center text-[13px] font-medium text-text-primary" title={asset.name}>
            {asset.name}
          </span>
          <button
            type="button"
            aria-label={mode === 'wipe' ? 'Switch to side-by-side' : 'Switch to wipe'}
            onClick={() => writeParams((p) => p.set('mode', mode === 'wipe' ? 'sbs' : 'wipe'))}
            className="flex shrink-0 items-center gap-1.5 rounded-md border border-border px-2.5 py-1.5 text-[13px] text-text-secondary hover:bg-bg-hover"
          >
            {mode === 'wipe' ? <Columns2 className="h-3.5 w-3.5" /> : <FlipHorizontal2 className="h-3.5 w-3.5" />}
            {mode === 'wipe' ? 'Side-by-side' : 'Wipe'}
          </button>
        </div>
        <div className="flex shrink-0 items-center gap-3">
          <CompareVersionSelect
            testId="compare-select-b"
            versions={versions}
            value={right.id}
            excludeId={left.id}
            accentClass="text-emerald-400"
            onChange={handleSwitchRight}
          />
          <button
            type="button"
            aria-label="Close compare"
            onClick={onClose}
            className="flex h-8 w-8 items-center justify-center rounded-md text-text-tertiary hover:bg-bg-hover hover:text-text-primary"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>

      {/* Stage + side panels */}
      <div className="flex min-h-0 flex-1">
        {/* Left comment panel */}
        <aside className={cn('shrink-0 border-r border-border transition-all', panelAOpen ? 'w-80' : 'w-0 overflow-hidden')}>
          {panelAOpen && (
            <div className="flex h-full flex-col">
              <CompareCommentPanel
                assetId={asset.id}
                versionId={left.id}
                side="a"
                currentUserId={user?.id}
                canModerate={canModerate}
                offset={timingA.offset}
                seekTo={transport.seekTo}
                pause={transport.pause}
                showAnnotation={showAnnotationFor}
              />
              {canComment && (
              <CommentInput
                assetId={asset.id}
                projectId={asset.project_id}
                assetType={asset.asset_type}
                playheadTimeOverride={isVideo ? localTime(transport.t, timingA) : undefined}
                disableAnnotations={!canAuthor}
                annotationActive={drawingSide === 'a'}
                onToggleAnnotation={() => toggleDrawing('a')}
                onPauseVideo={transport.pause}
                onSubmit={async (
                  body: string,
                  // Pane-local already (via playheadTimeOverride); undefined when
                  // the user detaches the timecode toggle — pass straight through.
                  timecodeStart?: number,
                  timecodeEnd?: number,
                  annotationData?: Record<string, unknown>,
                  parentId?: string,
                  visibility?: string,
                  mentionUserIds?: string[],
                ) => {
                  await sideA.createComment(
                    body,
                    timecodeStart,
                    timecodeEnd,
                    annotationData,
                    parentId,
                    visibility,
                    mentionUserIds,
                  )
                }}
              />
              )}
            </div>
          )}
        </aside>

        {/* Panel toggles + stage */}
        <div className="relative flex min-w-0 flex-1 flex-col">
          <button
            type="button"
            aria-label="Toggle left comments"
            onClick={() => setPanelAOpen((p) => !p)}
            className="absolute left-2 top-1/2 z-20 -translate-y-1/2 rounded-md bg-bg-elevated/80 p-1.5 text-sky-400 hover:bg-bg-hover"
          >
            <MessageSquare className="h-4 w-4" />
          </button>
          <button
            type="button"
            aria-label="Toggle right comments"
            onClick={() => setPanelBOpen((p) => !p)}
            className="absolute right-2 top-1/2 z-20 -translate-y-1/2 rounded-md bg-bg-elevated/80 p-1.5 text-emerald-400 hover:bg-bg-hover"
          >
            <MessageSquare className="h-4 w-4" />
          </button>

          {isVideo ? (
            <>
              {/* One tree for both layouts: the two <video> elements must stay
                  the same nodes when the layout flips, because the players and
                  the frame constraints attach to the element they first saw.
                  Side by side, the panes sit next to each other. In a wipe
                  both panes fill the stage, B on top, clipped from the left
                  at the divider, so A shows left of it and B right of it. */}
              <div
                ref={videoStageRef}
                data-testid="video-compare-stage"
                data-mode={mode}
                className={cn('relative flex min-h-0 flex-1', mode === 'wipe' && 'select-none overflow-hidden bg-black')}
              >
                <div
                  data-testid="video-pane-a"
                  className={cn(
                    'flex items-center justify-center bg-black',
                    mode === 'wipe' ? 'absolute inset-0' : 'relative min-w-0 flex-1',
                  )}
                >
                  {/* Exclusive unmute: audioSide names the (at most one) audible side. */}
                  <video ref={transport.playerA.videoRef} className={videoClass} playsInline muted={audioSide !== 'a'} />
                  {/* Drawings are AUTHORED inside VideoFrameConstraint on the
                      normal player (video-frame coordinates, letterbox bars
                      excluded) — render them in the same space. The constraint
                      aspect-fits itself to the rendered video box within
                      video.parentElement = this pane container (relative). */}
                  <VideoFrameConstraint videoRef={transport.playerA.videoRef}>
                    <AnnotationOverlay key={`a-${focusedCommentId ?? 'none'}`} annotation={annotationA} />
                    {drawingSide === 'a' && <AnnotationCanvas />}
                  </VideoFrameConstraint>
                  {errA && <span className="absolute text-[12px] text-text-tertiary">Stream unavailable for {badgeA}</span>}
                </div>
                {mode === 'sbs' && <div className="w-px bg-border" />}
                <div
                  data-testid="video-pane-b"
                  className={cn(
                    'flex items-center justify-center bg-black',
                    mode === 'wipe' ? 'absolute inset-0' : 'relative min-w-0 flex-1',
                  )}
                  style={mode === 'wipe' ? { clipPath: `inset(0 0 0 ${videoSplit}%)` } : undefined}
                >
                  <video ref={transport.playerB.videoRef} className={videoClass} playsInline muted={audioSide !== 'b'} />
                  <VideoFrameConstraint videoRef={transport.playerB.videoRef}>
                    <AnnotationOverlay key={`b-${focusedCommentId ?? 'none'}`} annotation={annotationB} />
                    {drawingSide === 'b' && <AnnotationCanvas />}
                  </VideoFrameConstraint>
                  {errB && <span className="absolute text-[12px] text-text-tertiary">Stream unavailable for {badgeB}</span>}
                </div>
                {mode === 'wipe' && (
                  <WipeDivider split={videoSplit} onSplit={setVideoSplit} stageRef={videoStageRef} badgeA={badgeA} badgeB={badgeB} />
                )}
                {/* Badges and audio toggles sit on the stage, outside the B
                    clip, so a wipe never hides either version's controls. */}
                <div className="absolute left-3 top-3 z-20 flex items-center gap-1.5">
                  <span className="rounded bg-sky-500/90 px-1.5 py-0.5 text-[11px] font-semibold text-white">{badgeA}</span>
                  <button
                    type="button"
                    aria-label={audioSide === 'a' ? `Mute ${badgeA}` : `Unmute ${badgeA}`}
                    onClick={() => setAudioSide((prev) => (prev === 'a' ? 'none' : 'a'))}
                    className="flex h-7 w-7 items-center justify-center rounded bg-black/40 text-white/80 transition-colors hover:text-white"
                  >
                    {audioSide === 'a' ? <Volume2 className="h-4 w-4" /> : <VolumeX className="h-4 w-4" />}
                  </button>
                </div>
                <div className="absolute right-3 top-3 z-20 flex items-center gap-1.5">
                  <button
                    type="button"
                    aria-label={audioSide === 'b' ? `Mute ${badgeB}` : `Unmute ${badgeB}`}
                    onClick={() => setAudioSide((prev) => (prev === 'b' ? 'none' : 'b'))}
                    className="flex h-7 w-7 items-center justify-center rounded bg-black/40 text-white/80 transition-colors hover:text-white"
                  >
                    {audioSide === 'b' ? <Volume2 className="h-4 w-4" /> : <VolumeX className="h-4 w-4" />}
                  </button>
                  <span className="rounded bg-emerald-500/90 px-1.5 py-0.5 text-[11px] font-semibold text-white">{badgeB}</span>
                </div>
              </div>
              <CompareScrubber
                t={transport.t}
                total={transport.total}
                isPlaying={transport.isPlaying}
                fps={fps}
                onToggle={transport.toggle}
                onSeek={transport.seekTo}
                onStepFrame={(dir) => transport.stepFrame(dir)}
                markersA={markersA}
                markersB={markersB}
                timingA={timingA}
                timingB={timingB}
                onMarkerClick={handleMarkerClick}
                labelA={badgeA}
                labelB={badgeB}
                onOffsetChange={(side, value) =>
                  // Write both sides with the pair tag: the untouched side may
                  // still be a stale value from another pair, which the tag
                  // would otherwise make valid again.
                  writeParams((p) => {
                    p.set('offA', String(side === 'a' ? value : offA))
                    p.set('offB', String(side === 'b' ? value : offB))
                    p.set('offFor', pairKey)
                  })
                }
                onResetOffsets={() =>
                  writeParams((p) => { p.delete('offA'); p.delete('offB'); p.delete('offFor') })
                }
              />
            </>
          ) : mode === 'wipe' ? (
            urlA && urlB ? (
              <WipeViewer
                urlA={urlA}
                urlB={urlB}
                badgeA={badgeA}
                badgeB={badgeB}
                transform={transform}
                overlaySide={lastAnnotationSide}
                overlay={
                  // Most recently activated side's drawing. WipeViewer clips it
                  // (via overlaySide) to that version's visible half — a v1 marker
                  // shows only left of the divider, a v2 marker only right — so it
                  // never bleeds onto the other version.
                  <AnnotationOverlay
                    key={`${lastAnnotationSide ?? 'none'}-${focusedCommentId ?? 'none'}`}
                    annotation={lastAnnotationSide === 'a' ? annotationA : lastAnnotationSide === 'b' ? annotationB : null}
                  />
                }
              />
            ) : (
              // A wipe needs both pictures. While either stream is loading or
              // after one fails, fall back to side-by-side style panes: both
              // badges, whichever picture did load, and which stream is
              // unavailable, instead of an empty black stage.
              <div data-testid="wipe-fallback" className="relative flex min-h-0 flex-1 items-stretch overflow-hidden bg-black">
                <div className="relative flex min-w-0 flex-1 items-center justify-center">
                  <span className="absolute left-3 top-3 z-10 rounded bg-sky-500/90 px-1.5 py-0.5 text-[11px] font-semibold text-white">{badgeA}</span>
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  {urlA && <img src={urlA} alt={badgeA} className="max-h-full max-w-full object-contain" draggable={false} />}
                  {errA && <span className="absolute text-[12px] text-text-tertiary">Stream unavailable for {badgeA}</span>}
                </div>
                <div className="w-px bg-border" />
                <div className="relative flex min-w-0 flex-1 items-center justify-center">
                  <span className="absolute right-3 top-3 z-10 rounded bg-emerald-500/90 px-1.5 py-0.5 text-[11px] font-semibold text-white">{badgeB}</span>
                  {/* eslint-disable-next-line @next/next/no-img-element */}
                  {urlB && <img src={urlB} alt={badgeB} className="max-h-full max-w-full object-contain" draggable={false} />}
                  {errB && <span className="absolute text-[12px] text-text-tertiary">Stream unavailable for {badgeB}</span>}
                </div>
              </div>
            )
          ) : (
            <div
              className="relative flex min-h-0 flex-1 items-stretch overflow-hidden bg-black"
              onWheel={(e) => transform.onWheel(e)}
              onPointerDown={transform.onPointerDown}
              onDoubleClick={transform.reset}
            >
              <div className="relative flex min-w-0 flex-1 items-center justify-center">
                <span className="absolute left-3 top-3 z-10 rounded bg-sky-500/90 px-1.5 py-0.5 text-[11px] font-semibold text-white">{badgeA}</span>
                {urlA && (
                  // Transform lives on a DEFINITE-size (h-full w-full — never
                  // max-*, whose content-sized box breaks the img's percentage
                  // caps) wrapper so the annotation overlay zooms/pans with
                  // the image — mirrors ImageViewer's inside-the-transform
                  // placement. At scale 1 the img letterboxes in the same
                  // available box as before.
                  <div className="relative flex h-full w-full items-center justify-center" style={transform.styleFor()}>
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img ref={imgARef} src={urlA} alt={badgeA} className="max-h-full max-w-full object-contain" draggable={false} />
                    {/* Image-frame space, not pane space — the two panes letterbox
                        differently whenever the versions differ in aspect ratio. */}
                    <ImageFrameConstraint imgRef={imgARef}>
                      <AnnotationOverlay key={`a-${focusedCommentId ?? 'none'}`} annotation={annotationA} />
                      {drawingSide === 'a' && <AnnotationCanvas />}
                    </ImageFrameConstraint>
                  </div>
                )}
                {errA && <span className="absolute text-[12px] text-text-tertiary">Stream unavailable for {badgeA}</span>}
              </div>
              <div className="w-px bg-border" />
              <div className="relative flex min-w-0 flex-1 items-center justify-center">
                <span className="absolute right-3 top-3 z-10 rounded bg-emerald-500/90 px-1.5 py-0.5 text-[11px] font-semibold text-white">{badgeB}</span>
                {urlB && (
                  <div className="relative flex h-full w-full items-center justify-center" style={transform.styleFor()}>
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img ref={imgBRef} src={urlB} alt={badgeB} className="max-h-full max-w-full object-contain" draggable={false} />
                    <ImageFrameConstraint imgRef={imgBRef}>
                      <AnnotationOverlay key={`b-${focusedCommentId ?? 'none'}`} annotation={annotationB} />
                      {drawingSide === 'b' && <AnnotationCanvas />}
                    </ImageFrameConstraint>
                  </div>
                )}
                {errB && <span className="absolute text-[12px] text-text-tertiary">Stream unavailable for {badgeB}</span>}
              </div>
            </div>
          )}
        </div>

        {/* Right comment panel */}
        <aside className={cn('shrink-0 border-l border-border transition-all', panelBOpen ? 'w-80' : 'w-0 overflow-hidden')}>
          {panelBOpen && (
            <div className="flex h-full flex-col">
              <CompareCommentPanel
                assetId={asset.id}
                versionId={right.id}
                side="b"
                currentUserId={user?.id}
                canModerate={canModerate}
                offset={timingB.offset}
                seekTo={transport.seekTo}
                pause={transport.pause}
                showAnnotation={showAnnotationFor}
              />
              {canComment && (
              <CommentInput
                assetId={asset.id}
                projectId={asset.project_id}
                assetType={asset.asset_type}
                playheadTimeOverride={isVideo ? localTime(transport.t, timingB) : undefined}
                disableAnnotations={!canAuthor}
                annotationActive={drawingSide === 'b'}
                onToggleAnnotation={() => toggleDrawing('b')}
                onPauseVideo={transport.pause}
                onSubmit={async (
                  body: string,
                  // Pane-local already (via playheadTimeOverride); undefined when
                  // the user detaches the timecode toggle — pass straight through.
                  timecodeStart?: number,
                  timecodeEnd?: number,
                  annotationData?: Record<string, unknown>,
                  parentId?: string,
                  visibility?: string,
                  mentionUserIds?: string[],
                ) => {
                  await sideB.createComment(
                    body,
                    timecodeStart,
                    timecodeEnd,
                    annotationData,
                    parentId,
                    visibility,
                    mentionUserIds,
                  )
                }}
              />
              )}
            </div>
          )}
        </aside>
      </div>
    </div>
  )
}
