import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { AssetGrid } from '../asset-grid'
import type { Asset, Folder, FolderTreeNode } from '@/types'

// Flatten Folders lists the assets of the folders below the one on screen (the
// page asks the API for them with `recursive=true`), so the folder cards go and
// each asset from a folder below says which folder it is in.

const mockViewState = vi.hoisted(() => ({ flattenFolders: true, layout: 'grid' }))
vi.mock('@/stores/view-store', () => ({
  useViewStore: () => ({
    layout: mockViewState.layout,
    cardSize: 'M',
    aspectRatio: 'landscape',
    thumbnailScale: 'fill',
    showCardInfo: true,
    titleLines: '2',
    flattenFolders: mockViewState.flattenFolders,
    showFileSize: false,
    showUploader: false,
    sortKey: 'custom',
    sortDirection: 'asc',
  }),
}))

function makeAsset(id: string, name: string, folderId: string | null): Asset {
  return {
    id, project_id: 'p1', name, description: null, asset_type: 'image', status: 'in_review',
    rating: null, assignee_id: null, folder_id: folderId, due_date: null, keywords: [],
    created_by: 'u1', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
    deleted_at: null,
  }
}

function node(id: string, name: string, children: FolderTreeNode[] = []): FolderTreeNode {
  return { id, name, parent_id: null, item_count: 1, children }
}

const tree = [node('shots', 'Shots', [node('day1', 'Day 1', [node('takes', 'Takes')])])]
const subfolders = [{ id: 'day1', name: 'Day 1' }] as unknown as Folder[]
const assets = [
  makeAsset('a1', 'Here', 'shots'),
  makeAsset('a2', 'Below', 'day1'),
  makeAsset('a3', 'Deeper', 'takes'),
]

function renderGrid() {
  return render(
    <AssetGrid
      assets={assets}
      folders={subfolders}
      folderTree={tree}
      currentFolderId="shots"
      projectId="p1"
    />,
  )
}

beforeEach(() => {
  mockViewState.flattenFolders = true
  mockViewState.layout = 'grid'
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: false, media: query,
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
  }))
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('Flatten Folders', () => {
  it.each(['grid', 'list'])('labels each asset from a folder below with its path (%s)', (layout) => {
    mockViewState.layout = layout
    renderGrid()
    expect(screen.getByTitle('Day 1')).toBeTruthy()
    expect(screen.getByTitle('Day 1 / Takes')).toBeTruthy()
    // The folder on screen needs no label.
    expect(screen.queryByTitle('Shots')).toBeNull()
  })

  it('shows folder cards and no paths when off', () => {
    mockViewState.flattenFolders = false
    renderGrid()
    expect(screen.queryByTitle('Day 1 / Takes')).toBeNull()
    expect(screen.getAllByText('Day 1').length).toBeGreaterThan(0)
  })
})
