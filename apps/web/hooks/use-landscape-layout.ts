'use client'

import { useEffect, useRef, useState } from 'react'
import { useMediaQuery } from '@/hooks/use-media-query'

const LANDSCAPE = '(orientation: landscape)'

function isTextEntryFocused(): boolean {
  if (typeof document === 'undefined') return false
  const el = document.activeElement
  if (!el) return false
  if (el instanceof HTMLTextAreaElement) return true
  if (el instanceof HTMLInputElement) return true
  return el instanceof HTMLElement && el.isContentEditable
}

/**
 * `(orientation: landscape)`, except that a flip made while a text field has
 * focus and the viewport width is unchanged is ignored. Chrome on iOS shrinks
 * the layout viewport when the keyboard opens, so a portrait phone can briefly
 * match `landscape`; a real rotation always changes the width, so it still
 * applies. Without this, the comment sheet unmounts with its focused textarea
 * and the keyboard closes.
 */
export function useLandscapeLayout(): boolean {
  const raw = useMediaQuery(LANDSCAPE)
  const [stable, setStable] = useState(raw)
  // Bumped on every resize, so the check below runs again when the width
  // changes even though `raw` stays the same. Otherwise a real rotation made
  // while an ignored keyboard flip is still in effect would never apply.
  const [resizes, setResizes] = useState(0)
  // The width at the previous check, so a flip is compared against the width
  // the page actually had before it.
  const widthRef = useRef<number | null>(null)

  useEffect(() => {
    const onResize = () => setResizes((n) => n + 1)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  useEffect(() => {
    const width = typeof window === 'undefined' ? 0 : window.innerWidth
    const previousWidth = widthRef.current
    widthRef.current = width
    if (raw === stable) return
    const widthChanged = previousWidth !== null && width !== previousWidth
    if (!widthChanged && isTextEntryFocused()) return
    setStable(raw)
  }, [raw, stable, resizes])

  return stable
}
