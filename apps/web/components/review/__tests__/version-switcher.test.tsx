import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  api: { delete: vi.fn(), get: vi.fn(), post: vi.fn(), put: vi.fn() },
}))

import { api, ApiError } from '@/lib/api'
import { VersionSwitcher, deleteVersionBlocker, restorableFor } from '../version-switcher'
import { useReviewStore } from '@/stores/review-store'
import type { AssetVersion, DeletedAssetVersion } from '@/types'

function makeVersion(partial: Partial<AssetVersion> & { version_number: number }): AssetVersion {
  return {
    id: `v${partial.version_number}`,
    asset_id: 'asset-1',
    processing_status: 'ready',
    created_by: 'user-1',
    created_at: '',
    deleted_at: null,
    files: [],
    ...partial,
  } as AssetVersion
}

describe('VersionSwitcher trigger status indicator (#118)', () => {
  beforeEach(() => {
    useReviewStore.getState().reset()
  })

  it('shows a processing indicator on the always-visible trigger when the newest version is still processing', () => {
    const v1 = makeVersion({ version_number: 1, processing_status: 'ready' })
    const v2 = makeVersion({ version_number: 2, processing_status: 'processing' })
    // Viewer is still on the ready v1 while v2 transcodes.
    useReviewStore.getState().setCurrentVersion(v1)

    render(<VersionSwitcher versions={[v1, v2]} />)

    // Trigger reflects the currently-viewed version...
    expect(screen.getByText('v1')).toBeInTheDocument()
    // ...and surfaces that a newer version is being processed, without opening the dropdown.
    expect(screen.getByTestId('version-status-indicator')).toBeInTheDocument()
    expect(screen.getByTestId('version-status-indicator')).toHaveTextContent(/processing/i)
  })

  it('shows an uploading indicator while the newest version is uploading', () => {
    const v1 = makeVersion({ version_number: 1, processing_status: 'ready' })
    const v2 = makeVersion({ version_number: 2, processing_status: 'uploading' })
    useReviewStore.getState().setCurrentVersion(v1)

    render(<VersionSwitcher versions={[v1, v2]} />)

    expect(screen.getByTestId('version-status-indicator')).toHaveTextContent(/uploading/i)
  })

  it('shows no processing indicator when every version is ready', () => {
    const v1 = makeVersion({ version_number: 1, processing_status: 'ready' })
    const v2 = makeVersion({ version_number: 2, processing_status: 'ready' })
    useReviewStore.getState().setCurrentVersion(v2)

    render(<VersionSwitcher versions={[v1, v2]} />)

    expect(screen.queryByTestId('version-status-indicator')).toBeNull()
  })

  it('draws the trigger text in the accent foreground, not a fixed white', () => {
    const v1 = makeVersion({ version_number: 1, processing_status: 'ready' })
    useReviewStore.getState().setCurrentVersion(v1)

    render(<VersionSwitcher versions={[v1]} />)

    const trigger = screen.getByRole('button', { name: /^v1/ })
    expect(trigger).toHaveClass('bg-accent', 'text-accent-foreground')
    expect(trigger).not.toHaveClass('text-white')
  })
})

// ─── Per-version ⋯ menu: delete and restore (#419) ───────────────────────────

const user = () => userEvent.setup({ pointerEventsCheck: 0 })

function makeDeleted(version_number: number, partial: Partial<DeletedAssetVersion> = {}): DeletedAssetVersion {
  return {
    id: `v${version_number}`,
    asset_id: 'asset-1',
    version_number,
    processing_status: 'ready',
    created_by: 'user-1',
    created_at: '',
    deleted_at: '2026-11-01T00:00:00Z',
    restorable_until: null,
    ...partial,
  }
}

async function openMenu() {
  await user().click(screen.getByRole('button', { name: /^v\d/ }))
  return screen.findByRole('menu')
}

/** Opens the ⋯ of one version and answers its submenu. */
async function openActions(n: number) {
  await user().click(await screen.findByRole('menuitem', { name: `Actions for v${n}` }))
  const menus = await screen.findAllByRole('menu')
  return menus[menus.length - 1]
}

function deletedList(rows: DeletedAssetVersion[]) {
  vi.mocked(api.get).mockResolvedValue(rows)
}

describe('VersionSwitcher ⋯ menu (#419)', () => {
  beforeEach(() => {
    useReviewStore.getState().reset()
    vi.mocked(api.delete).mockReset()
    vi.mocked(api.post).mockReset()
    vi.mocked(api.get).mockReset()
    deletedList([])
  })

  it('shows no ⋯ and asks for no deleted versions for someone who may not delete', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    render(<VersionSwitcher versions={[v1, v2]} />)

    await openMenu()

    expect(screen.queryByRole('menuitem', { name: /Actions for/ })).toBeNull()
    expect(screen.queryByText(/delete/i)).toBeNull()
    expect(api.get).not.toHaveBeenCalled()
  })

  it('gives every version of an editor its own ⋯', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    render(<VersionSwitcher versions={[v1, v2]} canDelete />)

    await openMenu()

    expect(screen.getByRole('menuitem', { name: 'Actions for v1' })).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: 'Actions for v2' })).toBeInTheDocument()
  })

  it('opening ⋯ does not switch to that version', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    render(<VersionSwitcher versions={[v1, v2]} canDelete />)

    await openMenu()
    const actions = await openActions(1)

    expect(within(actions).getByRole('menuitem', { name: 'Delete version' })).toBeInTheDocument()
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')
  })

  it('works from the keyboard: arrows reach ⋯, Right opens it, Escape closes it', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    render(<VersionSwitcher versions={[v1, v2]} canDelete />)
    const u = user()

    screen.getByRole('button', { name: /^v\d/ }).focus()
    await u.keyboard('{Enter}')
    await screen.findByRole('menu')
    // Opening from the keyboard lands on the first row, and its ⋯ comes next.
    await waitFor(() => expect(document.activeElement).toHaveTextContent('v1'))
    await u.keyboard('{ArrowDown}')
    await waitFor(() => expect(document.activeElement).toHaveAttribute('aria-label', 'Actions for v1'))
    await u.keyboard('{ArrowRight}')
    await waitFor(() => expect(document.activeElement).toHaveTextContent('Delete version'))
    // Left closes the ⋯ alone, Escape the whole menu, back to the trigger.
    await u.keyboard('{ArrowLeft}')
    await waitFor(() => expect(document.activeElement).toHaveAttribute('aria-label', 'Actions for v1'))
    expect(screen.getAllByRole('menu')).toHaveLength(1)
    await u.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
    expect(document.activeElement).toBe(screen.getByRole('button', { name: /^v\d/ }))
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')

    // And a delete chosen by Enter opens the confirmation.
    await u.keyboard('{Enter}')
    await waitFor(() => expect(document.activeElement).toHaveTextContent('v1'))
    await u.keyboard('{ArrowDown}')
    await u.keyboard('{ArrowRight}')
    await waitFor(() => expect(document.activeElement).toHaveTextContent('Delete version'))
    await u.keyboard('{Enter}')
    expect(await screen.findByRole('dialog')).toHaveTextContent('Delete v1?')
  })

  it('opens ⋯ on a click, not on hover, and closes it on a second click', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    render(<VersionSwitcher versions={[v1, v2]} canDelete />)
    const u = user()

    await openMenu()
    const dots = screen.getByRole('menuitem', { name: 'Actions for v1' })
    // Resting on the ⋯ (Radix opens a hovered submenu after 100 ms) and on
    // its row neither opens the submenu nor switches the version.
    await u.hover(dots)
    await new Promise((r) => setTimeout(r, 300))
    await u.hover(screen.getByRole('menuitem', { name: /^v1/ }))
    await u.hover(dots)
    await new Promise((r) => setTimeout(r, 300))
    expect(screen.getAllByRole('menu')).toHaveLength(1)
    expect(dots).toHaveAttribute('aria-expanded', 'false')
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')

    await u.click(dots)
    await waitFor(() => expect(screen.getAllByRole('menu')).toHaveLength(2))
    expect(screen.getByRole('menuitem', { name: 'Delete version' })).toBeInTheDocument()
    // Drifting off after the click keeps it open.
    await u.unhover(dots)
    await new Promise((r) => setTimeout(r, 300))
    expect(screen.getAllByRole('menu')).toHaveLength(2)

    await u.click(dots)
    await waitFor(() => expect(screen.getAllByRole('menu')).toHaveLength(1))
    expect(dots).toHaveAttribute('aria-expanded', 'false')
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')
  })

  it('opens ⋯ from the keyboard with Enter and Space too', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    render(<VersionSwitcher versions={[v1, v2]} canDelete />)
    const u = user()

    await openMenu()
    for (const key of ['{Enter}', ' ']) {
      screen.getByRole('menuitem', { name: 'Actions for v1' }).focus()
      await u.keyboard(key)
      await waitFor(() => expect(document.activeElement).toHaveTextContent('Delete version'))
      await u.keyboard('{ArrowLeft}')
      await waitFor(() => expect(screen.getAllByRole('menu')).toHaveLength(1))
    }
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')
  })

  it('has no menu, and so nothing to delete, when the asset has one version and none deleted', async () => {
    const v1 = makeVersion({ version_number: 1 })
    useReviewStore.getState().setCurrentVersion(v1)
    render(<VersionSwitcher versions={[v1]} canDelete />)

    await waitFor(() => expect(api.get).toHaveBeenCalledWith('/assets/asset-1/deleted-versions'))
    expect(screen.queryByText(/delete/i)).toBeNull()
    await user().click(screen.getByRole('button', { name: /^v\d/ }))
    expect(screen.queryByRole('menu')).toBeNull()
  })

  it('says in the ⋯ why Delete is refused when only an upload in flight is left beside it', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2, processing_status: 'uploading' })
    useReviewStore.getState().setCurrentVersion(v1)
    render(<VersionSwitcher versions={[v1, v2]} canDelete />)

    await openMenu()
    // A click opens it, so a tap does too: the reason needs no hover.
    const actions = await openActions(1)
    const del = within(actions).getByRole('menuitem', { name: /Delete version/ })
    expect(del).toHaveAttribute('aria-disabled', 'true')
    expect(del).toHaveTextContent('Asset needs at least 1 playable version.')

    await user().click(del)
    // Nothing to pick: no dialog, and both menus stay.
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.getAllByRole('menu')).toHaveLength(2)
  })

  it('reaches the reason with the keyboard, for the only live version', async () => {
    const v1 = makeVersion({ version_number: 1 })
    useReviewStore.getState().setCurrentVersion(v1)
    deletedList([makeDeleted(2)])
    render(<VersionSwitcher versions={[v1]} canDelete />)
    await waitFor(() => expect(api.get).toHaveBeenCalled())
    const u = user()

    screen.getByRole('button', { name: /^v\d/ }).focus()
    await u.keyboard('{Enter}')
    await screen.findByRole('menu')
    await waitFor(() => expect(document.activeElement).toHaveTextContent('v1'))
    await u.keyboard('{ArrowDown}')
    await waitFor(() => expect(document.activeElement).toHaveAttribute('aria-label', 'Actions for v1'))
    await u.keyboard('{ArrowRight}')

    await waitFor(() => expect(document.activeElement).toHaveTextContent('Asset needs at least 1 version.'))
    // The entry itself, not the menu round it: that is what is read out.
    expect(document.activeElement).toHaveAttribute('role', 'menuitem')
  })

  it('points an upload in flight at the uploads panel', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    const v3 = makeVersion({ version_number: 3, processing_status: 'uploading' })
    useReviewStore.getState().setCurrentVersion(v2)
    render(<VersionSwitcher versions={[v1, v2, v3]} canDelete />)

    await openMenu()

    expect(await openActions(3)).toHaveTextContent('Discard it in the uploads panel')
  })

  it('makes the ⋯ 44 px on touch, and the place of a missing one as wide', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2, processing_status: 'processing' })
    useReviewStore.getState().setCurrentVersion(v1)
    render(<VersionSwitcher versions={[v1, v2]} canDownload />)

    await openMenu()

    const size = ['h-8', 'w-7', '[@media(pointer:coarse)]:h-11', '[@media(pointer:coarse)]:w-11']
    expect(screen.getByRole('menuitem', { name: 'Actions for v1' })).toHaveClass(...size)
    expect(screen.getByTestId('version-actions-placeholder')).toHaveClass(...size)
  })

  it('says a failed version comes back only while its upload is stored', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2, processing_status: 'failed' })
    useReviewStore.getState().setCurrentVersion(v1)
    render(<VersionSwitcher versions={[v1, v2]} canDelete />)

    await openMenu()
    await user().click(within(await openActions(2)).getByRole('menuitem', { name: 'Delete version' }))

    const dialog = await screen.findByRole('dialog')
    expect(dialog).toHaveTextContent(
      'A version that failed can be restored only while its upload is still in storage; if it is not, this cannot be undone.')
    expect(dialog).not.toHaveTextContent('where you can restore it')
  })

  describe('says when share links move, keyed on the newest ready version', () => {
    async function dialogFor(versions: AssetVersion[], target: number) {
      useReviewStore.getState().setCurrentVersion(versions[0])
      render(<VersionSwitcher versions={versions} canDelete />)
      await openMenu()
      await user().click(within(await openActions(target)).getByRole('menuitem', { name: 'Delete version' }))
      return screen.findByRole('dialog')
    }

    it('names the move when the newest ready version goes past a failed newer one', async () => {
      const dialog = await dialogFor([
        makeVersion({ version_number: 1 }),
        makeVersion({ version_number: 2 }),
        makeVersion({ version_number: 3, processing_status: 'failed' }),
      ], 2)
      expect(dialog).toHaveTextContent('v1 becomes the latest version, also on share links that show the latest.')
    })

    it('names the move past a newer upload in flight, which the latest never counts', async () => {
      const dialog = await dialogFor([
        makeVersion({ version_number: 1 }),
        makeVersion({ version_number: 2 }),
        makeVersion({ version_number: 3, processing_status: 'uploading' }),
      ], 2)
      expect(dialog).toHaveTextContent('v1 becomes the latest version, also on share links that show the latest.')
    })

    it('names only the share links when a newer version is still processing', async () => {
      const dialog = await dialogFor([
        makeVersion({ version_number: 1 }),
        makeVersion({ version_number: 2 }),
        makeVersion({ version_number: 3, processing_status: 'processing' }),
      ], 2)
      expect(dialog).toHaveTextContent('Share links that show the latest version move to v1.')
      expect(dialog).not.toHaveTextContent('becomes the latest version')
    })

    it('says nothing about share links for a failed newest version beside a ready one', async () => {
      const dialog = await dialogFor([
        makeVersion({ version_number: 2 }),
        makeVersion({ version_number: 3, processing_status: 'failed' }),
      ], 3)
      expect(dialog).not.toHaveTextContent(/share links/i)
      expect(dialog).not.toHaveTextContent('becomes the latest version')
    })

    it('says nothing about share links for a version that is not the newest ready one', async () => {
      const dialog = await dialogFor([
        makeVersion({ version_number: 1 }),
        makeVersion({ version_number: 2 }),
      ], 1)
      expect(dialog).not.toHaveTextContent(/share links/i)
    })
  })

  it('asks before deleting, and sends nothing when cancelled', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    render(<VersionSwitcher versions={[v1, v2]} canDelete />)

    await openMenu()
    await user().click(within(await openActions(2)).getByRole('menuitem', { name: 'Delete version' }))

    const dialog = await screen.findByRole('dialog')
    expect(dialog).toHaveTextContent('Delete v2?')
    expect(dialog).toHaveTextContent('v1 becomes the latest version, also on share links')
    await user().click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(api.delete).not.toHaveBeenCalled()
    // The menu that opened the dialog is gone; the focus goes back to the switcher.
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('button', { name: /^v\d/ })))
  })

  it('deletes the shown version, moves to the new latest and lists it as deleted', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    const v3 = makeVersion({ version_number: 3 })
    useReviewStore.getState().setCurrentVersion(v3)
    vi.mocked(api.delete).mockResolvedValue({ latest_version: v2 })
    const onVersionsChanged = vi.fn()
    const onShownVersionDeleted = vi.fn()
    render(<VersionSwitcher versions={[v1, v2, v3]} canDelete onVersionsChanged={onVersionsChanged} onShownVersionDeleted={onShownVersionDeleted} />)

    await openMenu()
    await user().click(within(await openActions(3)).getByRole('menuitem', { name: 'Delete version' }))
    deletedList([makeDeleted(3)])
    await user().click(await screen.findByRole('button', { name: 'Delete version' }))

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(api.delete).toHaveBeenCalledWith('/assets/asset-1/versions/v3')
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')
    expect(onVersionsChanged).toHaveBeenCalledWith(v2)
    expect(onShownVersionDeleted).toHaveBeenCalledWith(v3, v2)
    await waitFor(() => expect(api.get).toHaveBeenCalledTimes(2))
  })

  it('deleting another version leaves the one on screen alone', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    const v3 = makeVersion({ version_number: 3 })
    useReviewStore.getState().setCurrentVersion(v2)
    vi.mocked(api.delete).mockResolvedValue({ latest_version: v3 })
    const onShownVersionDeleted = vi.fn()
    render(<VersionSwitcher versions={[v1, v2, v3]} canDelete onShownVersionDeleted={onShownVersionDeleted} />)

    await openMenu()
    await user().click(within(await openActions(1)).getByRole('menuitem', { name: 'Delete version' }))
    await user().click(await screen.findByRole('button', { name: 'Delete version' }))

    await waitFor(() => expect(api.delete).toHaveBeenCalledWith('/assets/asset-1/versions/v1'))
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')
    expect(onShownVersionDeleted).not.toHaveBeenCalled()
  })

  it('moves to the newest ready version left, past one still processing', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2, processing_status: 'processing' })
    const v3 = makeVersion({ version_number: 3 })
    useReviewStore.getState().setCurrentVersion(v3)
    // The server's latest counts a processing version as showable.
    vi.mocked(api.delete).mockResolvedValue({ latest_version: v2 })
    render(<VersionSwitcher versions={[v1, v2, v3]} canDelete />)

    await openMenu()
    await user().click(within(await openActions(3)).getByRole('menuitem', { name: 'Delete version' }))
    await user().click(await screen.findByRole('button', { name: 'Delete version' }))

    await waitFor(() => expect(useReviewStore.getState().currentVersion?.id).toBe('v1'))
  })

  it('moves to the version the server names, past one deleted in another tab', async () => {
    const v1 = makeVersion({ version_number: 1, is_current: false })
    const v2 = makeVersion({ version_number: 2, is_current: false })
    const v3 = makeVersion({ version_number: 3, is_current: true })
    useReviewStore.getState().setCurrentVersion(v3)
    // v2 is gone already; this tab still lists it. The answer has no `is_current`.
    vi.mocked(api.delete).mockResolvedValue({ latest_version: { ...v1, is_current: null } })
    const onShownVersionDeleted = vi.fn()
    render(<VersionSwitcher versions={[v1, v2, v3]} canDelete onShownVersionDeleted={onShownVersionDeleted} />)

    await openMenu()
    await user().click(within(await openActions(3)).getByRole('menuitem', { name: 'Delete version' }))
    await user().click(await screen.findByRole('button', { name: 'Delete version' }))

    await waitFor(() => expect(useReviewStore.getState().currentVersion).toEqual(v1))
    expect(onShownVersionDeleted).toHaveBeenCalledWith(v3, v1)
  })

  it('keeps the dialog open with the server\'s reason when the delete is refused', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    vi.mocked(api.delete).mockRejectedValue(
      new ApiError(409, 'This is the only version of this asset. Delete the asset instead.'),
    )
    const onVersionsChanged = vi.fn()
    render(<VersionSwitcher versions={[v1, v2]} canDelete onVersionsChanged={onVersionsChanged} />)

    await openMenu()
    await user().click(within(await openActions(2)).getByRole('menuitem', { name: 'Delete version' }))
    await user().click(await screen.findByRole('button', { name: 'Delete version' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Delete the asset instead')
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')
    expect(onVersionsChanged).not.toHaveBeenCalled()
  })
})

describe('VersionSwitcher set as current version', () => {
  beforeEach(() => {
    useReviewStore.getState().reset()
    vi.mocked(api.put).mockReset()
    vi.mocked(api.get).mockReset()
    deletedList([])
  })

  /** v1 and v2 ready, v3 processing, v4 failed; v2, the newest ready, is current. */
  function three() {
    const v1 = makeVersion({ version_number: 1, is_current: false })
    const v2 = makeVersion({ version_number: 2, is_current: true })
    const v3 = makeVersion({ version_number: 3, processing_status: 'processing', is_current: false })
    const v4 = makeVersion({ version_number: 4, processing_status: 'failed', is_current: false })
    return [v1, v2, v3, v4]
  }

  /** `three()` with v1 set as current. */
  function pinnedOnV1() {
    return three().map((v) => ({ ...v, is_current: v.version_number === 1 }))
  }

  it('labels the version set as current, also for someone who may not change it', async () => {
    const versions = pinnedOnV1()
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} />)

    await openMenu()

    expect(within(screen.getByTestId('version-row-v1')).getByText('Current')).toBeInTheDocument()
    for (const n of [2, 3, 4]) {
      expect(within(screen.getByTestId(`version-row-v${n}`)).queryByText('Current')).toBeNull()
    }
  })

  it('labels nothing while no version is set as current', async () => {
    // The server marks the newest ready version current then; that is the
    // default, and a label on it would read as a setting nobody made.
    const versions = three()
    useReviewStore.getState().setCurrentVersion(versions[0])
    render(<VersionSwitcher versions={versions} />)

    await openMenu()

    expect(screen.queryByText('Current')).toBeNull()
  })

  it('offers it behind the ⋯ of a ready version that is not current, and nowhere else', async () => {
    const versions = three()
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} canDelete />)
    await openMenu()

    const actions = await openActions(1)
    expect(within(actions).getAllByRole('menuitem').map((i) => i.textContent)).toEqual([
      'Set as current version', 'Delete version'])
    await user().keyboard('{Escape}')

    for (const n of [2, 3, 4]) {
      await openMenu()
      const menu = await openActions(n)
      expect(within(menu).queryByRole('menuitem', { name: 'Set as current version' })).toBeNull()
      expect(within(menu).getByRole('menuitem', { name: 'Delete version' })).toBeInTheDocument()
      await user().keyboard('{Escape}')
    }
  })

  it('sets it, says so, and leaves the view where it is', async () => {
    const versions = three()
    const latest = { ...versions[0], is_current: true }
    vi.mocked(api.put).mockResolvedValue({ latest_version: latest })
    const onVersionsChanged = vi.fn()
    const onCurrentVersionSet = vi.fn()
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} canDelete
      onVersionsChanged={onVersionsChanged} onCurrentVersionSet={onCurrentVersionSet} />)

    await openMenu()
    const actions = await openActions(1)
    await user().click(within(actions).getByRole('menuitem', { name: 'Set as current version' }))

    await waitFor(() => expect(onCurrentVersionSet).toHaveBeenCalledWith(versions[0]))
    expect(api.put).toHaveBeenCalledWith('/assets/asset-1/current-version', { version_id: 'v1' })
    expect(onVersionsChanged).toHaveBeenCalledWith(latest)
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
  })

  it('says why when the server refuses, and keeps the menu open', async () => {
    const versions = three()
    vi.mocked(api.put).mockRejectedValue(
      new ApiError(409, 'Only a version that is ready can be the current version.'))
    const onVersionsChanged = vi.fn()
    const onCurrentVersionSet = vi.fn()
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} canDelete
      onVersionsChanged={onVersionsChanged} onCurrentVersionSet={onCurrentVersionSet} />)

    await openMenu()
    const actions = await openActions(1)
    await user().click(within(actions).getByRole('menuitem', { name: 'Set as current version' }))

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'v1: Only a version that is ready can be the current version.')
    expect(screen.getAllByRole('menu').length).toBeGreaterThan(0)
    expect(onVersionsChanged).not.toHaveBeenCalled()
    expect(onCurrentVersionSet).not.toHaveBeenCalled()
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')
  })
})

describe('VersionSwitcher deleting around the current version', () => {
  beforeEach(() => {
    useReviewStore.getState().reset()
    vi.mocked(api.delete).mockReset()
    vi.mocked(api.get).mockReset()
    deletedList([])
  })

  async function dialogFor(versions: AssetVersion[], n: number) {
    render(<VersionSwitcher versions={versions} canDelete />)
    await openMenu()
    await user().click(within(await openActions(n)).getByRole('menuitem', { name: 'Delete version' }))
    return screen.findByRole('dialog')
  }

  it('names the next latest when the version set as current is deleted', async () => {
    const v1 = makeVersion({ version_number: 1, is_current: true })
    const v2 = makeVersion({ version_number: 2, is_current: false })
    const v3 = makeVersion({ version_number: 3, is_current: false })
    useReviewStore.getState().setCurrentVersion(v3)

    const dialog = await dialogFor([v1, v2, v3], 1)

    expect(dialog).toHaveTextContent('v3 becomes the latest version, also on share links')
  })

  it('promises no change on share links when the newest goes while another is current', async () => {
    const v1 = makeVersion({ version_number: 1, is_current: true })
    const v2 = makeVersion({ version_number: 2, is_current: false })
    useReviewStore.getState().setCurrentVersion(v2)

    const dialog = await dialogFor([v1, v2], 2)

    expect(dialog).toHaveTextContent('Delete v2?')
    expect(dialog).not.toHaveTextContent('share links')
  })

  it('names both moves when the version set as current goes while a newer one processes', async () => {
    // The setting holds the app's latest on v1 as well; once it ends, the
    // app shows the processing v3 and share links the newest ready v2.
    const v1 = makeVersion({ version_number: 1, is_current: true })
    const v2 = makeVersion({ version_number: 2, is_current: false })
    const v3 = makeVersion({ version_number: 3, processing_status: 'processing', is_current: false })
    useReviewStore.getState().setCurrentVersion(v2)

    const dialog = await dialogFor([v1, v2, v3], 1)

    expect(dialog).toHaveTextContent(
      'v3 becomes the latest version, and share links that show the latest move to v2.')
  })

  it('moves to the version set as current when the one on screen is deleted', async () => {
    const v1 = makeVersion({ version_number: 1, is_current: true })
    const v2 = makeVersion({ version_number: 2, is_current: false })
    const v3 = makeVersion({ version_number: 3, is_current: false })
    useReviewStore.getState().setCurrentVersion(v3)
    vi.mocked(api.delete).mockResolvedValue({ latest_version: v1 })
    const onShownVersionDeleted = vi.fn()
    render(<VersionSwitcher versions={[v1, v2, v3]} canDelete onShownVersionDeleted={onShownVersionDeleted} />)

    await openMenu()
    await user().click(within(await openActions(3)).getByRole('menuitem', { name: 'Delete version' }))
    await user().click(await screen.findByRole('button', { name: 'Delete version' }))

    await waitFor(() => expect(useReviewStore.getState().currentVersion?.id).toBe('v1'))
    expect(onShownVersionDeleted).toHaveBeenCalledWith(v3, v1)
  })
})

describe('VersionSwitcher deleted versions (#419)', () => {
  beforeEach(() => {
    useReviewStore.getState().reset()
    vi.mocked(api.post).mockReset()
    vi.mocked(api.get).mockReset()
  })

  it('lists a deleted version in its place as Deleted, even beside a single live one', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v3 = makeVersion({ version_number: 3 })
    useReviewStore.getState().setCurrentVersion(v3)
    deletedList([makeDeleted(2)])
    render(<VersionSwitcher versions={[v1, v3]} canDelete />)

    const menu = await openMenu()
    const row = await within(menu).findByTestId('version-row-v2')
    const labels = within(menu).getAllByTestId(/^version-row-v/).map((r) => r.dataset.testid)

    expect(labels).toEqual(['version-row-v1', 'version-row-v2', 'version-row-v3'])
    expect(row).toHaveTextContent('Deleted')
    expect(row).not.toHaveTextContent('Ready')
  })

  it('opens the list for one live version when there is a deleted one to restore', async () => {
    const v1 = makeVersion({ version_number: 1 })
    useReviewStore.getState().setCurrentVersion(v1)
    deletedList([makeDeleted(2)])
    render(<VersionSwitcher versions={[v1]} canDelete />)

    await waitFor(() => expect(api.get).toHaveBeenCalled())
    const menu = await openMenu()

    expect(await within(menu).findByTestId('version-row-v2')).toHaveTextContent('Deleted')
  })

  it('cannot be watched: choosing the row does nothing', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v3 = makeVersion({ version_number: 3 })
    useReviewStore.getState().setCurrentVersion(v3)
    deletedList([makeDeleted(2)])
    render(<VersionSwitcher versions={[v1, v3]} canDelete />)

    const menu = await openMenu()
    const row = await within(menu).findByTestId('version-row-v2')
    const item = within(row).getAllByRole('menuitem')[0]
    expect(item).toHaveAttribute('data-disabled')
    await user().click(item)

    expect(useReviewStore.getState().currentVersion?.id).toBe('v3')
  })

  it('offers Restore, not Delete, behind its ⋯, and restores it', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    deletedList([makeDeleted(3)])
    const restoredLatest = makeVersion({ version_number: 3 })
    vi.mocked(api.post).mockResolvedValue({ latest_version: restoredLatest })
    const onVersionsChanged = vi.fn()
    render(<VersionSwitcher versions={[v1, v2]} canDelete onVersionsChanged={onVersionsChanged} />)

    await openMenu()
    await screen.findByTestId('version-row-v3')
    const actions = await openActions(3)
    expect(within(actions).queryByRole('menuitem', { name: 'Delete version' })).toBeNull()
    await user().click(within(actions).getByRole('menuitem', { name: 'Restore version' }))

    await waitFor(() => expect(api.post).toHaveBeenCalledWith('/assets/asset-1/versions/v3/restore'))
    expect(onVersionsChanged).toHaveBeenCalledWith(restoredLatest)
    // v3 is the new latest, and still the view stays where it was.
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')
    await openMenu()
    expect(screen.queryByTestId('version-row-v3')).toBeNull()
  })

  it('says why when a restore is refused, and keeps the row', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    deletedList([makeDeleted(3)])
    vi.mocked(api.post).mockRejectedValue(new ApiError(404, 'Deleted version not found'))
    const onVersionsChanged = vi.fn()
    render(<VersionSwitcher versions={[v1, v2]} canDelete onVersionsChanged={onVersionsChanged} />)

    await openMenu()
    await screen.findByTestId('version-row-v3')
    await user().click(within(await openActions(3)).getByRole('menuitem', { name: 'Restore version' }))
    await waitFor(() => expect(api.post).toHaveBeenCalled())

    expect(onVersionsChanged).not.toHaveBeenCalled()
    // The list was asked again, and the reason is in the menu once it is open.
    await waitFor(() => expect(api.get).toHaveBeenCalledTimes(2))
    // The menu stays open to say why.
    const menu = screen.getAllByRole('menu')[0]
    expect(await within(menu).findByRole('alert')).toHaveTextContent('v3: Deleted version not found')
    expect(within(menu).getByTestId('version-row-v3')).toBeInTheDocument()
  })

  it.each([
    ['ready', true],
    // Nothing else holds the menu open here: one row left, and no Download.
    ['processing', false],
  ] as const)('still says why when the refused restore takes its row along, beside one %s version', async (processing_status, menuAfter) => {
    const v1 = makeVersion({ version_number: 1, processing_status })
    useReviewStore.getState().setCurrentVersion(v1)
    deletedList([makeDeleted(2)])
    vi.mocked(api.post).mockRejectedValue(new ApiError(404, 'Deleted version not found'))
    const switcher = (versions: AssetVersion[]) => <VersionSwitcher versions={versions} canDelete canDownload />
    const { rerender } = render(switcher([v1]))
    await waitFor(() => expect(api.get).toHaveBeenCalled())

    await openMenu()
    await screen.findByTestId('version-row-v2')
    const actions = await openActions(2)
    deletedList([])
    await user().click(within(actions).getByRole('menuitem', { name: 'Restore version' }))

    await waitFor(() => expect(screen.queryByTestId('version-row-v2')).toBeNull())
    expect(screen.getByRole('alert')).toHaveTextContent('v2: Deleted version not found')

    // Closed, it stays closed when the next version arrives.
    await user().keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
    await user().click(screen.getByRole('button', { name: /^v1/ }))
    expect(screen.queryAllByRole('menu')).toHaveLength(menuAfter ? 1 : 0)
    if (menuAfter) await user().keyboard('{Escape}')
    rerender(switcher([v1, makeVersion({ version_number: 3 })]))
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
  })

  it('does not come back by itself after a restore refused with the menu closed', async () => {
    const v1 = makeVersion({ version_number: 1, processing_status: 'processing' })
    useReviewStore.getState().setCurrentVersion(v1)
    deletedList([makeDeleted(2)])
    let refuse: (err: unknown) => void = () => {}
    vi.mocked(api.post).mockReturnValue(new Promise((_, reject) => { refuse = reject }))
    const switcher = (versions: AssetVersion[]) => <VersionSwitcher versions={versions} canDelete canDownload />
    const { rerender } = render(switcher([v1]))
    await waitFor(() => expect(api.get).toHaveBeenCalled())

    await openMenu()
    await screen.findByTestId('version-row-v2')
    await user().click(within(await openActions(2)).getByRole('menuitem', { name: 'Restore version' }))
    await user().keyboard('{Escape}{Escape}')
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
    deletedList([])
    refuse(new ApiError(404, 'Deleted version not found'))
    await waitFor(() => expect(api.get).toHaveBeenCalledTimes(2))

    // The click clears the reason, which was all the menu had left.
    await user().click(screen.getByRole('button', { name: /^v1/ }))
    expect(screen.queryByRole('menu')).toBeNull()
    rerender(switcher([v1, makeVersion({ version_number: 3 })]))

    expect(screen.queryByRole('menu')).toBeNull()
  })

  it('does not come back by itself once its only other row went while it was open', async () => {
    const v1 = makeVersion({ version_number: 1, processing_status: 'processing' })
    const v2 = makeVersion({ version_number: 2, processing_status: 'uploading' })
    useReviewStore.getState().setCurrentVersion(v1)
    const { rerender } = render(<VersionSwitcher versions={[v1, v2]} />)
    await openMenu()

    rerender(<VersionSwitcher versions={[v1]} />)
    expect(screen.queryByRole('menu')).toBeNull()
    rerender(<VersionSwitcher versions={[v1, makeVersion({ version_number: 3 })]} />)

    expect(screen.queryByRole('menu')).toBeNull()
    // A click still opens it.
    expect(await openMenu()).toBeInTheDocument()
  })

  it('names how long it can still be restored, in days', async () => {
    const v1 = makeVersion({ version_number: 1 })
    useReviewStore.getState().setCurrentVersion(v1)
    const until = new Date(Date.now() + 12 * 24 * 60 * 60 * 1000 - 60_000).toISOString()
    deletedList([makeDeleted(2, { restorable_until: until })])
    render(<VersionSwitcher versions={[v1]} canDelete />)

    await waitFor(() => expect(api.get).toHaveBeenCalled())
    const menu = await openMenu()

    expect(await within(menu).findByTestId('version-row-v2')).toHaveTextContent('restorable for 12 days')
  })

  it('drops the deleted versions it holds once the right to restore goes', async () => {
    const v1 = makeVersion({ version_number: 1 })
    const v3 = makeVersion({ version_number: 3 })
    useReviewStore.getState().setCurrentVersion(v3)
    deletedList([makeDeleted(2)])
    const { rerender } = render(<VersionSwitcher versions={[v1, v3]} canDelete />)
    await waitFor(() => expect(api.get).toHaveBeenCalled())
    await openMenu()
    await screen.findByTestId('version-row-v2')
    await user().keyboard('{Escape}')

    rerender(<VersionSwitcher versions={[v1, v3]} canDelete={false} />)
    await openMenu()

    expect(screen.queryByTestId('version-row-v2')).toBeNull()
    expect(screen.queryByRole('menuitem', { name: /Actions for/ })).toBeNull()
  })

  it('never lists deleted versions without the right to restore them', async () => {
    const v1 = makeVersion({ version_number: 1 })
    useReviewStore.getState().setCurrentVersion(v1)
    deletedList([makeDeleted(2)])
    render(<VersionSwitcher versions={[v1]} />)

    expect(api.get).not.toHaveBeenCalled()
    await user().click(screen.getByRole('button', { name: /^v\d/ }))
    expect(screen.queryByRole('menu')).toBeNull()
  })
})

// ─── Per-version ⋯ menu: download (#671) ─────────────────────────────────────

describe('VersionSwitcher download a version (#671)', () => {
  const options = [
    { id: 'original', label: 'Original', format: 'MOV', size_bytes: 2048 },
    { id: 'transcode', label: 'MP4', format: 'MP4', size_bytes: 1024 },
  ]
  let failOptions = false

  beforeEach(() => {
    useReviewStore.getState().reset()
    vi.mocked(api.get).mockReset()
    failOptions = false
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      if (url.endsWith('/deleted-versions')) return []
      if (url.includes('/downloads')) {
        if (failOptions) throw new Error('down')
        return options
      }
      if (url.includes('/stream?download=true')) return { url: 'https://s3.example/file' }
      throw new Error(`unexpected ${url}`)
    })
  })

  const getUrls = () => vi.mocked(api.get).mock.calls.map(([url]) => url as string)

  /** v1 and v2 ready, v3 processing, v4 failed, v5 uploading; v2 is on screen. */
  function five() {
    return [
      makeVersion({ version_number: 1 }),
      makeVersion({ version_number: 2 }),
      makeVersion({ version_number: 3, processing_status: 'processing' }),
      makeVersion({ version_number: 4, processing_status: 'failed' }),
      makeVersion({ version_number: 5, processing_status: 'uploading' }),
    ]
  }

  /** Opens Download behind the ⋯ of `n` and answers the list of files. */
  async function openDownload(n: number) {
    const actions = await openActions(n)
    await user().click(within(actions).getByRole('menuitem', { name: 'Download' }))
    await screen.findByRole('menuitem', { name: /Original/ })
    const menus = screen.getAllByRole('menu')
    return menus[menus.length - 1]
  }

  it('gives a ⋯ with Download to each ready version, and none to the others, for someone who may not delete', async () => {
    // v1 could be set as current, by an editor.
    const versions = five().map((v) => ({ ...v, is_current: v.version_number === 2 }))
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} canDownload />)
    await openMenu()

    expect(screen.getByRole('menuitem', { name: 'Actions for v1' })).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: 'Actions for v2' })).toBeInTheDocument()
    for (const n of [3, 4, 5]) {
      expect(screen.queryByRole('menuitem', { name: `Actions for v${n}` })).toBeNull()
    }

    const actions = await openActions(1)
    expect(within(actions).getAllByRole('menuitem').map((i) => i.textContent)).toEqual(['Download'])
    // Nothing to restore for them, so the deleted versions are never asked for.
    expect(getUrls().some((u) => u.endsWith('/deleted-versions'))).toBe(false)
  })

  it('keeps the status column in line: a row without a ⋯ holds its place', async () => {
    const versions = five()
    useReviewStore.getState().setCurrentVersion(versions[1])
    const placeholders = () => [1, 2, 3, 4, 5].map((n) =>
      within(screen.getByTestId(`version-row-v${n}`)).queryAllByTestId('version-actions-placeholder').length)

    const viewer = render(<VersionSwitcher versions={versions} canDownload />)
    await openMenu()
    expect(placeholders()).toEqual([0, 0, 1, 1, 1])
    await user().keyboard('{Escape}')
    viewer.unmount()

    // Every row has a ⋯ for an editor, and none has one without any rights.
    for (const props of [{ canDelete: true }, { canDelete: true, canDownload: true }, {}]) {
      const { unmount } = render(<VersionSwitcher versions={versions} {...props} />)
      await openMenu()
      expect(placeholders()).toEqual([0, 0, 0, 0, 0])
      await user().keyboard('{Escape}')
      unmount()
    }
  })

  it('stays quiet when the download itself fails, with nothing left unhandled', async () => {
    const unhandled: unknown[] = []
    const onUnhandled = (reason: unknown) => { unhandled.push(reason) }
    process.on('unhandledRejection', onUnhandled)
    try {
      vi.mocked(api.get).mockImplementation(async (url: string) => {
        if (url.includes('/downloads')) return options
        if (url.includes('/stream?download=true')) throw new Error('refused')
        return []
      })
      const versions = five()
      useReviewStore.getState().setCurrentVersion(versions[1])
      render(<VersionSwitcher versions={versions} canDownload />)
      await openMenu()

      const list = await openDownload(1)
      await user().click(within(list).getByRole('menuitem', { name: /Original/ }))

      await waitFor(() => expect(getUrls()).toContain(
        '/assets/asset-1/stream?download=true&rendition=original&version_id=v1'))
      await new Promise((r) => setTimeout(r, 50))
      expect(unhandled).toEqual([])
      expect(document.querySelector('iframe')).toBeNull()
    } finally {
      process.off('unhandledRejection', onUnhandled)
    }
  })

  it('lists and downloads the version picked, not the one on screen nor the newest', async () => {
    const versions = [
      makeVersion({ version_number: 1 }),
      makeVersion({ version_number: 2 }),
      makeVersion({ version_number: 3, is_current: true }),
    ]
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} canDownload />)
    await openMenu()

    const list = await openDownload(1)
    expect(getUrls()).toEqual(['/assets/asset-1/downloads?version_id=v1'])

    await user().click(within(list).getByRole('menuitem', { name: /Original/ }))

    await waitFor(() => expect(getUrls()).toEqual([
      '/assets/asset-1/downloads?version_id=v1',
      '/assets/asset-1/stream?download=true&rendition=original&version_id=v1',
    ]))
    // The pick closes the whole menu and leaves the view where it is.
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
    expect(useReviewStore.getState().currentVersion?.id).toBe('v2')
    document.querySelectorAll('iframe').forEach((f) => f.remove())
  })

  it('heads the list of files with the version it is for', async () => {
    const versions = five()
    useReviewStore.getState().setCurrentVersion(versions[0])
    render(<VersionSwitcher versions={versions} canDownload />)
    await openMenu()

    const list = await openDownload(2)

    expect(list).toHaveTextContent(/^Download v2/)
  })

  it('opens the list of files on a click, not on hover, since it lies over the ⋯ menu', async () => {
    const versions = five().map((v) => ({ ...v, is_current: v.version_number === 2 }))
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} canDelete canDownload />)
    const u = user()
    await openMenu()
    const actions = await openActions(1)

    // On the way to Delete, the pointer passes over Download.
    await u.hover(within(actions).getByRole('menuitem', { name: 'Download' }))
    await new Promise((r) => setTimeout(r, 300))
    await u.hover(within(actions).getByRole('menuitem', { name: 'Delete version' }))
    expect(screen.getAllByRole('menu')).toHaveLength(2)
    expect(getUrls().some((url) => url.includes('/downloads'))).toBe(false)

    await u.click(within(actions).getByRole('menuitem', { name: 'Download' }))
    expect(await screen.findByRole('menuitem', { name: /Original/ })).toBeInTheDocument()
  })

  it('offers the same choice as the Download menu: each file with its format and size', async () => {
    const versions = five()
    useReviewStore.getState().setCurrentVersion(versions[0])
    render(<VersionSwitcher versions={versions} canDownload />)
    await openMenu()

    const list = await openDownload(2)

    expect(within(list).getAllByRole('menuitem').map((i) => i.textContent)).toEqual([
      'OriginalMOV · 2 KB', 'MP4MP4 · 1 KB'])
    await user().click(within(list).getByRole('menuitem', { name: /MP4/ }))
    await waitFor(() => expect(getUrls()).toContain(
      '/assets/asset-1/stream?download=true&rendition=transcode&version_id=v2'))
    document.querySelectorAll('iframe').forEach((f) => f.remove())
  })

  it('still downloads that version when its list of files cannot be had', async () => {
    failOptions = true
    const versions = five()
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} canDownload />)
    await openMenu()

    const actions = await openActions(1)
    await user().click(within(actions).getByRole('menuitem', { name: 'Download' }))
    const menus = await screen.findAllByRole('menu')
    const fallback = await within(menus[menus.length - 1]).findByRole('menuitem', { name: 'Download' })
    await user().click(fallback)

    await waitFor(() => expect(getUrls()).toContain('/assets/asset-1/stream?download=true&version_id=v1'))
    document.querySelectorAll('iframe').forEach((f) => f.remove())
  })

  it('puts Download first in an editor\'s ⋯, beside Set as current and Delete', async () => {
    const versions = five().map((v) => ({ ...v, is_current: v.version_number === 2 }))
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} canDelete canDownload />)
    await openMenu()

    const actions = await openActions(1)
    expect(within(actions).getAllByRole('menuitem').map((i) => i.textContent)).toEqual([
      'Download', 'Set as current version', 'Delete version'])
    await user().keyboard('{Escape}')

    // A version that is not ready keeps Delete, and has no Download.
    for (const n of [3, 4]) {
      await openMenu()
      const menu = await openActions(n)
      expect(within(menu).getAllByRole('menuitem').map((i) => i.textContent)).toEqual(['Delete version'])
      await user().keyboard('{Escape}')
    }
  })

  it('opens the ⋯ of the last ready version for Download, with Delete greyed and its reason', async () => {
    const versions = [
      makeVersion({ version_number: 1 }),
      makeVersion({ version_number: 2, processing_status: 'failed' }),
    ]
    useReviewStore.getState().setCurrentVersion(versions[0])
    render(<VersionSwitcher versions={versions} canDelete canDownload />)
    await openMenu()

    expect(screen.getByRole('menuitem', { name: 'Actions for v1' })).not.toHaveAttribute('aria-disabled')
    const actions = await openActions(1)
    const del = within(actions).getByRole('menuitem', { name: /Delete version/ })
    expect(del).toHaveAttribute('aria-disabled', 'true')
    expect(del).toHaveTextContent('Asset needs at least 1 playable version.')

    await user().click(del)
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.getAllByRole('menu')).toHaveLength(2)
  })

  it('works from the keyboard: Right opens ⋯ and Download, Enter downloads', async () => {
    const versions = five()
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} canDownload />)
    const u = user()

    screen.getByRole('button', { name: /^v\d/ }).focus()
    await u.keyboard('{Enter}')
    await screen.findByRole('menu')
    await waitFor(() => expect(document.activeElement).toHaveTextContent('v1'))
    await u.keyboard('{ArrowDown}')
    await waitFor(() => expect(document.activeElement).toHaveAttribute('aria-label', 'Actions for v1'))
    await u.keyboard('{ArrowRight}')
    await waitFor(() => expect(document.activeElement).toHaveTextContent('Download'))
    await u.keyboard('{ArrowRight}')
    await waitFor(() => expect(document.activeElement).toHaveTextContent(/^Original/))
    await u.keyboard('{Enter}')

    await waitFor(() => expect(getUrls()).toContain(
      '/assets/asset-1/stream?download=true&rendition=original&version_id=v1'))
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
    expect(document.activeElement).toBe(screen.getByRole('button', { name: /^v\d/ }))
    document.querySelectorAll('iframe').forEach((f) => f.remove())
  })

  it('opens the menu for a single version that can be downloaded', async () => {
    const v1 = makeVersion({ version_number: 1 })
    useReviewStore.getState().setCurrentVersion(v1)
    render(<VersionSwitcher versions={[v1]} canDownload />)

    const menu = await openMenu()
    expect(within(menu).getAllByRole('menuitem').map((i) => i.getAttribute('aria-label') ?? i.textContent))
      .toEqual(['v1Ready', 'Actions for v1'])
    const actions = await openActions(1)
    expect(within(actions).getAllByRole('menuitem').map((i) => i.textContent)).toEqual(['Download'])
  })

  it('greys out Delete of a single version, with the reason, beside Download', async () => {
    const v1 = makeVersion({ version_number: 1 })
    useReviewStore.getState().setCurrentVersion(v1)
    render(<VersionSwitcher versions={[v1]} canDelete canDownload />)
    await openMenu()

    const actions = await openActions(1)
    const del = within(actions).getByRole('menuitem', { name: /Delete version/ })
    expect(del).toHaveAttribute('aria-disabled', 'true')
    expect(del).toHaveTextContent('Asset needs at least 1 version.')
    expect(within(actions).getByRole('menuitem', { name: 'Download' })).toBeInTheDocument()
  })

  it('has no menu for a single version that cannot be downloaded yet, or without the right to', async () => {
    const processing = makeVersion({ version_number: 1, processing_status: 'processing' })
    useReviewStore.getState().setCurrentVersion(processing)
    const { unmount } = render(<VersionSwitcher versions={[processing]} canDownload />)
    await user().click(screen.getByRole('button', { name: /^v1/ }))
    expect(screen.queryByRole('menu')).toBeNull()
    unmount()

    // A share page passes no canDownload: one version, no menu, as before.
    const ready = makeVersion({ version_number: 1 })
    useReviewStore.getState().setCurrentVersion(ready)
    render(<VersionSwitcher versions={[ready]} />)
    await user().click(screen.getByRole('button', { name: /^v1/ }))
    expect(screen.queryByRole('menu')).toBeNull()
  })

  it('offers no Download without the right to it, as on a share page', async () => {
    const versions = five()
    useReviewStore.getState().setCurrentVersion(versions[1])
    render(<VersionSwitcher versions={versions} canDelete />)
    await openMenu()

    const actions = await openActions(1)
    expect(within(actions).queryByRole('menuitem', { name: 'Download' })).toBeNull()
    expect(getUrls().some((u) => u.includes('/downloads'))).toBe(false)
  })

  it('offers no Download for a deleted version', async () => {
    vi.mocked(api.get).mockImplementation(async (url: string) =>
      url.endsWith('/deleted-versions') ? [makeDeleted(1)] : options)
    const v2 = makeVersion({ version_number: 2 })
    useReviewStore.getState().setCurrentVersion(v2)
    render(<VersionSwitcher versions={[v2]} canDelete canDownload />)
    await openMenu()

    const actions = await openActions(1)
    expect(within(actions).getAllByRole('menuitem').map((i) => i.textContent)).toEqual(['Restore version'])
  })
})

describe('restorableFor', () => {
  const now = Date.parse('2026-11-04T12:00:00Z')
  const at = (iso: string | null) => restorableFor(makeDeleted(2, { restorable_until: iso }), now)

  it('counts whole days up, never weeks', () => {
    expect(at('2026-12-04T11:00:00Z')).toBe('restorable for 30 days')
    expect(at('2026-11-05T11:00:00Z')).toBe('restorable for 1 more day')
  })

  it('says it goes at the next cleanup once the window has passed', () => {
    expect(at('2026-11-04T11:00:00Z')).toBe('removed at the next cleanup')
  })

  it('says nothing while the purge is off', () => {
    expect(at(null)).toBeNull()
  })
})

describe('deleteVersionBlocker', () => {
  const v = (n: number, processing_status: AssetVersion['processing_status'] = 'ready') =>
    makeVersion({ version_number: n, processing_status })

  it('allows a version beside another that is ready', () => {
    expect(deleteVersionBlocker(v(1), [v(1), v(2)])).toBeNull()
    expect(deleteVersionBlocker(v(2, 'failed'), [v(1), v(2, 'failed')])).toBeNull()
    expect(deleteVersionBlocker(v(2, 'processing'), [v(1), v(2, 'processing')])).toBeNull()
  })

  it('refuses the last ready version, honestly worded', () => {
    expect(deleteVersionBlocker(v(1), [v(1)])).toBe('Asset needs at least 1 version.')
    for (const other of ['uploading', 'failed'] as const) {
      expect(deleteVersionBlocker(v(1), [v(1), v(2, other)])).toBe('Asset needs at least 1 playable version.')
    }
  })

  it('holds the last ready version back while another is still processing', () => {
    expect(deleteVersionBlocker(v(1), [v(1), v(2, 'processing')])).toBe(
      'Wait until another version has finished processing.')
    expect(deleteVersionBlocker(v(1), [v(1), v(2, 'processing'), v(3, 'failed')])).toBe(
      'Wait until another version has finished processing.')
  })

  it('refuses an upload in flight and points at discarding it', () => {
    expect(deleteVersionBlocker(v(2, 'uploading'), [v(1), v(2, 'uploading')])).toBe(
      'Still uploading. Discard it in the uploads panel.')
  })
})
