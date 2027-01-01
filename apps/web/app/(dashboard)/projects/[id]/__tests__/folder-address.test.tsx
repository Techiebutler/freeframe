/**
 * The project page follows `?folder=` after it has mounted (#733): the
 * breadcrumb and search only change the address of a project already open.
 *
 * Everything but the page is replaced, as in toolbar-settings-links.test.tsx.
 * As in Next, writing the address through `history` changes the search params.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'

const project = { id: 'p1', name: 'Launch film', is_public: false }

const { nav } = vi.hoisted(() => ({ nav: { search: '' } }))

vi.mock('next/navigation', () => ({
  useParams: () => ({ id: 'p1' }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(nav.search),
}))
vi.mock('swr', () => ({
  default: (key: string | null) => ({
    data: typeof key !== 'string' ? undefined
      : key === '/projects/p1' ? project
      : key === '/projects/p1/members' ? [{ user_id: 'u1', role: 'owner' }]
      : key.startsWith('/projects/p1/assets') ? []
      : key.startsWith('/projects/p1/folders') ? []
      : undefined,
    isLoading: false,
    mutate: vi.fn(),
  }),
  mutate: vi.fn(),
}))
const { storeHook } = vi.hoisted(() => ({
  storeHook: (s: Record<string, unknown>) =>
    (selector?: (x: Record<string, unknown>) => unknown) =>
      (typeof selector === 'function' ? selector(s) : s),
}))
vi.mock('@/stores/auth-store', () => ({
  useAuthStore: storeHook({ user: { id: 'u1', name: 'Someone' } }),
}))
vi.mock('@/stores/view-store', () => ({
  useViewStore: storeHook({ rightPanelOpen: false, sortKey: 'custom', sortDirection: 'asc', viewMode: 'grid' }),
}))
vi.mock('@/stores/breadcrumb-store', () => ({
  useBreadcrumbStore: storeHook({ setExtraCrumbs: vi.fn(), setLabel: vi.fn() }),
}))
vi.mock('@/hooks/use-comments', () => ({
  useComments: () => ({
    comments: [], resolveComment: vi.fn(), deleteComment: vi.fn(),
    addReaction: vi.fn(), removeReaction: vi.fn(), createComment: vi.fn(),
  }),
}))
vi.mock('@/hooks/use-folders', () => ({
  useFolders: () => ({
    tree: [], mutateTree: vi.fn(), createFolder: vi.fn(), renameFolder: vi.fn(), moveFolder: vi.fn(),
    deleteFolder: vi.fn(), moveAsset: vi.fn(), bulkMove: vi.fn(), restoreAsset: vi.fn(), restoreFolder: vi.fn(),
  }),
  useTrash: () => ({ trash: { assets: [], folders: [] }, mutateTrash: vi.fn() }),
}))
vi.mock('@/hooks/use-share-links', () => ({
  useShareLinks: () => ({
    shareLinks: [{ id: 's1', token: 'tok', title: 'Client cut', share_type: 'project', is_enabled: true }], toggleEnabled: vi.fn(), deleteShareLink: vi.fn(),
    createFolderShare: vi.fn(), mutateShareLinks: vi.fn(),
  }),
}))
vi.mock('@/hooks/use-page-title', () => ({ usePageTitle: () => undefined }))
vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  api: { get: vi.fn().mockResolvedValue([]), post: vi.fn(), patch: vi.fn() },
}))
vi.mock('@/components/projects/asset-grid', () => ({
  AssetGrid: ({ actions }: { actions?: React.ReactNode }) => <div>{actions}</div>,
}))
vi.mock('@/components/review/comment-panel', () => ({ CommentPanel: () => null }))
vi.mock('@/components/projects/folder-tree', () => ({
  FolderTree: ({ currentFolderId, showTrash, onSelectFolder, onShowTrash }: {
    currentFolderId: string | null
    showTrash: boolean
    onSelectFolder: (id: string | null) => void
    onShowTrash: () => void
  }) => (
    <div>
      <output>{showTrash ? 'trash' : currentFolderId ?? 'root'}</output>
      <button onClick={() => onSelectFolder('b')}>pick b</button>
      <button onClick={onShowTrash}>open trash</button>
    </div>
  ),
}))
vi.mock('@/components/projects/share-links-table', () => ({ ShareLinksTable: () => <div>share links table</div> }))
vi.mock('@/components/projects/share-link-detail', () => ({
  ShareLinkContent: () => <div>share link content</div>,
  ShareLinkSettingsPanel: () => null,
}))
vi.mock('@/components/projects/share-create-dialog', () => ({ ShareCreateDialog: () => null }))

import ProjectDetailPage from '../page'
import { ToastProvider } from '@/components/shared/toast'

const page = () => (
  <ToastProvider>
    <ProjectDetailPage />
  </ToastProvider>
)

/** Renders the page at a folder; `goTo` is a navigation from outside it. */
function openAt(search: string) {
  nav.search = search
  const { rerender } = render(page())
  return {
    goTo: (next: string) => { nav.search = next; rerender(page()) },
    settle: () => rerender(page()),
  }
}
const shown = () => screen.getByRole('status').textContent

beforeEach(() => {
  vi.spyOn(window.history, 'replaceState').mockImplementation((_state, _title, url) => {
    nav.search = String(url).split('?')[1] ?? ''
  })
})
afterEach(() => { vi.restoreAllMocks() })

describe('the folder in the address', () => {
  it('is followed when the breadcrumb or search changes it', () => {
    const { goTo } = openAt('folder=b')
    expect(shown()).toBe('b')
    goTo('folder=a')
    expect(shown()).toBe('a')
    goTo('')
    expect(shown()).toBe('root')
  })

  it('stays as picked in the tree', () => {
    const { settle } = openAt('')
    fireEvent.click(screen.getByText('pick b'))
    settle()
    expect(nav.search).toBe('folder=b')
    expect(shown()).toBe('b')
  })

  it('is dropped when Trash opens, so the same folder can be opened again', () => {
    const { goTo, settle } = openAt('folder=b')
    fireEvent.click(screen.getByText('open trash'))
    settle()
    expect(nav.search).toBe('')
    expect(shown()).toBe('trash')
    goTo('folder=b')
    expect(shown()).toBe('b')
  })

  it.each([
    ['the list of share links', 'All Share Links (1)', 'share links table'],
    ['one share link', 'Client cut', 'share link content'],
  ])('is dropped when %s opens, and a folder closes it', (_what, button, content) => {
    const { goTo, settle } = openAt('folder=b')
    fireEvent.click(screen.getByText(button))
    settle()
    expect(nav.search).toBe('')
    expect(screen.getByText(content)).toBeInTheDocument()
    goTo('folder=b')
    expect(screen.queryByText(content)).toBeNull()
    expect(shown()).toBe('b')
  })
})
