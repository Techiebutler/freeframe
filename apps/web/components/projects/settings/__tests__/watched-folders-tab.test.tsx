import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { SWRConfig } from 'swr'
import type { MediaBrowseResponse, WatchedFolder, WatchedFoldersResponse } from '@/types'

const { api } = vi.hoisted(() => ({
  api: { get: vi.fn(), patch: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
}))
vi.mock('@/lib/api', async (orig) => ({ ...(await orig<typeof import('@/lib/api')>()), api }))

import { ApiError } from '@/lib/api'
import { ProjectWatchedFoldersTab } from '../watched-folders-tab'
import { useAuthStore } from '@/stores/auth-store'

// jsdom has no ResizeObserver, and Radix measures with it in layout effects.
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as unknown as typeof ResizeObserver

// The Watched folders tab lists the media folders whose new videos are imported
// into the project. Owners add, pause and remove them; an instance admin also
// sets the limit that keeps the project to one part of the media source.

const LIST = '/projects/p1/watched-folders'

const TREE: Record<string, string[]> = { '': ['Clients', 'Music'], Clients: ['Acme', 'Zed'], 'Clients/Acme': ['Exports'] }

function browse(path: string): MediaBrowseResponse {
  return {
    path,
    root_path: '',
    parent_path: path ? path.split('/').slice(0, -1).join('/') : null,
    entries: (TREE[path] ?? []).map((name) => ({ name, path: path ? `${path}/${name}` : name })),
    truncated: false,
  }
}

function folder(fields: Partial<WatchedFolder> & Pick<WatchedFolder, 'id' | 'path'>): WatchedFolder {
  return {
    project_id: 'p1',
    enabled: true,
    include_subfolders: false,
    storage_mode: 'link',
    error: null,
    last_scan_at: null,
    last_import_error: null,
    kept_copy_reason: null,
    counts: { pending: 0, importing: 0, imported: 0, failed: 0, copied: 0 },
    created_at: '2026-01-01T00:00:00Z',
    ...fields,
  }
}

const minutesAgo = (n: number) => new Date(Date.now() - n * 60_000).toISOString()

let state: WatchedFoldersResponse

function serve() {
  api.get.mockReset().mockImplementation(async (url: string) => {
    if (url === LIST) return JSON.parse(JSON.stringify(state))
    if (url.startsWith(`${LIST}/browse`)) return browse(new URL(url, 'http://localhost').searchParams.get('path') ?? '')
    throw new Error(`unexpected GET ${url}`)
  })
}

function renderTab() {
  return render(
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0, shouldRetryOnError: false }}>
      <ProjectWatchedFoldersTab projectId="p1" />
    </SWRConfig>,
  )
}

const user = () => userEvent.setup({ pointerEventsCheck: 0 })
const rowOf = (path: string) => screen.getByRole('switch', { name: `Watch ${path}` }).closest('li') as HTMLElement
const waitForList = () => screen.findByRole('list', { name: 'Watched folders' })

beforeEach(() => {
  state = {
    root_available: true,
    scope_path: null,
    folders: [
      folder({
        id: 'f1',
        path: 'Clients/Acme/Exports',
        storage_mode: 'copy',
        last_scan_at: minutesAgo(5),
        counts: { imported: 12, pending: 2, importing: 1, failed: 1, copied: 0 },
        last_import_error: 'Clients/Acme/Exports/cut.mp4: storage limit reached',
      }),
      folder({ id: 'f2', path: 'Music', enabled: false }),
    ],
  }
  useAuthStore.setState({ isSuperAdmin: false })
  serve()
  api.post.mockReset().mockImplementation(
    async (_url: string, body: { path: string; include_subfolders: boolean; storage_mode: WatchedFolder['storage_mode'] }) => {
      const created = folder({
        id: `f${state.folders.length + 10}`,
        path: body.path,
        include_subfolders: body.include_subfolders,
        storage_mode: body.storage_mode,
      })
      state = { ...state, folders: [...state.folders, created] }
      return created
    },
  )
  api.patch.mockReset().mockImplementation(async (url: string, body: Partial<WatchedFolder>) => {
    const id = url.split('/').pop()
    state = { ...state, folders: state.folders.map((f) => (f.id === id ? { ...f, ...body } : f)) }
    return state.folders.find((f) => f.id === id)
  })
  api.delete.mockReset().mockImplementation(async (url: string) => {
    const id = url.split('/').pop()
    state = { ...state, folders: state.folders.filter((f) => f.id !== id) }
  })
  api.put.mockReset().mockImplementation(async (_url: string, body: { path: string | null }) => {
    state = { ...state, scope_path: body.path }
    return { scope_path: body.path }
  })
})

afterEach(() => {
  vi.useRealTimers()
  useAuthStore.setState({ isSuperAdmin: false })
})

describe('the folder list', () => {
  it('lists each folder with its state, counts and last scan', async () => {
    state.folders.push(folder({ id: 'f3', path: 'Gone', error: 'This folder is no longer on the server.' }))
    renderTab()
    expect(within(await waitForList()).getAllByRole('listitem')).toHaveLength(3)

    const acme = within(rowOf('Clients/Acme/Exports'))
    // Named by its last segment, with the whole path muted underneath.
    expect(acme.getByText('Exports')).toBeInTheDocument()
    expect(acme.getByText('Clients/Acme/Exports')).toBeInTheDocument()
    expect(acme.getByText('Watching')).toBeInTheDocument()
    expect(acme.getByText('12 imported · 2 waiting · 1 importing · 1 retrying')).toBeInTheDocument()
    expect(acme.getByText('Last scan: 5 minutes ago')).toBeInTheDocument()
    expect(acme.getByText('Clients/Acme/Exports/cut.mp4: storage limit reached')).toBeInTheDocument()

    const music = within(rowOf('Music'))
    expect(music.getByText('Paused')).toBeInTheDocument()
    expect(music.getByText('Nothing linked yet')).toBeInTheDocument()
    expect(music.getByText('Not scanned yet')).toBeInTheDocument()

    // Each folder says whether its videos are linked from the server or copied.
    expect(acme.getByText('Copied')).toBeInTheDocument()
    expect(music.getByText('Linked')).toBeInTheDocument()

    // A folder that cannot be read says why, in place of "Watching".
    const gone = within(rowOf('Gone'))
    expect(gone.getByText('This folder is no longer on the server.')).toBeInTheDocument()
    expect(gone.queryByText('Watching')).toBeNull()
  })

  it('leaves the zero counts out', async () => {
    state.folders = [
      folder({ id: 'f5', path: 'Done', storage_mode: 'copy', counts: { imported: 3, pending: 0, importing: 0, failed: 0, copied: 0 } }),
      folder({ id: 'f6', path: 'Busy', counts: { imported: 0, pending: 0, importing: 2, failed: 0, copied: 0 } }),
    ]
    renderTab()
    expect(await screen.findByText('3 imported')).toBeInTheDocument()
    expect(screen.getByText('2 adding')).toBeInTheDocument()
  })

  it('names the counts of a linked folder after what happens to its files', async () => {
    state.folders = [
      folder({ id: 'f7', path: 'Linked', counts: { imported: 4, pending: 1, importing: 0, failed: 1, copied: 0 } }),
    ]
    renderTab()
    expect(await screen.findByText('4 linked · 1 waiting · 1 retrying')).toBeInTheDocument()
  })

  it('counts the copies a linked folder still stores apart, and says why one stays a copy', async () => {
    state.folders = [
      folder({
        id: 'f8',
        path: 'Switched',
        counts: { imported: 5, pending: 0, importing: 0, failed: 0, copied: 2 },
        kept_copy_reason: 'Switched/master.mov: Kept as a copy: A browser cannot play prores video as it is.',
      }),
      folder({
        id: 'f9',
        path: 'Copies',
        storage_mode: 'copy',
        counts: { imported: 3, pending: 0, importing: 0, failed: 0, copied: 3 },
      }),
    ]
    renderTab()
    await waitForList()
    const switched = within(rowOf('Switched'))
    expect(switched.getByText('3 linked · 2 still stored as copies')).toBeInTheDocument()
    expect(
      switched.getByText('Switched/master.mov: Kept as a copy: A browser cannot play prores video as it is.'),
    ).toBeInTheDocument()
    expect(within(rowOf('Copies')).getByText('3 imported')).toBeInTheDocument()
  })

  it('calls the top of the media source by its name, not by an empty path', async () => {
    state.folders = [folder({ id: 'f9', path: '' })]
    renderTab()
    const row = within((await screen.findByRole('switch', { name: 'Watch Media source' })).closest('li') as HTMLElement)
    expect(row.getByText('Media source')).toBeInTheDocument()
    expect(row.getByText('Top level of the media source')).toBeInTheDocument()
    expect(row.getByRole('checkbox', { name: 'Include subfolders for Media source' })).toBeInTheDocument()
  })

  it('explains how files must arrive and what is never touched', async () => {
    renderTab()
    await waitForList()
    expect(screen.getByRole('heading', { name: 'Watched folders' })).toBeInTheDocument()
    expect(screen.getByText(/under a temporary name/)).toHaveTextContent(/never modified or deleted/)
    expect(screen.getByText(/under a temporary name/)).toHaveTextContent(/keeps the media already added/)
    expect(screen.getByText(/under a temporary name/)).toHaveTextContent(/plays them straight from the server/)
  })

  it('invites you to add a first folder', async () => {
    state.folders = []
    renderTab()
    expect(await screen.findByText('No watched folders yet')).toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'Watched folders' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Add folder' })).toBeEnabled()
  })

  it('says when no media source is mounted, and cannot add a folder', async () => {
    state = { root_available: false, scope_path: null, folders: [] }
    renderTab()
    expect(await screen.findByText(/No media source is mounted on the server yet/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Add folder' })).toBeDisabled()
    expect(screen.queryByText('No watched folders yet')).toBeNull()
  })

  it('shows a loading state', () => {
    api.get.mockImplementation(() => new Promise(() => {}))
    renderTab()
    expect(screen.getByRole('status', { name: 'Loading watched folders' })).toBeInTheDocument()
  })

  it('says when the folders cannot be loaded, and Retry tries again', async () => {
    api.get.mockRejectedValueOnce(new ApiError(403, 'Only the project owner can manage watched folders'))
    renderTab()
    expect(
      await screen.findByText('Watched folders could not be loaded: Only the project owner can manage watched folders'),
    ).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await waitForList()).toBeInTheDocument()
  })

  it('keeps the list when a refresh fails, and says so', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'], shouldAdvanceTime: true })
    renderTab()
    await waitForList()
    api.get.mockRejectedValue(new ApiError(503, 'The server is busy.'))
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000)
    })
    expect(await screen.findByText('The list could not be refreshed: The server is busy.')).toBeInTheDocument()
    expect(screen.getByRole('list', { name: 'Watched folders' })).toBeInTheDocument()

    serve()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(screen.queryByText(/could not be refreshed/)).toBeNull())
  })

  it('reads the list again every 15 seconds, so the counts follow the imports', async () => {
    // The clock keeps running by itself so Testing Library's own timers still fire.
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'], shouldAdvanceTime: true })
    renderTab()
    expect(await screen.findByText('12 imported · 2 waiting · 1 importing · 1 retrying')).toBeInTheDocument()

    state = {
      ...state,
      folders: state.folders.map((f) =>
        f.id === 'f1' ? { ...f, counts: { imported: 15, pending: 0, importing: 0, failed: 0, copied: 0 } } : f,
      ),
    }
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000)
    })
    expect(await screen.findByText('15 imported')).toBeInTheDocument()
  })
})

describe('adding a folder', () => {
  it('browses to a folder, selects it, and lists it', async () => {
    renderTab()
    await waitForList()
    await user().click(screen.getByRole('button', { name: 'Add folder' }))
    const dialog = await screen.findByRole('dialog', { name: 'Add a watched folder' })
    await user().click(await within(dialog).findByRole('button', { name: 'Clients' }))
    await user().click(await within(dialog).findByRole('button', { name: 'Acme' }))
    await within(dialog).findByRole('button', { name: 'Exports' })
    await user().click(within(dialog).getByRole('button', { name: 'Select this folder' }))

    expect(api.post).toHaveBeenCalledWith(LIST, { path: 'Clients/Acme', include_subfolders: false, storage_mode: 'link' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(await screen.findByRole('switch', { name: 'Watch Clients/Acme' })).toBeInTheDocument()
    // An owner browses what the project may use, never the whole media source.
    expect(api.get.mock.calls.some(([url]) => String(url).includes('whole_root'))).toBe(false)
  })

  it('sends Include subfolders when it is ticked', async () => {
    renderTab()
    await waitForList()
    await user().click(screen.getByRole('button', { name: 'Add folder' }))
    const dialog = await screen.findByRole('dialog', { name: 'Add a watched folder' })
    await user().click(await within(dialog).findByRole('button', { name: 'Music' }))
    await within(dialog).findByText('No subfolders')
    const box = within(dialog).getByRole('checkbox', { name: 'Include subfolders' })
    expect(box).not.toBeChecked()
    await user().click(box)
    await user().click(within(dialog).getByRole('button', { name: 'Select this folder' }))

    expect(api.post).toHaveBeenCalledWith(LIST, { path: 'Music', include_subfolders: true, storage_mode: 'link' })
  })

  it('links the videos unless Copy is chosen', async () => {
    renderTab()
    await waitForList()
    await user().click(screen.getByRole('button', { name: 'Add folder' }))
    const dialog = await screen.findByRole('dialog', { name: 'Add a watched folder' })
    await user().click(await within(dialog).findByRole('button', { name: 'Clients' }))
    await within(dialog).findByRole('button', { name: 'Acme' })
    expect(within(dialog).getByRole('radio', { name: 'Link, without copying' })).toBeChecked()
    expect(within(dialog).getByRole('radio', { name: 'Copy into FreeFrame storage' })).not.toBeChecked()
    await user().click(within(dialog).getByRole('radio', { name: 'Copy into FreeFrame storage' }))
    await user().click(within(dialog).getByRole('button', { name: 'Select this folder' }))

    expect(api.post).toHaveBeenCalledWith(LIST, { path: 'Clients', include_subfolders: false, storage_mode: 'copy' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(within(rowOf('Clients')).getByText('Copied')).toBeInTheDocument()
  })

  it('shows the reason in the dialog when the folder is refused, and keeps it open', async () => {
    api.post.mockRejectedValueOnce(
      new ApiError(409, 'This folder is already watched, or overlaps another watched folder of this project.'),
    )
    renderTab()
    await waitForList()
    await user().click(screen.getByRole('button', { name: 'Add folder' }))
    const dialog = await screen.findByRole('dialog', { name: 'Add a watched folder' })
    await within(dialog).findByRole('button', { name: 'Clients' })
    await user().click(within(dialog).getByRole('button', { name: 'Select this folder' }))

    expect(
      await within(dialog).findByText('This folder is already watched, or overlaps another watched folder of this project.'),
    ).toBeInTheDocument()
    expect(screen.getByRole('dialog', { name: 'Add a watched folder' })).toBeInTheDocument()
    expect(state.folders).toHaveLength(2)
  })
})

describe('changing a folder', () => {
  it('pauses and resumes a folder', async () => {
    renderTab()
    const watch = await screen.findByRole('switch', { name: 'Watch Clients/Acme/Exports' })
    expect(watch).toBeChecked()
    await user().click(watch)
    expect(api.patch).toHaveBeenCalledTimes(1)
    expect(api.patch).toHaveBeenCalledWith(`${LIST}/f1`, { enabled: false })
    expect(await within(rowOf('Clients/Acme/Exports')).findByText('Paused')).toBeInTheDocument()
    expect(screen.getByRole('switch', { name: 'Watch Clients/Acme/Exports' })).not.toBeChecked()

    await user().click(screen.getByRole('switch', { name: 'Watch Music' }))
    expect(api.patch).toHaveBeenCalledWith(`${LIST}/f2`, { enabled: true })
    expect(await within(rowOf('Music')).findByText('Watching')).toBeInTheDocument()
  })

  it('turns Include subfolders on and off', async () => {
    renderTab()
    const name = 'Include subfolders for Clients/Acme/Exports'
    await user().click(await screen.findByRole('checkbox', { name }))
    expect(api.patch).toHaveBeenLastCalledWith(`${LIST}/f1`, { include_subfolders: true })
    await waitFor(() => expect(screen.getByRole('checkbox', { name })).toBeChecked())

    await user().click(screen.getByRole('checkbox', { name }))
    expect(api.patch).toHaveBeenLastCalledWith(`${LIST}/f1`, { include_subfolders: false })
    await waitFor(() => expect(screen.getByRole('checkbox', { name })).not.toBeChecked())
  })

  it('shows the value asked for while saving, then puts the old one back with the reason when refused', async () => {
    let refuse: (err: Error) => void = () => {}
    api.patch.mockImplementationOnce(() => new Promise((_resolve, reject) => { refuse = reject }))
    renderTab()
    const name = 'Include subfolders for Clients/Acme/Exports'
    await user().click(await screen.findByRole('checkbox', { name }))
    expect(screen.getByRole('checkbox', { name })).toBeChecked()
    expect(screen.getByRole('checkbox', { name })).toBeDisabled()
    expect(screen.getByRole('switch', { name: 'Watch Clients/Acme/Exports' })).toBeDisabled()

    await act(async () => refuse(new ApiError(409, 'This folder would overlap another watched folder of the project.')))
    const row = within(rowOf('Clients/Acme/Exports'))
    expect(await row.findByRole('alert')).toHaveTextContent('This folder would overlap another watched folder of the project.')
    expect(screen.getByRole('checkbox', { name })).not.toBeChecked()
    expect(screen.getByRole('checkbox', { name })).toBeEnabled()
  })

  it('keeps a paused folder paused when the change is refused', async () => {
    api.patch.mockRejectedValueOnce(new ApiError(404, 'Watched folder not found'))
    renderTab()
    await user().click(await screen.findByRole('switch', { name: 'Watch Music' }))
    expect(await within(rowOf('Music')).findByText('Watched folder not found')).toBeInTheDocument()
    expect(screen.getByRole('switch', { name: 'Watch Music' })).not.toBeChecked()
    expect(within(rowOf('Music')).getByText('Paused')).toBeInTheDocument()
  })
})

describe('switching the mode of a folder', () => {
  it('asks first, says what happens to the copies, then links a copied folder', async () => {
    renderTab()
    await user().click(await screen.findByRole('button', { name: 'Switch to link for Clients/Acme/Exports' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('Link Clients/Acme/Exports instead of copying it?')).toBeInTheDocument()
    expect(within(dialog).getByText(/their copies are deleted from FreeFrame storage/)).toBeInTheDocument()
    expect(within(dialog).getByText(/A video a browser cannot play as it is stays a copy/)).toBeInTheDocument()
    expect(api.patch).not.toHaveBeenCalled()

    await user().click(within(dialog).getByRole('button', { name: 'Switch to link' }))
    expect(api.patch).toHaveBeenCalledWith(`${LIST}/f1`, { storage_mode: 'link' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    const row = within(rowOf('Clients/Acme/Exports'))
    expect(await row.findByText('Linked')).toBeInTheDocument()
    expect(row.getByRole('button', { name: 'Switch to copy for Clients/Acme/Exports' })).toBeInTheDocument()
  })

  it('copies a linked folder, saying that what is linked stays linked', async () => {
    renderTab()
    await user().click(await screen.findByRole('button', { name: 'Switch to copy for Music' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('Copy Music into FreeFrame storage?')).toBeInTheDocument()
    expect(within(dialog).getByText(/Videos already linked stay linked/)).toBeInTheDocument()

    await user().click(within(dialog).getByRole('button', { name: 'Switch to copy' }))
    expect(api.patch).toHaveBeenCalledWith(`${LIST}/f2`, { storage_mode: 'copy' })
    expect(await within(rowOf('Music')).findByText('Copied')).toBeInTheDocument()
  })

  it('keeps the dialog open with the reason when it fails, and changes nothing when cancelled', async () => {
    api.patch.mockRejectedValueOnce(new ApiError(403, 'Requires owner role or higher'))
    renderTab()
    await user().click(await screen.findByRole('button', { name: 'Switch to copy for Music' }))
    const dialog = await screen.findByRole('dialog')
    await user().click(within(dialog).getByRole('button', { name: 'Switch to copy' }))
    expect(await within(dialog).findByText('Requires owner role or higher')).toBeInTheDocument()

    await user().click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(within(rowOf('Music')).getByText('Linked')).toBeInTheDocument()
    expect(api.patch).toHaveBeenCalledTimes(1)
  })
})

describe('removing a folder', () => {
  it('asks first, says what stays, then removes', async () => {
    renderTab()
    await user().click(await screen.findByRole('button', { name: 'Remove Clients/Acme/Exports' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('Remove Clients/Acme/Exports?')).toBeInTheDocument()
    expect(within(dialog).getByText(/Media already added stays in the project/)).toBeInTheDocument()
    expect(api.delete).not.toHaveBeenCalled()

    await user().click(within(dialog).getByRole('button', { name: 'Remove' }))
    expect(api.delete).toHaveBeenCalledWith(`${LIST}/f1`)
    await waitFor(() => expect(screen.queryByRole('switch', { name: 'Watch Clients/Acme/Exports' })).toBeNull())
    expect(screen.getByRole('switch', { name: 'Watch Music' })).toBeInTheDocument()
  })

  it('keeps the dialog open with the reason when it fails', async () => {
    api.delete.mockRejectedValueOnce(new ApiError(404, 'Watched folder not found'))
    renderTab()
    await user().click(await screen.findByRole('button', { name: 'Remove Music' }))
    const dialog = await screen.findByRole('dialog')
    await user().click(within(dialog).getByRole('button', { name: 'Remove' }))
    expect(await within(dialog).findByText('Watched folder not found')).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('removes nothing when cancelled', async () => {
    renderTab()
    await user().click(await screen.findByRole('button', { name: 'Remove Music' }))
    await user().click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(api.delete).not.toHaveBeenCalled()
  })
})

describe('the folder access limit', () => {
  const sectionOf = async () =>
    (await screen.findByRole('heading', { name: 'Folder access limit' })).closest('section') as HTMLElement

  it('is for instance admins: an owner only reads it', async () => {
    state = { ...state, scope_path: 'Clients' }
    renderTab()
    await waitForList()
    expect(screen.queryByRole('heading', { name: 'Folder access limit' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Change limit' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Remove limit' })).toBeNull()
    expect(screen.getByRole('note')).toHaveTextContent('Folders are limited to Clients')
  })

  it('says nothing to an owner when there is no limit', async () => {
    renderTab()
    await waitForList()
    expect(screen.queryByRole('note')).toBeNull()
  })

  it('shows an instance admin the limit, and changes it through the picker over the whole media source', async () => {
    useAuthStore.setState({ isSuperAdmin: true })
    renderTab()
    const section = await sectionOf()
    expect(within(section).getByText('Whole media source')).toBeInTheDocument()
    expect(within(section).queryByRole('button', { name: 'Remove limit' })).toBeNull()
    expect(screen.queryByRole('note')).toBeNull()

    await user().click(within(section).getByRole('button', { name: 'Change limit' }))
    const dialog = await screen.findByRole('dialog', { name: 'Limit folder access' })
    await user().click(await within(dialog).findByRole('button', { name: 'Clients' }))
    await within(dialog).findByRole('button', { name: 'Acme' })
    expect(api.get).toHaveBeenLastCalledWith(`${LIST}/browse?path=Clients&whole_root=true`)
    expect(within(dialog).queryByRole('checkbox')).toBeNull()
    await user().click(within(dialog).getByRole('button', { name: 'Limit to this folder' }))

    expect(api.put).toHaveBeenCalledWith(`${LIST}/scope`, { path: 'Clients' })
    await waitFor(() => expect(within(section).getByText('Clients')).toBeInTheDocument())
    expect(within(section).getByRole('button', { name: 'Remove limit' })).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })

  it('treats the top of the media source as no limit at all', async () => {
    useAuthStore.setState({ isSuperAdmin: true })
    state = { ...state, scope_path: 'Clients' }
    renderTab()
    const section = await sectionOf()
    await user().click(within(section).getByRole('button', { name: 'Change limit' }))
    const dialog = await screen.findByRole('dialog', { name: 'Limit folder access' })
    await within(dialog).findByRole('button', { name: 'Clients' })
    await user().click(within(dialog).getByRole('button', { name: 'Limit to this folder' }))

    expect(api.put).toHaveBeenCalledWith(`${LIST}/scope`, { path: null })
    await waitFor(() => expect(within(section).getByText('Whole media source')).toBeInTheDocument())
  })

  it('removes the limit', async () => {
    useAuthStore.setState({ isSuperAdmin: true })
    state = { ...state, scope_path: 'Clients/Acme' }
    renderTab()
    const section = await sectionOf()
    expect(within(section).getByText('Clients/Acme')).toBeInTheDocument()

    await user().click(within(section).getByRole('button', { name: 'Remove limit' }))
    expect(api.put).toHaveBeenCalledWith(`${LIST}/scope`, { path: null })
    await waitFor(() => expect(within(section).getByText('Whole media source')).toBeInTheDocument())
    expect(within(section).queryByRole('button', { name: 'Remove limit' })).toBeNull()
  })

  it('shows why removing the limit failed', async () => {
    useAuthStore.setState({ isSuperAdmin: true })
    state = { ...state, scope_path: 'Clients/Acme' }
    api.put.mockRejectedValueOnce(new ApiError(403, 'Only instance admins can change the folder limit'))
    renderTab()
    const section = await sectionOf()
    await user().click(within(section).getByRole('button', { name: 'Remove limit' }))
    expect(await within(section).findByRole('alert')).toHaveTextContent('Only instance admins can change the folder limit')
    expect(within(section).getByText('Clients/Acme')).toBeInTheDocument()
  })

  it('cannot be changed while no media source is mounted', async () => {
    useAuthStore.setState({ isSuperAdmin: true })
    state = { root_available: false, scope_path: null, folders: [] }
    renderTab()
    expect(within(await sectionOf()).getByRole('button', { name: 'Change limit' })).toBeDisabled()
  })
})
