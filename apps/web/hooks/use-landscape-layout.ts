'use client'

import { useLayoutEffect, useRef, useState } from 'react'
import { useMediaQuery } from '@/hooks/use-media-query'

const LANDSCAPE = '(orientation: landscape)'

// Input types that never raise the on-screen keyboard.
const NO_KEYBOARD = new Set([
  'button', 'checkbox', 'color', 'file', 'hidden', 'image',
  'radio', 'range', 'reset', 'submit',
])

function isTextEntryFocused(): boolean {
  if (typeof document === 'undefined') return false
  const el = document.activeElement
  if (!el) return false
  if (el instanceof HTMLTextAreaElement) return true
  if (el instanceof HTMLInputElement) return !NO_KEYBOARD.has(el.type)
  return el instanceof HTMLElement && el.isContentEditable
}

/**
 * `(orientation: landscape)`, except that a flip made while a text field has
 * focus and the viewport width is unchanged is ignored. Chrome on iOS shrinks
 * the layout viewport when the keyboard opens, so a portrait phone can briefly
 * match `landscape`; a real rotation changes the width, so it still applies.
 * Without this, the comment sheet unmounts with its focused textarea and the
 * keyboard closes.
 *
 * Limits of the width test:
 * - A held flip is re-checked on the next resize or orientation change, not
 *   on blur. Leaving the field does not re-run the check, so a held flip keeps
 *   its old answer until one of those happens.
 * - The width compared is the one from the previous check. A rotation whose
 *   first resize reports the final width while still portrait (852x852, then
 *   852x393) changes no width at the flip, so it is held too.
 */
export function useLandscapeLayout(): boolean {
  // The media query drives the re-check when it changes. The check itself
  // reads the live query and width, so it never acts on a stale render.
  const raw = useMediaQuery(LANDSCAPE)
  const [stable, setStable] = useState(raw)
  // Width at the previous check. Updated on every check, so a later flip is
  // compared against the width the page actually had.
  const widthRef = useRef<number | null>(null)

  // Layout effect, so the corrected layout commits before the browser paints.
  // The resize listener sets state only when the answer changes, so resizes
  // that change nothing do not re-render the screen.
  useLayoutEffect(() => {
    const settle = () => {
      const width = window.innerWidth
      const previousWidth = widthRef.current
      widthRef.current = width
      const landscape = window.matchMedia(LANDSCAPE).matches
      if (landscape === stable) return
      const widthChanged = previousWidth !== null && width !== previousWidth
      if (!widthChanged && isTextEntryFocused()) return
      setStable(landscape)
    }
    settle()
    window.addEventListener('resize', settle)
    return () => window.removeEventListener('resize', settle)
  }, [raw, stable])

  return stable
}
