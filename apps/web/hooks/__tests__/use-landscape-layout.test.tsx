import { describe, it, expect, beforeAll, afterAll, afterEach, vi } from 'vitest'
import { render, screen, act } from '@testing-library/react'
import { useLandscapeLayout } from '../use-landscape-layout'

/**
 * Chrome on iOS shrinks the layout viewport when the keyboard opens, so a
 * portrait phone can briefly match `(orientation: landscape)` with a text field
 * focused. The width does not change in that case, and the hook must keep its
 * answer. A real rotation changes the width, and must still apply.
 *
 * useMediaQuery caches one MediaQueryList per query for the whole module, so the
 * matchMedia stub is installed once and its state is changed in place.
 */

const LANDSCAPE = '(orientation: landscape)'
const state: Record<string, boolean> = { [LANDSCAPE]: false }
const listeners = new Set<(e: { matches: boolean }) => void>()
const originalWidth = window.innerWidth

beforeAll(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({
    get matches() {
      return !!state[query]
    },
    media: query,
    onchange: null,
    addEventListener: (_: string, fn: (e: { matches: boolean }) => void) => listeners.add(fn),
    removeEventListener: (_: string, fn: (e: { matches: boolean }) => void) => listeners.delete(fn),
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  }))
})

afterAll(() => {
  vi.unstubAllGlobals()
})

afterEach(() => {
  state[LANDSCAPE] = false
  window.innerWidth = originalWidth
})

/**
 * Sets the width and the orientation together, then notifies the listeners and
 * fires a window resize, as a browser does on rotation and on keyboard changes.
 */
function viewport(width: number, landscape: boolean) {
  window.innerWidth = width
  state[LANDSCAPE] = landscape
  act(() => {
    listeners.forEach((fn) => fn({ matches: landscape }))
    window.dispatchEvent(new Event('resize'))
  })
}

function Probe() {
  const landscape = useLandscapeLayout()
  return (
    <>
      <span data-testid="result">{String(landscape)}</span>
      <textarea aria-label="comment" />
    </>
  )
}

describe('useLandscapeLayout', () => {
  it('ignores a landscape flip with a text field focused and the width unchanged (keyboard opening)', () => {
    window.innerWidth = 393
    render(<Probe />)
    act(() => screen.getByLabelText('comment').focus())

    viewport(393, true)

    expect(screen.getByTestId('result').textContent).toBe('false')
  })

  it('follows a real rotation made while a text field is focused (width changes)', () => {
    window.innerWidth = 393
    render(<Probe />)
    act(() => screen.getByLabelText('comment').focus())

    viewport(852, true)

    expect(screen.getByTestId('result').textContent).toBe('true')
  })

  it('follows a rotation made while typing after an ignored keyboard flip (landscape already matched)', () => {
    window.innerWidth = 393
    render(<Probe />)
    act(() => screen.getByLabelText('comment').focus())

    viewport(393, true) // keyboard opens: ignored
    expect(screen.getByTestId('result').textContent).toBe('false')

    viewport(852, true) // real rotation while still typing: raw stays true

    expect(screen.getByTestId('result').textContent).toBe('true')
  })

  it('re-checks on a media-query change alone, with no resize event', () => {
    window.innerWidth = 393
    render(<Probe />)

    // A rotation that notifies the media query and fires no resize. Only the
    // re-run of the effect on the new query value can apply it.
    window.innerWidth = 852
    state[LANDSCAPE] = true
    act(() => listeners.forEach((fn) => fn({ matches: true })))

    expect(screen.getByTestId('result').textContent).toBe('true')
  })

  it('follows a landscape flip when no text field is focused', () => {
    window.innerWidth = 393
    render(<Probe />)

    viewport(393, true)

    expect(screen.getByTestId('result').textContent).toBe('true')
  })
})
