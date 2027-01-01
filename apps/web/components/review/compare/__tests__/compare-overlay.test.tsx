import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { stubGeometry, restoreGeometry } from '@/test/geometry'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useReviewStore } from '@/stores/review-store'

const replace = vi.fn()
// Configurable per test (image tests flip mode / provide stream urls).
let searchParamsString = 'compare=v-1'
// Subscribers to searchParamsString, so a deferred router.replace can re-render
// the overlay the way a real navigation commit does (see the race test below).
const searchParamsListeners = new Set<() => void>()
vi.mock('next/navigation', async () => {
  const React = await import('react')
  return {
    useRouter: () => ({ replace, push: vi.fn() }),
    usePathname: () => '/projects/p1/assets/a1',
    useSearchParams: () => {
      const s = React.useSyncExternalStore(
        (cb) => { searchParamsListeners.add(cb); return () => { searchParamsListeners.delete(cb) } },
        () => searchParamsString,
      )
      return new URLSearchParams(s)
    },
  }
})

// Per-side capture: record which version's hook instance received each create.
const createComment = vi.fn().mockResolvedValue({})
const createCommentCalls: Array<{ versionId: string | null; args: unknown[] }> = []
// Per-side comments fixture keyed by versionId — lets a single test give one
// side (and only that side) markers/comments without touching the other side.
const commentsByVersion: Record<string, unknown[]> = {}
vi.mock('@/hooks/use-comments', () => ({
  useComments: (_assetId: string, versionId: string | null) => ({
    comments: (versionId && commentsByVersion[versionId]) || [],
    isLoading: false,
    createComment: (...args: unknown[]) => {
      createCommentCalls.push({ versionId, args })
      return createComment(...args)
    },
    resolveComment: vi.fn(), deleteComment: vi.fn(),
    addReaction: vi.fn(), removeReaction: vi.fn(),
  }),
}))
let streamUrl: string | null = null
// When set, every version gets its own url (`stream:<versionId>`), so a test can
// tell which version the right pane is showing from the transport's arguments.
let streamPerVersion = false
// Versions whose stream request fails: no url, error set (useStreamUrl's catch).
const streamFailsFor = new Set<string>()
vi.mock('@/hooks/use-stream-url', () => ({
  useStreamUrl: (_assetId: string, versionId: string | null) =>
    versionId && streamFailsFor.has(versionId)
      ? { url: null, error: true }
      : { url: streamPerVersion ? `stream:${versionId}` : streamUrl, error: false },
}))
// AnnotationOverlay lazy-imports fabric inside a rAF; stub the exact API
// surface it touches (new Canvas(el, opts) → setDimensions → loadFromJSON
// (awaited) → getObjects → renderAll → dispose) so no real canvas is needed.
vi.mock('fabric', () => ({
  Canvas: class {
    setDimensions() {}
    async loadFromJSON() { return this }
    getObjects() { return [] }
    renderAll() {}
    dispose() {}
  },
}))
// CommentInput calls useReview() unconditionally; the overlay mounts it on render
// (right comment panel defaults open), so provide the minimal context shape it uses.
vi.mock('@/components/review/review-provider', () => ({
  useReview: () => ({ pauseVideo: vi.fn(), registerPauseHandler: vi.fn() }),
}))
// Authoring mounts a real AnnotationCanvas (Fabric) over the active pane; the
// fabric stub above lacks the drawing API (PencilBrush/.on), so swap the canvas
// for a sentinel — these tests assert the WIRING (which pane, one-at-a-time),
// not Fabric drawing behavior.
vi.mock('@/components/review/annotation-canvas', () => ({
  AnnotationCanvas: () => <div data-testid="annotation-canvas" />,
}))
vi.mock('@/hooks/use-video-player', () => ({
  useVideoPlayer: () => ({
    videoRef: { current: null }, state: { duration: 60 },
    controls: { play: vi.fn(), pause: vi.fn(), seek: vi.fn() },
  }),
}))
// Stable fn references (module-level, not recreated per render) so marker-click
// tests can assert on calls; transportIsPlaying is read at render time.
const transportSeekTo = vi.fn()
const transportToggle = vi.fn()
const transportPause = vi.fn()
const transportSetIsPlaying = vi.fn()
const transportStepFrame = vi.fn()
let transportIsPlaying = false
// Pin the transport clock so pane-local timecodes are deterministic (t = 12.5s).
const transportCalls: Array<{
  urlA: string | null; urlB: string | null
  timingA: { offset: number }; timingB: { offset: number }
  fps?: number | null
}> = []
vi.mock('../use-synced-transport', () => ({
  useSyncedTransport: (args: (typeof transportCalls)[number]) => (transportCalls.push(args), {
    playerA: { videoRef: { current: null } },
    playerB: { videoRef: { current: null } },
    t: 12.5, total: 60, isPlaying: transportIsPlaying,
    toggle: transportToggle, pause: transportPause, seekTo: transportSeekTo, setIsPlaying: transportSetIsPlaying,
    stepFrame: transportStepFrame,
  }),
}))

import { CompareOverlay } from '../compare-overlay'

function makeVersion(n: number, status = 'ready') {
  return {
    id: `v-${n}`, asset_id: 'a1', version_number: n, processing_status: status,
    created_at: new Date().toISOString(), files: [{ fps: 25, duration_seconds: 60 }],
  } as never
}

/**
 * jsdom does no layout, so an <img> reports 0 for every geometry property.
 * Describe a laid-out image on the prototypes; ImageFrameConstraint's own
 * effect then reads it for real. Restored in afterEach.
 */

function makeComment(id: string, versionId: string, over: Record<string, unknown> = {}) {
  return {
    id, asset_id: 'a1', version_id: versionId, parent_id: null,
    author_id: 'u1', guest_author_id: null,
    timecode_start: 5, timecode_end: null,
    body: 'Fix the color grade', resolved: false, visibility: 'all',
    created_at: new Date().toISOString(), updated_at: new Date().toISOString(), deleted_at: null,
    author: { id: 'u1', name: 'Alice', avatar_url: null }, guest_author: null,
    replies: [], annotation: null, reactions: [],
    ...over,
  } as never
}

const asset = { id: 'a1', name: 'Demo', asset_type: 'image' } as never
const videoAsset = { id: 'a1', name: 'Demo', asset_type: 'video' } as never

beforeEach(() => {
  useReviewStore.getState().reset()
  replace.mockClear()
  createComment.mockClear()
  createCommentCalls.length = 0
  for (const k of Object.keys(commentsByVersion)) delete commentsByVersion[k]
  transportSeekTo.mockClear()
  transportToggle.mockClear()
  transportPause.mockClear()
  transportSetIsPlaying.mockClear()
  transportStepFrame.mockClear()
  transportIsPlaying = false
  replace.mockReset()
  transportCalls.length = 0
  searchParamsString = 'compare=v-1'
  streamUrl = null
  streamPerVersion = false
  streamFailsFor.clear()
  // jsdom does not implement scrollIntoView; CommentItem calls it when it
  // becomes focused (marker click → setFocusedCommentId). Unrelated to the
  // marker-click contract under test (see comment-overrides.test.tsx).
  Element.prototype.scrollIntoView = vi.fn()
  // jsdom does not implement ResizeObserver; VideoFrameConstraint (which
  // positions each video pane's AnnotationOverlay over the rendered video
  // box) observes the pane container for aspect-fit recalculation.
  vi.stubGlobal('ResizeObserver', class {
    observe() {}
    unobserve() {}
    disconnect() {}
  })
})

afterEach(() => {
  restoreGeometry()
})

describe('CompareOverlay', () => {
  it('renders exactly the minimalist chrome: two selects, mode toggle (image), close', () => {
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    expect(screen.getByTestId('compare-select-a')).toBeInTheDocument()
    expect(screen.getByTestId('compare-select-b')).toBeInTheDocument()
    expect(screen.getByLabelText('Close compare')).toBeInTheDocument()
    expect(screen.getByLabelText(/wipe|side-by-side/i)).toBeInTheDocument()
  })

  it('shows the asset name, centered in the top bar', () => {
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    expect(screen.getByText('Demo')).toBeInTheDocument()
  })

  it('ESC closes', () => {
    const onClose = vi.fn()
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={onClose} />,
    )
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(onClose).toHaveBeenCalled()
  })

  it('ignores hotkeys while typing in a comment input', () => {
    const onClose = vi.fn()
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={onClose} />,
    )
    // Right comment panel is open by default — type into its CommentInput textarea.
    const textarea = screen.getByPlaceholderText('Leave your comment...')
    fireEvent.keyDown(textarea, { key: 'Escape' })
    fireEvent.keyDown(textarea, { key: ' ' })
    expect(onClose).not.toHaveBeenCalled()
  })

  it('hides the comment composer for view-only users (canComment=false)', () => {
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} canComment={false} />,
    )
    // Panels still render (comments are readable), but neither side's composer does.
    expect(screen.queryByPlaceholderText('Leave your comment...')).not.toBeInTheDocument()
  })

  it('offers the comment menu on another author\'s comment in both panes only with canModerate (#492)', () => {
    commentsByVersion['v-1'] = [makeComment('c1', 'v-1', { body: 'Left pane note' })]
    commentsByVersion['v-3'] = [makeComment('c3', 'v-3', { body: 'Right pane note' })]
    const props = { asset: videoAsset, versions: [makeVersion(1), makeVersion(3)], rightVersion: makeVersion(3), onClose: vi.fn() }
    const openBoth = () => {
      // The right panel starts open; the left one starts closed.
      fireEvent.click(screen.getByRole('button', { name: 'Toggle left comments' }))
      expect(screen.getByText('Left pane note')).toBeInTheDocument()
      expect(screen.getByText('Right pane note')).toBeInTheDocument()
    }

    const { unmount } = render(<CompareOverlay {...props} />)
    openBoth()
    expect(screen.queryAllByRole('button', { name: 'Comment actions' })).toHaveLength(0)
    unmount()

    render(<CompareOverlay {...props} canModerate />)
    openBoth()
    const menus = screen.getAllByRole('button', { name: 'Comment actions' })
    expect(menus).toHaveLength(2)
    for (const menu of menus) {
      fireEvent.click(menu)
      expect(screen.getByRole('button', { name: 'Delete' })).toBeInTheDocument()
      fireEvent.click(menu)
    }
  })

  it('keeps the Public / Internal toggle in the team composer', () => {
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    // Only share pages hide it; compare is a signed-in project view.
    expect(screen.getByRole('button', { name: 'Public' })).toBeInTheDocument()
  })
})

describe('CompareOverlay per-side comment submission', () => {
  it('right panel submits with the pane-local timecode', async () => {
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    const textarea = screen.getByPlaceholderText('Leave your comment...')
    fireEvent.change(textarea, { target: { value: 'right side note' } })
    fireEvent.keyDown(textarea, { key: 'Enter' })
    await waitFor(() => expect(textarea).toHaveValue(''))
    expect(createCommentCalls).toHaveLength(1)
    expect(createCommentCalls[0].versionId).toBe('v-3')
    expect(createCommentCalls[0].args[0]).toBe('right side note')
    // localTime(t=12.5, { offset: 0, duration: 60 }) = 12.5
    expect(createCommentCalls[0].args[1]).toBeCloseTo(12.5)
  })

  it('omits the timecode when the toggle is detached', async () => {
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    fireEvent.click(screen.getByTitle('Detach timecode'))
    const textarea = screen.getByPlaceholderText('Leave your comment...')
    fireEvent.change(textarea, { target: { value: 'detached note' } })
    fireEvent.keyDown(textarea, { key: 'Enter' })
    await waitFor(() => expect(textarea).toHaveValue(''))
    expect(createCommentCalls).toHaveLength(1)
    expect(createCommentCalls[0].args[1]).toBeUndefined()
  })

  it('left panel submits against the left version', async () => {
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    fireEvent.click(screen.getByLabelText('Toggle left comments'))
    // Both panels open — DOM order puts the left panel's textarea first.
    const textareas = screen.getAllByPlaceholderText('Leave your comment...')
    fireEvent.change(textareas[0], { target: { value: 'left side note' } })
    fireEvent.keyDown(textareas[0], { key: 'Enter' })
    await waitFor(() => expect(textareas[0]).toHaveValue(''))
    expect(createCommentCalls).toHaveLength(1)
    expect(createCommentCalls[0].versionId).toBe('v-1')
    expect(createCommentCalls[0].args[0]).toBe('left side note')
  })
})

describe('CompareOverlay per-side audio toggle', () => {
  it('defaults to B audible / A muted, and exclusive-unmutes on click (A→B mutes, B unmute, mute-audible→both muted)', () => {
    const { container } = render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    // badgeA = v1 (left, id v-1 per the mocked ?compare=v-1 param), badgeB = v3 (rightVersion = makeVersion(3))
    const videos = container.querySelectorAll('video')
    expect(videos).toHaveLength(2)
    const [videoA, videoB] = Array.from(videos) as HTMLVideoElement[]

    // Default: B carries audio.
    expect(videoA.muted).toBe(true)
    expect(videoB.muted).toBe(false)
    expect(screen.getByLabelText('Unmute v1')).toBeInTheDocument()
    expect(screen.getByLabelText('Mute v3')).toBeInTheDocument()

    // Click the muted side (A) — unmutes A AND mutes B (exclusive unmute).
    fireEvent.click(screen.getByLabelText('Unmute v1'))
    expect(videoA.muted).toBe(false)
    expect(videoB.muted).toBe(true)
    expect(screen.getByLabelText('Mute v1')).toBeInTheDocument()
    expect(screen.getByLabelText('Unmute v3')).toBeInTheDocument()

    // Click the now-audible side (A) again — mutes it; B stays muted (both muted).
    fireEvent.click(screen.getByLabelText('Mute v1'))
    expect(videoA.muted).toBe(true)
    expect(videoB.muted).toBe(true)
    expect(screen.getByLabelText('Unmute v1')).toBeInTheDocument()
    expect(screen.getByLabelText('Unmute v3')).toBeInTheDocument()
  })

  it('re-enforces exclusive mute on the elements after external drift (React muted-prop quirk)', () => {
    const { container } = render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    const [videoA, videoB] = Array.from(container.querySelectorAll('video')) as HTMLVideoElement[]

    // Default enforcement right after mount + effects.
    expect(videoA.muted).toBe(true)
    expect(videoB.muted).toBe(false)

    // Simulate external drift (React muted-prop update quirk, facebook/react#10389,
    // or an HLS re-attachment resurrecting audio): BOTH sides audible.
    videoA.muted = false
    videoB.muted = false

    // Any state-changing interaction must re-enforce the tri-state exclusively.
    // Clicking B's toggle (audioSide 'b' → 'none') leaves A's muted PROP unchanged
    // (true → true), so React's prop diff alone would never repair A's drifted
    // element — only the imperative enforcement effect does.
    fireEvent.click(screen.getByLabelText('Mute v3'))
    expect(videoA.muted).toBe(true)
    expect(videoB.muted).toBe(true)

    // And never both audible after further toggling.
    fireEvent.click(screen.getByLabelText('Unmute v1'))
    expect(videoA.muted).toBe(false)
    expect(videoB.muted).toBe(true)
  })
})

describe('CompareOverlay marker click', () => {
  it('seeks with the offset, requests pause (not setIsPlaying), focuses the comment, and opens the closed panel', () => {
    commentsByVersion['v-1'] = [makeComment('c1', 'v-1')]
    transportIsPlaying = true
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    // Left panel starts closed — its CommentPanel content isn't rendered yet.
    expect(screen.queryByText('Fix the color grade')).not.toBeInTheDocument()

    fireEvent.click(screen.getByTestId('marker-a-c1'))

    // offA defaults to 0 (mocked searchParams carries no offA/offB).
    expect(transportSeekTo).toHaveBeenCalledWith(5)
    expect(transportPause).toHaveBeenCalledTimes(1)
    expect(transportSetIsPlaying).not.toHaveBeenCalled()
    expect(useReviewStore.getState().focusedCommentId).toBe('c1')
    expect(screen.getByText('Fix the color grade')).toBeInTheDocument()
  })

  it('requests an idempotent pause when already paused', () => {
    commentsByVersion['v-1'] = [makeComment('c2', 'v-1')]
    transportIsPlaying = false
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    fireEvent.click(screen.getByTestId('marker-a-c2'))
    expect(transportSeekTo).toHaveBeenCalledWith(5)
    expect(transportToggle).not.toHaveBeenCalled()
    expect(transportPause).toHaveBeenCalledTimes(1)
    expect(useReviewStore.getState().focusedCommentId).toBe('c2')
  })
})

describe('CompareOverlay version-switch offset reset (#182)', () => {
  it('switching the left version clears offA/offB (calibrated for the OLD pair)', () => {
    // Pre-existing sync offsets from calibrating the v1/v3 pair.
    searchParamsString = 'compare=v-1&offA=1.5&offB=-0.5'
    render(
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={makeVersion(3)}
        onClose={vi.fn()}
      />,
    )

    fireEvent.click(within(screen.getByTestId('compare-select-a')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))

    const url = new URL(replace.mock.calls.at(-1)?.[0], 'http://x')
    expect(url.searchParams.get('offA')).toBeNull()
    expect(url.searchParams.get('offB')).toBeNull()
    expect(url.searchParams.get('compare')).toBe('v-2')
  })

  it('switching the right version clears offA/offB and actually switches the version', () => {
    searchParamsString = 'compare=v-1&offA=1.5&offB=-0.5'
    render(
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={makeVersion(3)}
        onClose={vi.fn()}
      />,
    )

    fireEvent.click(within(screen.getByTestId('compare-select-b')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))

    const url = new URL(replace.mock.calls.at(-1)?.[0], 'http://x')
    expect(url.searchParams.get('offA')).toBeNull()
    expect(url.searchParams.get('offB')).toBeNull()
    // Asserted on the store, not just the URL: the right pane's version is the
    // one thing this handler does that never reaches the query string, so a URL
    // assertion alone stays green even if the switch is dropped entirely.
    expect(useReviewStore.getState().currentVersion?.id).toBe('v-2')
  })

  // The right pane lives in the store, which a reload does not keep, so the URL
  // has to name it too or a reloaded compare comes back on the newest version (#299).
  it('switching the right version writes it to the URL in the same write that clears the offsets', () => {
    searchParamsString = 'compare=v-1&right=v-3&offA=1.5&offB=-0.5&offFor=v-1:v-3'
    render(
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={makeVersion(3)}
        onClose={vi.fn()}
      />,
    )

    fireEvent.click(within(screen.getByTestId('compare-select-b')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))

    expect(replace).toHaveBeenCalledTimes(1)
    const url = new URL(replace.mock.calls[0][0], 'http://x')
    expect(url.searchParams.get('compare')).toBe('v-1')
    expect(url.searchParams.get('right')).toBe('v-2')
    expect(['offA', 'offB', 'offFor'].map((k) => url.searchParams.get(k))).toEqual([null, null, null])
  })

  it('switching the left version names the right pane too, so a link without it becomes complete', () => {
    searchParamsString = 'compare=v-1'
    render(
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={makeVersion(3)}
        onClose={vi.fn()}
      />,
    )

    fireEvent.click(within(screen.getByTestId('compare-select-a')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))

    const url = new URL(replace.mock.calls.at(-1)?.[0], 'http://x')
    expect(url.searchParams.get('compare')).toBe('v-2')
    expect(url.searchParams.get('right')).toBe('v-3')
  })

  it('calibrating an offset names the right pane next to the pair tag', () => {
    searchParamsString = 'compare=v-1'
    render(
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={makeVersion(3)}
        onClose={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByTestId('offB-plus-second'))

    const url = new URL(replace.mock.calls.at(-1)?.[0], 'http://x')
    expect(url.searchParams.get('offFor')).toBe('v-1:v-3')
    expect(url.searchParams.get('right')).toBe('v-3')
  })

  it('re-picking the version already shown leaves calibrated offsets alone', () => {
    // Reopening the dropdown and clicking the current version is not a switch.
    // The compared pair is unchanged, so offsets calibrated for it are still
    // valid and must survive.
    searchParamsString = 'compare=v-1&offA=1.5&offB=-0.5'
    render(
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={makeVersion(3)}
        onClose={vi.fn()}
      />,
    )
    replace.mockClear()

    fireEvent.click(within(screen.getByTestId('compare-select-a')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v1$/ }))

    expect(replace).not.toHaveBeenCalled()
  })

  it('re-picking the right pane version does not switch or clear either', () => {
    searchParamsString = 'compare=v-1&offA=1.5&offB=-0.5'
    render(
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={makeVersion(3)}
        onClose={vi.fn()}
      />,
    )
    replace.mockClear()
    const versionBefore = useReviewStore.getState().currentVersion

    fireEvent.click(within(screen.getByTestId('compare-select-b')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v3$/ }))

    expect(replace).not.toHaveBeenCalled()
    // The right pane already shows v3, so nothing should be written at all.
    expect(useReviewStore.getState().currentVersion).toBe(versionBefore)
  })
})

describe('CompareOverlay never renders a version with another pair\'s offset', () => {
  /** Like page.tsx: the right version comes from the store, offsets from the URL. */
  function Page() {
    const current = useReviewStore((s) => s.currentVersion)
    return (
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={current ?? makeVersion(3)}
        onClose={vi.fn()}
      />
    )
  }

  /** Every render where the right pane already shows `urlB` with an offset on either side. */
  const offsetRendersOf = (urlB: string) =>
    transportCalls.filter((c) => c.urlB === urlB && (c.timingA.offset !== 0 || c.timingB.offset !== 0))

  beforeEach(() => {
    vi.useFakeTimers()
    streamPerVersion = true
    // router.replace commits on a later tick, as the real App Router does.
    replace.mockImplementation((href: string) => {
      setTimeout(() => {
        searchParamsString = new URL(href, 'http://x').search.slice(1)
        searchParamsListeners.forEach((cb) => cb())
      }, 0)
    })
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('switching the right version renders v2 only after its offsets are gone, even while the URL write is pending', () => {
    searchParamsString = 'compare=v-1&offA=1.5&offB=-0.5&offFor=v-1:v-3'
    useReviewStore.getState().setCurrentVersion(makeVersion(3))
    render(<Page />)
    // Before the switch the calibrated pair keeps its offsets.
    expect(transportCalls.at(-1)).toMatchObject({ urlB: 'stream:v-3', timingA: { offset: 1.5 } })

    fireEvent.click(within(screen.getByTestId('compare-select-b')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))

    // The store has switched, the deferred router.replace has not committed yet.
    expect(useReviewStore.getState().currentVersion?.id).toBe('v-2')
    expect(searchParamsString).toContain('offA=1.5')
    expect(transportCalls.at(-1)?.urlB).toBe('stream:v-2')
    // The guarantee: no render so far shows v2 with an offset on either side.
    expect(offsetRendersOf('stream:v-2')).toEqual([])

    act(() => { vi.runAllTimers() })

    expect(searchParamsString).not.toMatch(/off(A|B|For)=/)
    expect(transportCalls.at(-1)).toMatchObject({ urlB: 'stream:v-2', timingA: { offset: 0 }, timingB: { offset: 0 } })
    expect(offsetRendersOf('stream:v-2')).toEqual([])
  })

  it('a URL whose offFor names a different pair shows 0 offsets', () => {
    searchParamsString = 'compare=v-1&offA=1.5&offB=-0.5&offFor=v-1:v-2'
    useReviewStore.getState().setCurrentVersion(makeVersion(3))
    render(<Page />)
    expect(transportCalls.at(-1)).toMatchObject({ urlB: 'stream:v-3', timingA: { offset: 0 }, timingB: { offset: 0 } })
  })

  it('a URL whose offFor matches the pair restores its offsets; a legacy URL without offFor keeps them', () => {
    searchParamsString = 'compare=v-1&offA=1.5&offB=2&offFor=v-1:v-3'
    useReviewStore.getState().setCurrentVersion(makeVersion(3))
    const first = render(<Page />)
    expect(transportCalls.at(-1)).toMatchObject({ timingA: { offset: 1.5 }, timingB: { offset: 2 } })
    first.unmount()

    searchParamsString = 'compare=v-1&offA=1.5&offB=2'
    render(<Page />)
    expect(transportCalls.at(-1)).toMatchObject({ timingA: { offset: 1.5 }, timingB: { offset: 2 } })
  })

  describe('legacy URLs (offA/offB without offFor)', () => {
    const LEGACY = 'compare=v-1&offA=1.5&offB=2'
    const goTo = (query: string) =>
      act(() => {
        searchParamsString = query
        searchParamsListeners.forEach((cb) => cb())
      })
    const openLegacy = () => {
      searchParamsString = LEGACY
      useReviewStore.getState().setCurrentVersion(makeVersion(3))
      render(<Page />)
    }

    it('applies the offsets to the pair shown on the first render', () => {
      openLegacy()
      expect(transportCalls.at(-1)).toMatchObject({ urlA: 'stream:v-1', urlB: 'stream:v-3', timingA: { offset: 1.5 }, timingB: { offset: 2 } })
    })

    it('switching the right version never renders v2 with the legacy offsets, even while the URL write is pending', () => {
      openLegacy()
      fireEvent.click(within(screen.getByTestId('compare-select-b')).getByRole('button'))
      fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))

      expect(searchParamsString).toBe(LEGACY) // the clearing write has not committed
      expect(transportCalls.at(-1)?.urlB).toBe('stream:v-2')
      expect(offsetRendersOf('stream:v-2')).toEqual([])

      act(() => { vi.runAllTimers() })
      expect(searchParamsString).not.toMatch(/off(A|B|For)=/)
      expect(offsetRendersOf('stream:v-2')).toEqual([])
    })

    it('switching the left version never renders v2 on the left with the legacy offsets', () => {
      openLegacy()
      fireEvent.click(within(screen.getByTestId('compare-select-a')).getByRole('button'))
      fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))
      act(() => { vi.runAllTimers() })

      expect(transportCalls.at(-1)).toMatchObject({ urlA: 'stream:v-2', timingA: { offset: 0 }, timingB: { offset: 0 } })
      expect(transportCalls.filter((c) => c.urlA === 'stream:v-2' && (c.timingA.offset !== 0 || c.timingB.offset !== 0))).toEqual([])
    })

    it('setting an offset writes offFor; a right switch after that is still safe', () => {
      openLegacy()
      fireEvent.click(screen.getByTestId('offB-plus-second'))
      expect(new URL(replace.mock.calls.at(-1)?.[0], 'http://x').searchParams.get('offFor')).toBe('v-1:v-3')
      act(() => { vi.runAllTimers() })
      expect(transportCalls.at(-1)).toMatchObject({ timingA: { offset: 1.5 }, timingB: { offset: 3 } })

      fireEvent.click(within(screen.getByTestId('compare-select-b')).getByRole('button'))
      fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))
      act(() => { vi.runAllTimers() })
      expect(offsetRendersOf('stream:v-2')).toEqual([])
    })

    it('browser back to a legacy URL while mounted on another pair resolves to 0', () => {
      openLegacy()
      fireEvent.click(within(screen.getByTestId('compare-select-b')).getByRole('button'))
      fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))
      act(() => { vi.runAllTimers() })

      goTo(LEGACY)
      expect(transportCalls.at(-1)).toMatchObject({ urlB: 'stream:v-2', timingA: { offset: 0 }, timingB: { offset: 0 } })
    })
  })

  it('switching the left version removes offFor together with the offsets in one URL write', () => {
    searchParamsString = 'compare=v-1&offA=1.5&offB=2&offFor=v-1:v-3'
    useReviewStore.getState().setCurrentVersion(makeVersion(3))
    render(<Page />)

    fireEvent.click(within(screen.getByTestId('compare-select-a')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))

    expect(replace).toHaveBeenCalledTimes(1)
    const url = new URL(replace.mock.calls[0][0], 'http://x')
    expect(url.searchParams.get('compare')).toBe('v-2')
    expect(['offA', 'offB', 'offFor'].map((k) => url.searchParams.get(k))).toEqual([null, null, null])
  })

  it('a newly set offset is written with the pair tag and applies once it commits', () => {
    searchParamsString = 'compare=v-1&offA=9&offFor=v-1:v-2'
    useReviewStore.getState().setCurrentVersion(makeVersion(3))
    render(<Page />)

    // offA=9 is stale (calibrated for v1/v2), so the overlay shows 0. Stepping B
    // must not resurrect it by tagging the stale value with the current pair.
    fireEvent.click(screen.getByTestId('offB-plus-second'))
    const url = new URL(replace.mock.calls.at(-1)?.[0], 'http://x')
    expect(url.searchParams.get('offFor')).toBe('v-1:v-3')
    expect(url.searchParams.get('offA')).toBe('0')
    expect(parseFloat(url.searchParams.get('offB') ?? 'NaN')).toBeGreaterThan(0)

    act(() => { vi.runAllTimers() })
    expect(transportCalls.at(-1)?.timingA.offset).toBe(0)
    expect(transportCalls.at(-1)?.timingB.offset).toBeGreaterThan(0)
  })
})

describe('CompareOverlay restores ?right= on mount (#299)', () => {
  // ReviewProvider reads ?right= only when it mounts. A soft navigation to a
  // compare URL on an already-open review page keeps the provider mounted, so
  // the store still holds whatever version was shown before; the overlay has to
  // restore the URL's right pane itself.
  function Page({ versions = [makeVersion(1), makeVersion(2), makeVersion(3)] }: { versions?: never[] }) {
    const current = useReviewStore((s) => s.currentVersion)
    return <CompareOverlay asset={videoAsset} versions={versions} rightVersion={current ?? makeVersion(3)} onClose={vi.fn()} />
  }
  beforeEach(() => {
    streamPerVersion = true
    useReviewStore.getState().setCurrentVersion(makeVersion(3))
  })

  it('switches the store to the ready version ?right= names, without a URL write', () => {
    searchParamsString = 'compare=v-1&right=v-2'
    render(<Page />)

    expect(useReviewStore.getState().currentVersion?.id).toBe('v-2')
    expect(transportCalls.at(-1)).toMatchObject({ urlA: 'stream:v-1', urlB: 'stream:v-2' })
    expect(replace).not.toHaveBeenCalled()
  })

  it('leaves the store alone and does not write when ?right= already names the shown version', () => {
    searchParamsString = 'compare=v-1&right=v-3'
    render(<Page />)

    expect(useReviewStore.getState().currentVersion?.id).toBe('v-3')
    expect(replace).not.toHaveBeenCalled()
  })

  it('does not write when the URL has no ?right=', () => {
    searchParamsString = 'compare=v-1'
    render(<Page />)

    expect(useReviewStore.getState().currentVersion?.id).toBe('v-3')
    expect(replace).not.toHaveBeenCalled()
  })

  it('an unknown ?right= is replaced, in one write, by the version actually shown', () => {
    searchParamsString = 'compare=v-1&right=v-9&mode=sbs&commentId=c1'
    render(<Page />)

    expect(useReviewStore.getState().currentVersion?.id).toBe('v-3')
    expect(replace).toHaveBeenCalledTimes(1)
    const url = new URL(replace.mock.calls[0][0], 'http://x')
    expect(url.searchParams.get('right')).toBe('v-3')
    expect(url.searchParams.get('compare')).toBe('v-1')
    expect(url.searchParams.get('mode')).toBe('sbs')
    expect(url.searchParams.get('commentId')).toBe('c1')
  })

  it('a ?right= naming a version that is not ready is replaced by the version actually shown', () => {
    searchParamsString = 'compare=v-1&right=v-2'
    render(<Page versions={[makeVersion(1), makeVersion(2, 'processing'), makeVersion(3)]} />)

    expect(useReviewStore.getState().currentVersion?.id).toBe('v-3')
    expect(replace).toHaveBeenCalledTimes(1)
    expect(new URL(replace.mock.calls[0][0], 'http://x').searchParams.get('right')).toBe('v-3')
  })

  it('legacy offsets belong to the pair the URL names, not to the store version shown before the restore', () => {
    searchParamsString = 'compare=v-1&right=v-2&offA=1.5&offB=2'
    render(<Page />)

    expect(transportCalls.filter((c) => c.urlB === 'stream:v-3' && (c.timingA.offset !== 0 || c.timingB.offset !== 0))).toEqual([])
    expect(transportCalls.at(-1)).toMatchObject({ urlB: 'stream:v-2', timingA: { offset: 1.5 }, timingB: { offset: 2 } })
  })
})

describe('CompareOverlay per-pane annotation display', () => {
  const DRAWING = { objects: [], _canvasWidth: 640, _canvasHeight: 360 }

  it('marker click on an annotated comment mounts the overlay in that video pane only; store untouched', () => {
    commentsByVersion['v-1'] = [
      makeComment('c1', 'v-1', { annotation: { id: 'ann1', comment_id: 'c1', drawing_data: DRAWING } }),
    ]
    const { container } = render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    expect(screen.queryByTestId('annotation-overlay')).not.toBeInTheDocument()

    fireEvent.click(screen.getByTestId('marker-a-c1'))

    const overlays = screen.getAllByTestId('annotation-overlay')
    expect(overlays).toHaveLength(1)
    // The overlay renders inside pane A's VideoFrameConstraint (video-frame
    // coordinates — the space drawings are authored in), which sits in the
    // same pane container as pane A's <video>.
    const videos = container.querySelectorAll('video')
    const constraint = overlays[0].parentElement as HTMLElement
    expect(constraint).toHaveClass('overflow-hidden')
    expect(constraint.parentElement).toContainElement(videos[0] as HTMLElement)
    expect(constraint.parentElement).not.toContainElement(videos[1] as HTMLElement)
    // Per-side state, not the global store (which would leak to the normal view).
    expect(useReviewStore.getState().activeAnnotation).toBeNull()
  })

  it('marker click on a drawing-less comment clears that side annotation', () => {
    commentsByVersion['v-1'] = [
      makeComment('c1', 'v-1', { annotation: { id: 'ann1', comment_id: 'c1', drawing_data: DRAWING } }),
      makeComment('c2', 'v-1', { timecode_start: 10 }),
    ]
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    fireEvent.click(screen.getByTestId('marker-a-c1'))
    expect(screen.getAllByTestId('annotation-overlay')).toHaveLength(1)

    fireEvent.click(screen.getByTestId('marker-a-c2'))
    expect(screen.queryByTestId('annotation-overlay')).not.toBeInTheDocument()
  })

  it('switching the left version clears a shown left-pane annotation (#181)', () => {
    commentsByVersion['v-1'] = [
      makeComment('c1', 'v-1', { annotation: { id: 'ann1', comment_id: 'c1', drawing_data: DRAWING } }),
    ]
    render(
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={makeVersion(3)}
        onClose={vi.fn()}
      />,
    )
    fireEvent.click(screen.getByTestId('marker-a-c1'))
    expect(screen.getAllByTestId('annotation-overlay')).toHaveLength(1)

    fireEvent.click(within(screen.getByTestId('compare-select-a')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))

    expect(screen.queryByTestId('annotation-overlay')).not.toBeInTheDocument()
  })

  it('switching one pane leaves a comment focused on the OTHER pane alone', () => {
    // focusedCommentId is global, not per-pane, and the comment list and
    // progress bar highlight from it. Clearing it on any switch silently
    // unfocused a comment belonging to the pane that did not change.
    commentsByVersion['v-3'] = [
      makeComment('c9', 'v-3', { annotation: { id: 'ann9', comment_id: 'c9', drawing_data: DRAWING } }),
    ]
    render(
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={makeVersion(3)}
        onClose={vi.fn()}
      />,
    )
    fireEvent.click(screen.getByTestId('marker-b-c9'))
    expect(useReviewStore.getState().focusedCommentId).toBe('c9')

    // switch the LEFT pane; the focus belongs to the right one
    fireEvent.click(within(screen.getByTestId('compare-select-a')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))

    expect(useReviewStore.getState().focusedCommentId).toBe('c9')
    expect(screen.getAllByTestId('annotation-overlay')).toHaveLength(1)
  })

  it('switching the right version clears a shown right-pane annotation', () => {
    commentsByVersion['v-3'] = [
      makeComment('c9', 'v-3', { annotation: { id: 'ann9', comment_id: 'c9', drawing_data: DRAWING } }),
    ]
    render(
      <CompareOverlay
        asset={videoAsset}
        versions={[makeVersion(1), makeVersion(2), makeVersion(3)]}
        rightVersion={makeVersion(3)}
        onClose={vi.fn()}
      />,
    )
    fireEvent.click(screen.getByTestId('marker-b-c9'))
    expect(screen.getAllByTestId('annotation-overlay')).toHaveLength(1)

    fireEvent.click(within(screen.getByTestId('compare-select-b')).getByRole('button'))
    fireEvent.click(screen.getByRole('option', { name: /^v2$/ }))

    expect(screen.queryByTestId('annotation-overlay')).not.toBeInTheDocument()
  })

  it('image side-by-side: annotated comment row click mounts the overlay inside that pane transform wrapper', () => {
    searchParamsString = 'compare=v-1&mode=sbs'
    streamUrl = '/img.webp'
    commentsByVersion['v-3'] = [
      makeComment('c9', 'v-3', {
        timecode_start: null,
        annotation: { id: 'ann9', comment_id: 'c9', drawing_data: DRAWING },
      }),
    ]
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    // Right panel is open by default — click the comment row (side B).
    fireEvent.click(screen.getByText('Fix the color grade'))

    const overlay = screen.getByTestId('annotation-overlay')
    // Inside pane B's image wrapper — drawings zoom/pan with that image, and
    // pane A never renders it. Asserted from the <img> outwards so it stays
    // precise regardless of the constraint layers in between.
    expect(screen.getByAltText('v3').parentElement).toContainElement(overlay)
    expect(screen.getByAltText('v1').parentElement).not.toContainElement(overlay)
    expect(useReviewStore.getState().activeAnnotation).toBeNull()
  })

  it('image side-by-side: the annotation layer is pinned to the picture, not the letterboxed pane', () => {
    searchParamsString = 'compare=v-1&mode=sbs'
    streamUrl = '/img.webp'
    // Portrait image rendered at natural size in a wider pane: max-w-full does
    // not upscale, so 350px of empty pane sits either side of the picture.
    stubGeometry({
      naturalWidth: 100, naturalHeight: 200,
      offsetWidth: 100, offsetHeight: 200, offsetLeft: 350, offsetTop: 100,
    })
    commentsByVersion['v-3'] = [
      makeComment('c9', 'v-3', {
        timecode_start: null,
        annotation: { id: 'ann9', comment_id: 'c9', drawing_data: DRAWING },
      }),
    ]
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    fireEvent.click(screen.getByText('Fix the color grade'))

    // #185: previously the overlay filled the whole pane, so the same drawing
    // landed elsewhere in a pane of a different aspect ratio.
    expect(screen.getByTestId('annotation-overlay').parentElement).toHaveStyle({
      position: 'absolute',
      left: '350px',
      top: '100px',
      width: '100px',
      height: '200px',
    })
  })

  it('image side-by-side: pane A pins its overlay to pane A’s own picture', () => {
    searchParamsString = 'compare=v-1&mode=sbs'
    streamUrl = '/img.webp'
    // Baseline both panes share.
    stubGeometry({
      naturalWidth: 100, naturalHeight: 200,
      offsetWidth: 100, offsetHeight: 200, offsetLeft: 350, offsetTop: 100,
    })
    commentsByVersion['v-1'] = [
      makeComment('c1', 'v-1', {
        timecode_start: null,
        annotation: { id: 'ann1', comment_id: 'c1', drawing_data: DRAWING },
      }),
    ]
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )

    // Give pane A's picture a landscape shape of its own — letterboxed top and
    // bottom inside its element box, unlike the shared portrait baseline. The
    // prototype stub alone cannot distinguish the panes, so without this an
    // overlay wired to pane B's <img> would satisfy the assertion too.
    for (const [key, value] of Object.entries({
      naturalWidth: 400, naturalHeight: 100,
      offsetWidth: 400, offsetHeight: 200, offsetLeft: 20, offsetTop: 250,
    })) {
      Object.defineProperty(screen.getByAltText('v1'), key, { value, configurable: true })
    }
    // The constraint measured the baseline at mount; decoding re-measures.
    fireEvent.load(screen.getByAltText('v1'))

    fireEvent.click(screen.getByLabelText('Toggle left comments'))
    fireEvent.click(screen.getByText('Fix the color grade'))

    // 4:1 picture inside a 400x200 element box: full width, 50px of band above
    // and below, offset by where pane A's element sits.
    expect(screen.getByTestId('annotation-overlay').parentElement).toHaveStyle({
      position: 'absolute',
      left: '20px',
      top: '300px',
      width: '400px',
      height: '100px',
    })
  })

  it('wipe: a v2 (right) marker is clipped to the RIGHT of the divider — no bleed onto v1', () => {
    streamUrl = '/img.webp'
    commentsByVersion['v-3'] = [
      makeComment('c9', 'v-3', {
        timecode_start: null,
        annotation: { id: 'ann9', comment_id: 'c9', drawing_data: DRAWING },
      }),
    ]
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    fireEvent.click(screen.getByText('Fix the color grade'))

    const overlay = screen.getByTestId('annotation-overlay')
    expect(screen.getByTestId('wipe-stage')).toContainElement(overlay)
    // Side B is visible right of the divider (split defaults to 50%), so its
    // annotation is clipped to that half — matching the B-image clip.
    expect((screen.getByTestId('wipe-overlay-clip') as HTMLElement).style.clipPath).toBe('inset(0 0 0 50%)')
  })

  it('wipe: a v1 (left) marker is clipped to the LEFT of the divider — no bleed onto v2', () => {
    streamUrl = '/img.webp'
    commentsByVersion['v-1'] = [
      makeComment('c1', 'v-1', {
        timecode_start: null,
        annotation: { id: 'ann1', comment_id: 'c1', drawing_data: DRAWING },
      }),
    ]
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    // Left panel is closed by default — open it, then click the v1 comment row.
    fireEvent.click(screen.getByLabelText('Toggle left comments'))
    fireEvent.click(screen.getByText('Fix the color grade'))

    const overlay = screen.getByTestId('annotation-overlay')
    expect(screen.getByTestId('wipe-stage')).toContainElement(overlay)
    // Side A is visible left of the divider, so its annotation is clipped there.
    expect((screen.getByTestId('wipe-overlay-clip') as HTMLElement).style.clipPath).toBe('inset(0 50% 0 0)')
  })

  it('starting playback clears the shown drawings (normal-player parity)', () => {
    commentsByVersion['v-1'] = [
      makeComment('c1', 'v-1', { annotation: { id: 'ann1', comment_id: 'c1', drawing_data: DRAWING } }),
    ]
    transportIsPlaying = false
    const { rerender } = render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    fireEvent.click(screen.getByTestId('marker-a-c1'))
    expect(screen.getAllByTestId('annotation-overlay')).toHaveLength(1)

    // Transport flips to playing (scrubber button / space key). Fresh JSX —
    // an identical element reference would let React bail out of the render.
    transportIsPlaying = true
    rerender(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    expect(screen.queryByTestId('annotation-overlay')).not.toBeInTheDocument()
  })
})

describe('CompareOverlay comment click pause parity', () => {
  it('comment row click while playing seeks pane-local and requests pause', () => {
    commentsByVersion['v-3'] = [makeComment('c3', 'v-3')]
    transportIsPlaying = true
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    // Right panel is open by default — CommentItem's row click passes pause=true.
    fireEvent.click(screen.getByText('Fix the color grade'))
    expect(transportSeekTo).toHaveBeenCalledWith(5)
    expect(transportPause).toHaveBeenCalledTimes(1)
  })

  it('requests an idempotent pause when already paused', () => {
    commentsByVersion['v-3'] = [makeComment('c3', 'v-3')]
    transportIsPlaying = false
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    fireEvent.click(screen.getByText('Fix the color grade'))
    expect(transportSeekTo).toHaveBeenCalledWith(5)
    expect(transportToggle).not.toHaveBeenCalled()
    expect(transportPause).toHaveBeenCalledTimes(1)
  })
})

describe('CompareOverlay annotation authoring', () => {
  it('video: clicking a pane pencil enters drawing on that pane and mounts a canvas over it', () => {
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    expect(screen.queryByTestId('annotation-canvas')).not.toBeInTheDocument()
    // Only the right panel is open by default → exactly one composer / pencil (pane B).
    fireEvent.click(screen.getByTitle('Draw annotation'))
    expect(screen.getByTestId('annotation-canvas')).toBeInTheDocument()
    expect(screen.getByTitle('Exit drawing')).toBeInTheDocument()
    // Exiting removes the canvas and restores the pencil.
    fireEvent.click(screen.getByTitle('Exit drawing'))
    expect(screen.queryByTestId('annotation-canvas')).not.toBeInTheDocument()
    expect(screen.getByTitle('Draw annotation')).toBeInTheDocument()
  })

  it('video: only one pane draws at a time — clicking the other pane switches sides', () => {
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    fireEvent.click(screen.getByLabelText('Toggle left comments')) // open pane A too
    expect(screen.getAllByTitle('Draw annotation')).toHaveLength(2)
    fireEvent.click(screen.getAllByTitle('Draw annotation')[0]) // pane A starts drawing
    expect(screen.getAllByTestId('annotation-canvas')).toHaveLength(1)
    expect(screen.getByTitle('Exit drawing')).toBeInTheDocument()
    // Pane B still shows its pencil; clicking it moves drawing to B (still ONE canvas).
    fireEvent.click(screen.getByTitle('Draw annotation'))
    expect(screen.getAllByTestId('annotation-canvas')).toHaveLength(1)
    expect(screen.getByTitle('Exit drawing')).toBeInTheDocument()
  })

  it('image wipe: authoring is disabled (single ambiguous stage) — no pencil', () => {
    streamUrl = 'http://x/img' // wipe renders once both urls resolve
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    expect(screen.queryByTitle('Draw annotation')).not.toBeInTheDocument()
  })

  it('image side-by-side: authoring is enabled and mounts a canvas over the active pane', () => {
    streamUrl = 'http://x/img'
    searchParamsString = 'compare=v-1&mode=sbs'
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    fireEvent.click(screen.getByTitle('Draw annotation')) // pane B (right panel open)
    expect(screen.getByTestId('annotation-canvas')).toBeInTheDocument()
  })
})

describe('CompareOverlay stream failure (#170)', () => {
  it('image wipe: a failed side keeps both badges and says which stream is unavailable', () => {
    streamUrl = '/img.webp'
    streamFailsFor.add('v-1')
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    // Previously the stage rendered nothing at all: no badges, no reason.
    const stage = screen.getByTestId('wipe-fallback')
    expect(within(stage).getByText('v1')).toBeInTheDocument()
    expect(within(stage).getByText('v3')).toBeInTheDocument()
    expect(within(stage).getByText('Stream unavailable for v1')).toBeInTheDocument()
    expect(within(stage).queryByText('Stream unavailable for v3')).not.toBeInTheDocument()
    // The side that did load still shows its picture, as side-by-side does.
    expect(within(stage).getByAltText('v3')).toHaveAttribute('src', '/img.webp')
    expect(within(stage).queryByAltText('v1')).not.toBeInTheDocument()
  })

  it('image wipe: while both streams are still loading, shows the badges and no error', () => {
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    const stage = screen.getByTestId('wipe-fallback')
    expect(within(stage).getByText('v1')).toBeInTheDocument()
    expect(within(stage).getByText('v3')).toBeInTheDocument()
    expect(within(stage).queryByText(/Stream unavailable/)).not.toBeInTheDocument()
  })

  it('image side-by-side: a failed side says its stream is unavailable', () => {
    searchParamsString = 'compare=v-1&mode=sbs'
    streamUrl = '/img.webp'
    streamFailsFor.add('v-3')
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    expect(screen.getByText('Stream unavailable for v3')).toBeInTheDocument()
    expect(screen.queryByText('Stream unavailable for v1')).not.toBeInTheDocument()
    expect(screen.getByAltText('v1')).toBeInTheDocument()
  })
})

describe('CompareOverlay scrubber marker keyboard (#170)', () => {
  it('Enter on a focused marker seeks to its comment', async () => {
    commentsByVersion['v-1'] = [makeComment('c1', 'v-1')]
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    const user = userEvent.setup()
    act(() => screen.getByTestId('marker-a-c1').focus())
    await user.keyboard('{Enter}')
    expect(transportSeekTo).toHaveBeenCalledWith(5)
    expect(useReviewStore.getState().focusedCommentId).toBe('c1')
  })

  it('Space on a focused marker seeks without also toggling playback', async () => {
    // The overlay's window handler plays/pauses on Space; a Space meant for
    // the marker must not reach it as well.
    commentsByVersion['v-1'] = [makeComment('c1', 'v-1')]
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    const user = userEvent.setup()
    act(() => screen.getByTestId('marker-a-c1').focus())
    await user.keyboard(' ')
    expect(transportSeekTo).toHaveBeenCalledWith(5)
    expect(transportToggle).not.toHaveBeenCalled()
  })

  it('Space after a mouse click on a marker still plays/pauses', async () => {
    // Chromium focuses a button on mousedown (user-event does the same), so
    // without care the marker keeps focus and the next Space re-activates it
    // instead of reaching the overlay's play/pause handler.
    commentsByVersion['v-1'] = [makeComment('c1', 'v-1')]
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    const user = userEvent.setup()
    await user.click(screen.getByTestId('marker-a-c1'))
    expect(transportSeekTo).toHaveBeenCalledTimes(1)
    expect(screen.getByTestId('marker-a-c1')).not.toHaveFocus()
    await user.keyboard(' ')
    expect(transportToggle).toHaveBeenCalledTimes(1)
    expect(transportSeekTo).toHaveBeenCalledTimes(1)
  })
})

describe('CompareOverlay video wipe', () => {
  const renderVideo = () =>
    render(
      <CompareOverlay asset={videoAsset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
  const setParams = (next: string) =>
    act(() => {
      searchParamsString = next
      searchParamsListeners.forEach((cb) => cb())
    })

  it('opens side by side, as video compare always has, and offers the wipe', () => {
    renderVideo()
    expect(screen.getByTestId('video-compare-stage')).toHaveAttribute('data-mode', 'sbs')
    expect(screen.queryByTestId('wipe-divider')).not.toBeInTheDocument()
    expect(screen.getByTestId('video-pane-b').style.clipPath).toBe('')
    fireEvent.click(screen.getByLabelText('Switch to wipe'))
    expect(replace).toHaveBeenCalledWith(expect.stringContaining('mode=wipe'), expect.anything())
  })

  it('mode=wipe lays B over A, clipped at the divider, and the divider moves the clip', () => {
    searchParamsString = 'compare=v-1&mode=wipe'
    renderVideo()
    expect(screen.getByTestId('video-compare-stage')).toHaveAttribute('data-mode', 'wipe')
    const paneB = screen.getByTestId('video-pane-b')
    expect(paneB.style.clipPath).toBe('inset(0 0 0 50%)')
    expect(screen.getByLabelText('Switch to side-by-side')).toBeInTheDocument()

    const divider = screen.getByTestId('wipe-divider')
    fireEvent.keyDown(divider, { key: 'ArrowRight' })
    expect(paneB.style.clipPath).toBe('inset(0 0 0 51%)')
    fireEvent.keyDown(divider, { key: 'Home' })
    expect(paneB.style.clipPath).toBe('inset(0 0 0 0%)')
  })

  it('in a wipe both videos fill the same box, whatever size each stream is', () => {
    renderVideo()
    const videos = () => [...screen.getByTestId('video-compare-stage').querySelectorAll('video')]
    // Side by side each video may render at its own size.
    for (const v of videos()) expect(v).toHaveClass('max-h-full', 'max-w-full')
    setParams('compare=v-1&mode=wipe')
    for (const v of videos()) {
      expect(v).toHaveClass('h-full', 'w-full', 'object-contain')
      expect(v).not.toHaveClass('max-h-full')
    }
  })

  it('keeps both <video> elements across a layout flip, so neither player loses its stream', () => {
    renderVideo()
    const before = screen.getByTestId('video-compare-stage').querySelectorAll('video')
    expect(before).toHaveLength(2)
    setParams('compare=v-1&mode=wipe')
    const after = screen.getByTestId('video-compare-stage').querySelectorAll('video')
    expect(after[0]).toBe(before[0])
    expect(after[1]).toBe(before[1])
    setParams('compare=v-1&mode=sbs')
    const back = screen.getByTestId('video-compare-stage').querySelectorAll('video')
    expect(back[0]).toBe(before[0])
    expect(back[1]).toBe(before[1])
  })

  it('keeps both version badges and audio toggles visible in a wipe', () => {
    searchParamsString = 'compare=v-1&mode=wipe'
    renderVideo()
    const stage = screen.getByTestId('video-compare-stage')
    const paneB = screen.getByTestId('video-pane-b')
    const badgeB = within(stage).getByText('v3')
    const audioB = within(stage).getByLabelText('Mute v3')
    // On the stage but outside the clipped pane, so dragging the divider
    // never hides them.
    expect(paneB).not.toContainElement(badgeB)
    expect(paneB).not.toContainElement(audioB)
    expect(within(stage).getByText('v1')).toBeInTheDocument()
    expect(within(stage).getByLabelText('Unmute v1')).toBeInTheDocument()
  })

  it('wipe is display-only for drawing, like the image wipe', () => {
    renderVideo()
    expect(screen.getByTitle('Draw annotation')).toBeInTheDocument()
    setParams('compare=v-1&mode=wipe')
    expect(screen.queryByTitle('Draw annotation')).not.toBeInTheDocument()
  })

  it('Left and Right step both versions one frame at the video frame rate', () => {
    renderVideo()
    // The transport steps on the timecode's frame rate, handed to it here.
    expect(transportCalls.at(-1)).toMatchObject({ fps: 25 })
    fireEvent.keyDown(window, { key: 'ArrowRight' })
    expect(transportStepFrame).toHaveBeenLastCalledWith(1)
    fireEvent.keyDown(window, { key: 'ArrowLeft' })
    expect(transportStepFrame).toHaveBeenLastCalledWith(-1)
  })

  it('leaves out a stored frame rate that is really a time base', () => {
    // A clip with irregular frame times can be stored with 90000 or 1000 (#735).
    const irregular = (n: number, fps: number) =>
      ({ ...(makeVersion(n) as object), files: [{ fps, duration_seconds: 60 }] }) as never
    render(
      <CompareOverlay asset={videoAsset} versions={[irregular(1, 1000), irregular(3, 90000)]} rightVersion={irregular(3, 90000)} onClose={vi.fn()} />,
    )
    expect(transportCalls.at(-1)).toMatchObject({
      fps: null, timingA: { duration: 60 }, timingB: { duration: 60 },
    })
  })

  it('the arrows move the divider, not the frame, while the divider has focus', () => {
    searchParamsString = 'compare=v-1&mode=wipe'
    renderVideo()
    const divider = screen.getByTestId('wipe-divider')
    divider.focus()
    fireEvent.keyDown(divider, { key: 'ArrowRight' })
    expect(transportStepFrame).not.toHaveBeenCalled()
    expect(screen.getByTestId('video-pane-b').style.clipPath).toBe('inset(0 0 0 51%)')
  })

  it('the arrows stay with a focused version picker or menu', () => {
    renderVideo()
    const picker = document.createElement('div')
    picker.setAttribute('role', 'listbox')
    const option = document.createElement('button')
    picker.appendChild(option)
    document.body.appendChild(picker)
    fireEvent.keyDown(option, { key: 'ArrowRight' })
    picker.setAttribute('role', 'menu')
    fireEvent.keyDown(option, { key: 'ArrowLeft' })
    expect(transportStepFrame).not.toHaveBeenCalled()
    picker.remove()
  })

  it('the previous and next frame buttons step both versions', () => {
    renderVideo()
    fireEvent.click(screen.getByLabelText('Next frame'))
    expect(transportStepFrame).toHaveBeenLastCalledWith(1)
    fireEvent.click(screen.getByLabelText('Previous frame'))
    expect(transportStepFrame).toHaveBeenLastCalledWith(-1)
  })

  it('an image still opens in wipe and never shows frame stepping', () => {
    streamUrl = 'blob:img'
    render(
      <CompareOverlay asset={asset} versions={[makeVersion(1), makeVersion(3)]} rightVersion={makeVersion(3)} onClose={vi.fn()} />,
    )
    expect(screen.getByTestId('wipe-stage')).toBeInTheDocument()
    expect(screen.queryByTestId('video-compare-stage')).not.toBeInTheDocument()
    fireEvent.keyDown(window, { key: 'ArrowRight' })
    expect(transportStepFrame).not.toHaveBeenCalled()
  })
})
