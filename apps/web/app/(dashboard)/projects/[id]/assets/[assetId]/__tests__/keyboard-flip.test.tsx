/**
 * The asset review page on a portrait phone with the comment textarea focused
 * (#591). Opening the keyboard can make the phone briefly match
 * `(orientation: landscape)` at the same width. That must not switch the layout:
 * the sheet would unmount with its focused textarea and close the keyboard.
 *
 * The page, the sheet, useMediaQuery and useLandscapeLayout are real. The
 * provider, the stores, the players and the comment list are faked, as in the
 * other tests of this page, and the comment input is a plain textarea. The
 * media stub reads its state live, as useMediaQuery caches one MediaQueryList
 * per query for the whole module.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, act } from '@testing-library/react'

const { asset } = vi.hoisted(() => ({
  asset: {
    id: 'a2',
    name: 'Episode 4.mov',
    project_id: 'p1',
    asset_type: 'video',
    folder_id: null as string | null,
    latest_version: { id: 'v1', version_number: 1, processing_status: 'ready' },
  },
}))

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => '/projects/p1/assets/a2',
  useSearchParams: () => new URLSearchParams(),
}))
vi.mock('swr', () => ({
  default: (key: string) => ({
    data: typeof key === 'string' && key.endsWith('/members') ? [{ user_id: 'u1', role: 'editor' }] : undefined,
  }),
  mutate: vi.fn(),
}))
vi.mock('@/components/review/review-provider', () => ({
  ReviewProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useReview: () => ({
    asset,
    versions: [asset.latest_version],
    isLoading: false,
    refetchComments: vi.fn(),
    refetchVersions: vi.fn(),
    togglePlayback: vi.fn(),
  }),
}))
vi.mock('@/hooks/use-comments', () => ({
  useComments: () => ({
    comments: [],
    createComment: vi.fn(),
    resolveComment: vi.fn(),
    deleteComment: vi.fn(),
    updateComment: vi.fn(),
    refetch: vi.fn(),
  }),
}))
vi.mock('@/hooks/use-sse', () => ({ useSSE: () => ({ isConnected: false }) }))
vi.mock('@/hooks/use-page-title', () => ({ usePageTitle: () => undefined }))
const { storeHook } = vi.hoisted(() => ({
  storeHook: (state: Record<string, unknown>) =>
    (selector?: (s: Record<string, unknown>) => unknown) =>
      (typeof selector === 'function' ? selector(state) : state),
}))
vi.mock('@/stores/auth-store', () => ({
  useAuthStore: storeHook({ user: { id: 'u1', name: 'Reviewer' } }),
}))
vi.mock('@/stores/review-store', () => ({
  useReviewStore: storeHook({
    currentVersion: { id: 'v1', version_number: 1, processing_status: 'ready' },
    isDrawingMode: false,
    focusedCommentId: null,
    playheadTime: 0,
    seekTo: vi.fn(),
    setFocusedCommentId: vi.fn(),
    setActiveAnnotation: vi.fn(),
  }),
}))
vi.mock('@/stores/view-store', () => ({ useViewStore: storeHook({ sortKey: 'custom', sortDirection: 'asc' }) }))
vi.mock('@/stores/breadcrumb-store', () => ({
  useBreadcrumbStore: storeHook({ setExtraCrumbs: vi.fn(), setLabel: vi.fn() }),
}))
vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  api: { get: vi.fn().mockResolvedValue([]), post: vi.fn(), patch: vi.fn() },
}))
vi.mock('@/components/review/video-player', () => ({ VideoPlayer: () => <video data-testid="media" /> }))
vi.mock('@/components/review/audio-player', () => ({ AudioPlayer: () => null }))
vi.mock('@/components/review/image-viewer', () => ({ ImageViewer: () => null }))
vi.mock('@/components/review/annotation-canvas', () => ({ AnnotationCanvas: () => null }))
vi.mock('@/components/review/annotation-overlay', () => ({ AnnotationOverlay: () => null }))
vi.mock('@/components/review/comment-panel', () => ({ CommentPanel: () => null }))
vi.mock('@/components/review/comment-input', () => ({
  CommentInput: () => <textarea aria-label="Write a comment" />,
}))
vi.mock('@/components/review/version-switcher', () => ({ VersionSwitcher: () => null }))
vi.mock('@/components/review/share-dialog', () => ({ ShareDialog: () => null }))
vi.mock('@/components/review/compare/compare-overlay', () => ({ CompareOverlay: () => null }))

import ReviewPage from '../page'
import { ToastProvider } from '@/components/shared/toast'

const LANDSCAPE = '(orientation: landscape)'
const mediaState: Record<string, boolean> = {}
const listeners = new Set<(e: { matches: boolean }) => void>()
const originalWidth = window.innerWidth

const routeParams = { id: 'p1', assetId: 'a2' }
const fulfilledParams = Object.assign(Promise.resolve(routeParams), {
  status: 'fulfilled' as const,
  value: routeParams,
})

/** Sets the width and orientation together, then fires the change and resize events a rotation or keyboard causes. */
function viewport(width: number, landscape: boolean) {
  window.innerWidth = width
  mediaState[LANDSCAPE] = landscape
  act(() => {
    listeners.forEach((fn) => fn({ matches: landscape }))
    window.dispatchEvent(new Event('resize'))
  })
}

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.stubGlobal('matchMedia', (query: string) => ({
    get matches() { return !!mediaState[query] },
    media: query,
    onchange: null,
    addEventListener: (_: string, fn: (e: { matches: boolean }) => void) => listeners.add(fn),
    removeEventListener: (_: string, fn: (e: { matches: boolean }) => void) => listeners.delete(fn),
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  }))
  // A portrait phone at 393px: no query matches.
  mediaState[LANDSCAPE] = false
  window.innerWidth = 393
})

afterEach(() => {
  vi.unstubAllGlobals()
  listeners.clear()
  window.innerWidth = originalWidth
  mediaState[LANDSCAPE] = false
})

function openCommentsOnPhone() {
  render(
    <ToastProvider>
      <ReviewPage params={fulfilledParams} />
    </ToastProvider>,
  )
  fireEvent.click(screen.getByRole('button', { name: 'Open comments' }))
  expect(screen.getByTestId('mobile-comment-sheet')).toHaveAttribute('data-state', 'half')
  return screen.getByRole('textbox', { name: 'Write a comment' })
}

describe('the asset review page with the comment textarea focused on a phone (#591)', () => {
  it('keeps the sheet and the focused textarea when the keyboard reads as a landscape flip', () => {
    const textarea = openCommentsOnPhone()
    act(() => textarea.focus())

    viewport(393, true)

    expect(textarea.isConnected).toBe(true)
    expect(document.activeElement).toBe(textarea)
    expect(screen.getByTestId('mobile-comment-sheet')).toHaveAttribute('data-state', 'half')
  })

  it('leaves the sheet on a real rotation made while the textarea is focused', () => {
    const textarea = openCommentsOnPhone()
    act(() => textarea.focus())

    viewport(852, true)

    expect(screen.queryByTestId('mobile-comment-sheet')).toBeNull()
  })
})
