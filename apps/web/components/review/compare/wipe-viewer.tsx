'use client'

import * as React from 'react'
import { ImageFrameConstraint } from '@/components/review/image-frame-constraint'

interface WipeViewerProps {
  urlA: string
  urlB: string
  badgeA: string
  badgeB: string
  transform: {
    styleFor(): React.CSSProperties
    onWheel(e: { deltaY: number; preventDefault(): void }): void
    onPointerDown(e: React.PointerEvent): void
    reset(): void
  }
  /**
   * Extra stage layer rendered ABOVE both image layers, inside the shared
   * transform (annotation display). It is CLIPPED in screen space to the region
   * where its owning version is visible — side A left of the divider, side B
   * right (matching the B-image clip) — so a version's annotation never bleeds
   * onto the other version's half. `overlaySide` names that owning version.
   */
  overlay?: React.ReactNode
  overlaySide?: 'a' | 'b' | null
}

/**
 * Image wipe stage: A underneath, B on top clipped from the left by the divider.
 * The clip lives in SCREEN space (outside the shared transform) so the divider
 * line always matches the visible split, regardless of zoom/pan.
 */
export function WipeViewer({ urlA, urlB, badgeA, badgeB, transform, overlay, overlaySide }: WipeViewerProps) {
  const [split, setSplit] = React.useState(50)
  const stageRef = React.useRef<HTMLDivElement>(null)
  // Annotations are authored in image-frame space, so display has to measure the
  // owning version's <img> — the two versions can letterbox differently.
  const imgARef = React.useRef<HTMLImageElement>(null)
  const imgBRef = React.useRef<HTMLImageElement>(null)

  return (
    <div
      ref={stageRef}
      data-testid="wipe-stage"
      className="relative h-full w-full overflow-hidden bg-black select-none"
      onWheel={(e) => transform.onWheel(e)}
      onPointerDown={transform.onPointerDown}
      onDoubleClick={transform.reset}
    >
      {/* Side A (left of divider) */}
      <div className="absolute inset-0 flex items-center justify-center" style={transform.styleFor()}>
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img ref={imgARef} src={urlA} alt={badgeA} className="max-h-full max-w-full object-contain" draggable={false} />
      </div>
      {/* Side B on top, revealed right of the divider */}
      <div className="absolute inset-0" style={{ clipPath: `inset(0 0 0 ${split}%)` }}>
        <div className="absolute inset-0 flex items-center justify-center" style={transform.styleFor()}>
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img ref={imgBRef} src={urlB} alt={badgeB} className="max-h-full max-w-full object-contain" draggable={false} />
        </div>
      </div>
      {/* Overlay layer — above both images. The clip lives in SCREEN space
          (outside the transform, like the B image's) so the annotation is shown
          only over its owning version's half: side A left of the divider, side B
          right. The transform is applied on the inner layer so the drawing still
          zooms/pans with the images. */}
      {overlay && (
        <div
          data-testid="wipe-overlay-clip"
          className="pointer-events-none absolute inset-0"
          style={
            overlaySide === 'a'
              ? { clipPath: `inset(0 ${100 - split}% 0 0)` }
              : overlaySide === 'b'
                ? { clipPath: `inset(0 0 0 ${split}%)` }
                : undefined
          }
        >
          <div className="absolute inset-0" style={transform.styleFor()}>
            {/* Keyed by side so switching owner remounts the constraint against
                that version's <img> instead of holding the previous one's box.
                Both images share this layer's coordinate space (every layer here
                is `absolute inset-0` of the stage), so the offsets line up. */}
            <ImageFrameConstraint
              key={overlaySide ?? 'a'}
              imgRef={overlaySide === 'b' ? imgBRef : imgARef}
            >
              {overlay}
            </ImageFrameConstraint>
          </div>
        </div>
      )}
      <WipeDivider split={split} onSplit={setSplit} stageRef={stageRef} badgeA={badgeA} badgeB={badgeB} />
      {/* Corner version badges */}
      <span className="absolute left-3 top-3 z-10 rounded bg-sky-500/90 px-1.5 py-0.5 text-[11px] font-semibold text-white">{badgeA}</span>
      <span className="absolute right-3 top-3 z-10 rounded bg-emerald-500/90 px-1.5 py-0.5 text-[11px] font-semibold text-white">{badgeB}</span>
    </div>
  )
}

interface WipeDividerProps {
  /** Divider position, 0 to 100 percent of the stage width. */
  split: number
  onSplit(split: number): void
  /** The stage the divider is dragged across. */
  stageRef: React.RefObject<HTMLDivElement | null>
  badgeA: string
  badgeB: string
}

/**
 * The draggable wipe divider, shared by the image and the video wipe. A
 * keyboard slider too (arrows, Shift+arrows, PageUp/PageDown, Home/End).
 */
export function WipeDivider({ split, onSplit, stageRef, badgeA, badgeB }: WipeDividerProps) {
  const dividerCleanup = React.useRef<(() => void) | null>(null)
  React.useEffect(() => () => dividerCleanup.current?.(), [])

  const onDividerDown = (e: React.PointerEvent) => {
    e.stopPropagation()
    const move = (ev: PointerEvent) => {
      const rect = stageRef.current?.getBoundingClientRect()
      if (!rect || rect.width === 0) return
      onSplit(Math.min(Math.max(((ev.clientX - rect.left) / rect.width) * 100, 0), 100))
    }
    const up = () => {
      dividerCleanup.current = null
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', up)
    }
    dividerCleanup.current = up
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', up)
  }

  // WAI-ARIA slider keys: arrows step 1%, Shift+arrow and PageUp/PageDown 10%,
  // Home/End jump to either edge.
  const onDividerKeyDown = (e: React.KeyboardEvent) => {
    const big = e.shiftKey ? 10 : 1
    const next =
      e.key === 'ArrowLeft' || e.key === 'ArrowDown' ? split - big
        : e.key === 'ArrowRight' || e.key === 'ArrowUp' ? split + big
          : e.key === 'PageDown' ? split - 10
            : e.key === 'PageUp' ? split + 10
              : e.key === 'Home' ? 0
                : e.key === 'End' ? 100
                  : null
    if (next === null) return
    e.preventDefault()
    onSplit(Math.min(Math.max(Math.round(next), 0), 100))
  }

  return (
    // A double-click here is a grab, not a request to reset the zoom, so it
    // stops short of the stage's handler.
    <div
      data-testid="wipe-divider"
      data-split={String(Math.round(split))}
      role="slider"
      tabIndex={0}
      aria-label={`Wipe divider between ${badgeA} and ${badgeB}`}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(split)}
      aria-valuetext={`${badgeA} ${Math.round(split)}%, ${badgeB} ${100 - Math.round(split)}%`}
      onPointerDown={onDividerDown}
      onKeyDown={onDividerKeyDown}
      onDoubleClick={(e) => e.stopPropagation()}
      className="group absolute top-0 bottom-0 z-10 w-4 -translate-x-1/2 cursor-col-resize focus-visible:outline-none"
      style={{ left: `${split}%` }}
    >
      <div className="mx-auto h-full w-0.5 bg-white/90" />
      <div className="absolute top-1/2 left-1/2 -translate-x-1/2 -translate-y-1/2 rounded-full bg-white p-1.5 shadow-lg group-focus-visible:ring-2 group-focus-visible:ring-accent group-focus-visible:ring-offset-2 group-focus-visible:ring-offset-black">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="black" strokeWidth="2">
          <path d="m9 7-5 5 5 5M15 7l5 5-5 5" />
        </svg>
      </div>
    </div>
  )
}
