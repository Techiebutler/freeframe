import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { SWRConfig } from 'swr'
import type { ComponentProps } from 'react'
import type { MediaBrowseResponse } from '@/types'

const { api } = vi.hoisted(() => ({ api: { get: vi.fn() } }))
vi.mock('@/lib/api', async (orig) => ({ ...(await orig<typeof import('@/lib/api')>()), api }))

import { ApiError } from '@/lib/api'
import { MediaFolderPicker } from '../media-folder-picker'

// jsdom has no ResizeObserver, and Radix measures with it in layout effects.
globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as unknown as typeof ResizeObserver

// The picker walks the media source one folder at a time and selects the folder
// it is in. It speaks only in paths relative to the media source.

const BROWSE = '/projects/p1/watched-folders/browse'
const FOLDERS = ['Clients', 'Clients/Acme', 'Clients/Acme/Exports', 'Clients/Acme/Raw', 'Clients/Zed', 'Music']

/** What the server says about a folder: its immediate sub-folders, and the topmost folder the caller may open. */
function listing(path: string, rootPath = ''): MediaBrowseResponse {
  const prefix = path ? `${path}/` : ''
  const entries = FOLDERS.filter((f) => f.startsWith(prefix) && f.length > prefix.length && !f.slice(prefix.length).includes('/'))
    .map((f) => ({ name: f.slice(prefix.length), path: f }))
  return {
    path,
    root_path: rootPath,
    parent_path: path === rootPath ? null : path.split('/').slice(0, -1).join('/'),
    entries,
    truncated: false,
  }
}

const askedPath = (url: string) => new URL(url, 'http://localhost').searchParams.get('path')

type Props = Partial<ComponentProps<typeof MediaFolderPicker>>

function setup(props: Props = {}) {
  const cache = new Map()
  const onOpenChange = vi.fn()
  const onSelect = vi.fn().mockResolvedValue(undefined)
  const picker = (extra: Props = {}) => (
    <SWRConfig value={{ provider: () => cache, dedupingInterval: 0, shouldRetryOnError: false }}>
      <MediaFolderPicker open onOpenChange={onOpenChange} projectId="p1" onSelect={onSelect} {...props} {...extra} />
    </SWRConfig>
  )
  return { ...render(picker()), picker, onOpenChange, onSelect }
}

const user = () => userEvent.setup({ pointerEventsCheck: 0 })
const crumbs = () => screen.getByRole('navigation', { name: 'Folder path' })
const selectButton = () => screen.getByRole('button', { name: 'Select this folder' })

beforeEach(() => {
  api.get.mockReset().mockImplementation(async (url: string) => listing(askedPath(url) ?? ''))
})

describe('browsing', () => {
  it('starts at the top of the media source, asking for no path', async () => {
    setup()
    const list = await screen.findByRole('list', { name: 'Subfolders' })
    expect(within(list).getAllByRole('button').map((b) => b.textContent)).toEqual(['Clients', 'Music'])
    expect(api.get).toHaveBeenCalledTimes(1)
    expect(api.get).toHaveBeenCalledWith(BROWSE)
    // The current folder is named, but is not a link to itself.
    expect(within(crumbs()).getByText('Media source')).toHaveAttribute('aria-current', 'page')
    expect(within(crumbs()).queryByRole('button')).toBeNull()
  })

  it('goes down into a folder and back up through the breadcrumb', async () => {
    setup()
    await user().click(await screen.findByRole('button', { name: 'Clients' }))
    await user().click(await screen.findByRole('button', { name: 'Acme' }))
    expect(await screen.findByRole('button', { name: 'Exports' })).toBeInTheDocument()
    expect(api.get).toHaveBeenLastCalledWith(`${BROWSE}?path=Clients%2FAcme`)
    expect(within(crumbs()).getAllByRole('button').map((b) => b.textContent)).toEqual(['Media source', 'Clients'])
    expect(within(crumbs()).getByText('Acme')).toHaveAttribute('aria-current', 'page')

    await user().click(within(crumbs()).getByRole('button', { name: 'Clients' }))
    expect(await screen.findByRole('button', { name: 'Zed' })).toBeInTheDocument()
    expect(within(crumbs()).getByText('Clients')).toHaveAttribute('aria-current', 'page')

    await user().click(within(crumbs()).getByRole('button', { name: 'Media source' }))
    expect(await screen.findByRole('button', { name: 'Music' })).toBeInTheDocument()
    expect(api.get).toHaveBeenLastCalledWith(`${BROWSE}?path=`)
  })

  it('stops at the limit of a limited project: nothing above it is shown', async () => {
    api.get.mockImplementation(async (url: string) => listing(askedPath(url) ?? 'Clients/Acme', 'Clients/Acme'))
    setup()
    await screen.findByRole('button', { name: 'Exports' })
    expect(within(crumbs()).getByText('Acme')).toHaveAttribute('aria-current', 'page')
    expect(within(crumbs()).queryByText('Media source')).toBeNull()
    expect(within(crumbs()).queryByText('Clients')).toBeNull()

    await user().click(screen.getByRole('button', { name: 'Exports' }))
    expect(await screen.findByText('No subfolders')).toBeInTheDocument()
    expect(within(crumbs()).getAllByRole('button').map((b) => b.textContent)).toEqual(['Acme'])

    await user().click(within(crumbs()).getByRole('button', { name: 'Acme' }))
    expect(await screen.findByRole('button', { name: 'Raw' })).toBeInTheDocument()
    expect(api.get).toHaveBeenLastCalledWith(`${BROWSE}?path=Clients%2FAcme`)
  })

  it('asks for the whole media source only in whole-root mode', async () => {
    setup({ wholeRoot: true })
    await user().click(await screen.findByRole('button', { name: 'Clients' }))
    await screen.findByRole('button', { name: 'Acme' })
    expect(api.get.mock.calls.map(([url]) => url)).toEqual([
      `${BROWSE}?whole_root=true`,
      `${BROWSE}?path=Clients&whole_root=true`,
    ])
  })

  it('shows a loading state, and cannot select until a folder is listed', async () => {
    let listed: (value: MediaBrowseResponse) => void = () => {}
    api.get.mockImplementation(() => new Promise<MediaBrowseResponse>((resolve) => { listed = resolve }))
    setup()
    expect(await screen.findByRole('status', { name: 'Loading folders' })).toBeInTheDocument()
    expect(selectButton()).toBeDisabled()

    await act(async () => listed(listing('')))
    expect(await screen.findByRole('list', { name: 'Subfolders' })).toBeInTheDocument()
    expect(screen.queryByRole('status', { name: 'Loading folders' })).toBeNull()
    expect(selectButton()).toBeEnabled()
  })

  it('says when a folder has no subfolders, and still lets you select it', async () => {
    api.get.mockImplementation(async () => listing('Music'))
    const { onSelect } = setup()
    expect(await screen.findByText('No subfolders')).toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'Subfolders' })).toBeNull()
    await user().click(selectButton())
    expect(onSelect).toHaveBeenCalledWith('Music', false)
  })

  it('says when the list is cut short', async () => {
    api.get.mockImplementation(async () => ({ ...listing(''), truncated: true }))
    setup()
    expect(await screen.findByText(/Only the first subfolders are listed/)).toBeInTheDocument()
  })

  it('reads nothing while it is closed', () => {
    setup({ open: false })
    expect(api.get).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})

describe('when a folder cannot be listed', () => {
  it('shows why the top failed, and Retry tries again', async () => {
    api.get.mockRejectedValueOnce(new ApiError(503, 'No media source is mounted on the server.'))
    setup()
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('No media source is mounted on the server.')
    expect(screen.queryByRole('navigation', { name: 'Folder path' })).toBeNull()
    expect(selectButton()).toBeDisabled()

    await user().click(within(alert).getByRole('button', { name: 'Retry' }))
    expect(await screen.findByRole('button', { name: 'Music' })).toBeInTheDocument()
    expect(screen.queryByRole('alert')).toBeNull()
    expect(selectButton()).toBeEnabled()
  })

  it('keeps the breadcrumb for a folder that cannot be opened, so you can go back', async () => {
    api.get.mockImplementation(async (url: string) => {
      const path = askedPath(url) ?? ''
      if (path === 'Clients') throw new ApiError(404, 'This folder no longer exists.')
      return listing(path)
    })
    setup()
    await user().click(await screen.findByRole('button', { name: 'Clients' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('This folder no longer exists.')
    expect(within(crumbs()).getByText('Clients')).toHaveAttribute('aria-current', 'page')
    expect(selectButton()).toBeDisabled()

    await user().click(within(crumbs()).getByRole('button', { name: 'Media source' }))
    expect(await screen.findByRole('button', { name: 'Music' })).toBeInTheDocument()
    expect(screen.queryByRole('alert')).toBeNull()
  })
})

describe('selecting', () => {
  it('selects the folder it is in, and closes once that is taken', async () => {
    const { onSelect, onOpenChange } = setup()
    await user().click(await screen.findByRole('button', { name: 'Clients' }))
    await screen.findByRole('button', { name: 'Acme' })
    await user().click(selectButton())
    expect(onSelect).toHaveBeenCalledWith('Clients', false)
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false))
  })

  it('names the confirm button as asked', async () => {
    setup({ confirmLabel: 'Limit to this folder', title: 'Limit folder access' })
    await screen.findByRole('list', { name: 'Subfolders' })
    expect(screen.getByRole('dialog', { name: 'Limit folder access' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Limit to this folder' })).toBeEnabled()
    expect(screen.queryByRole('button', { name: 'Select this folder' })).toBeNull()
  })

  it('offers Include subfolders only when asked to, unchecked until ticked', async () => {
    const view = setup()
    await screen.findByRole('list', { name: 'Subfolders' })
    expect(screen.queryByRole('checkbox')).toBeNull()
    view.unmount()

    const { onSelect } = setup({ showIncludeSubfolders: true })
    await user().click(await screen.findByRole('button', { name: 'Clients' }))
    await screen.findByRole('button', { name: 'Acme' })
    const box = screen.getByRole('checkbox', { name: 'Include subfolders' })
    expect(box).not.toBeChecked()
    await user().click(box)
    await user().click(selectButton())
    expect(onSelect).toHaveBeenCalledWith('Clients', true)
  })

  it('offers the way the videos reach the project only when asked to, linked until Copy is chosen', async () => {
    const view = setup()
    await screen.findByRole('list', { name: 'Subfolders' })
    expect(screen.queryByRole('radio')).toBeNull()
    view.unmount()

    const { onSelect } = setup({ showStorageMode: true })
    await user().click(await screen.findByRole('button', { name: 'Clients' }))
    await screen.findByRole('button', { name: 'Acme' })
    expect(screen.getByRole('radio', { name: 'Link, without copying' })).toBeChecked()
    await user().click(selectButton())
    expect(onSelect).toHaveBeenLastCalledWith('Clients', false, 'link')

    await user().click(screen.getByRole('radio', { name: 'Copy into FreeFrame storage' }))
    await user().click(selectButton())
    expect(onSelect).toHaveBeenLastCalledWith('Clients', false, 'copy')
  })

  it('stays open and shows the reason when the folder is refused', async () => {
    const { onSelect, onOpenChange } = setup()
    onSelect.mockRejectedValueOnce(new ApiError(409, 'This folder is already watched by this project.'))
    await screen.findByRole('list', { name: 'Subfolders' })
    await user().click(selectButton())

    expect(await screen.findByText('This folder is already watched by this project.')).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(onOpenChange).not.toHaveBeenCalled()

    // Moving to another folder clears the message.
    await user().click(screen.getByRole('button', { name: 'Clients' }))
    await waitFor(() => expect(screen.queryByText('This folder is already watched by this project.')).toBeNull())
  })

  it('cannot be dismissed while the folder is being taken', async () => {
    const { onSelect, onOpenChange } = setup()
    let taken: () => void = () => {}
    onSelect.mockImplementationOnce(() => new Promise<void>((resolve) => { taken = resolve }))
    await screen.findByRole('list', { name: 'Subfolders' })
    await user().click(selectButton())

    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled()
    await user().keyboard('{Escape}')
    expect(onOpenChange).not.toHaveBeenCalled()

    await act(async () => taken())
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false))
  })

  it('closes on Cancel', async () => {
    const { onSelect, onOpenChange } = setup()
    await screen.findByRole('list', { name: 'Subfolders' })
    await user().click(screen.getByRole('button', { name: 'Cancel' }))
    expect(onOpenChange).toHaveBeenCalledWith(false)
    expect(onSelect).not.toHaveBeenCalled()
  })
})

describe('opening it again', () => {
  it('starts at the top each time, with Include subfolders unticked', async () => {
    const { rerender, picker } = setup({ showIncludeSubfolders: true })
    await user().click(await screen.findByRole('button', { name: 'Clients' }))
    await screen.findByRole('button', { name: 'Acme' })
    await user().click(screen.getByRole('checkbox', { name: 'Include subfolders' }))

    rerender(picker({ open: false }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    api.get.mockClear()

    rerender(picker({ open: true }))
    expect(await screen.findByRole('button', { name: 'Music' })).toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'Include subfolders' })).not.toBeChecked()
    expect(within(crumbs()).getByText('Media source')).toHaveAttribute('aria-current', 'page')
    // The listing it had is shown at once and read again behind it.
    await waitFor(() => expect(api.get).toHaveBeenLastCalledWith(BROWSE))
  })
})
