import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { SWRConfig } from 'swr'

// The create dialog starts a new link on the instance's share link defaults
// (#704), and a default that arrives after the person changed something never
// overwrites the change.

const post = vi.fn()
const get = vi.fn()
vi.mock('@/lib/api', () => ({
  api: {
    get: (...a: unknown[]) => get(...a),
    post: (...a: unknown[]) => post(...a),
    patch: vi.fn().mockResolvedValue({}),
  },
}))

import { ShareCreateDialog } from '../share-create-dialog'

const DEFAULTS = {
  permission: 'approve',
  allow_download: true,
  expires_in_days: 7,
  appearance: {
    layout: 'list', theme: 'light', open_in_viewer: false, sort_by: 'name',
    card_size: 'l', aspect_ratio: 'square', thumbnail_scale: 'fit', show_card_info: false,
  },
}

function renderDialog() {
  return render(
    // A fresh cache per test, so one test's settings do not answer the next.
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>
      <ShareCreateDialog
        open
        onOpenChange={() => {}}
        projectId="p1"
        currentFolderId={null}
        assets={[]}
        folders={[]}
        preselectedItems={[{ type: 'folder', id: 'f1', name: 'F' }]}
        onShareCreated={() => {}}
      />
    </SWRConfig>,
  )
}

const checked = (name: string) => screen.getByRole('switch', { name }).getAttribute('aria-checked') === 'true'
const downloads = () => screen.getByText('Allow downloads').closest('div')!.parentElement!.querySelector('[role="switch"]')!

function sentBody(): Record<string, unknown> {
  fireEvent.click(screen.getByRole('button', { name: 'Create' }))
  expect(post).toHaveBeenCalled()
  return post.mock.calls[0][1] as Record<string, unknown>
}

describe('ShareCreateDialog with share link defaults', () => {
  beforeEach(() => {
    post.mockReset().mockResolvedValue({ token: 'tok', title: 't' })
    get.mockReset()
  })

  it('starts a new link on the instance defaults', async () => {
    get.mockImplementation((url: string) =>
      Promise.resolve(url === '/instance/settings' ? { share_link_defaults: DEFAULTS } : {}),
    )
    renderDialog()
    await waitFor(() => expect(checked('Allow approvals')).toBe(true))
    expect(checked('Allow comments')).toBe(true)
    expect(downloads().getAttribute('aria-checked')).toBe('true')

    const body = sentBody()
    expect(body.permission).toBe('approve')
    expect(body.allow_download).toBe(true)
    // Seven days on, at the end of that day.
    const expires = new Date(body.expires_at as string)
    const expected = new Date()
    expected.setDate(expected.getDate() + 7)
    expect(expires.getFullYear()).toBe(expected.getFullYear())
    expect(expires.getMonth()).toBe(expected.getMonth())
    expect(expires.getDate()).toBe(expected.getDate())
    expect(body.appearance).toEqual({ ...DEFAULTS.appearance, accent_color: null })
  })

  it('starts on the built-in defaults when the settings fail', async () => {
    get.mockRejectedValue(new Error('offline'))
    renderDialog()
    await waitFor(() => expect(get).toHaveBeenCalledWith('/instance/settings'))
    expect(checked('Allow comments')).toBe(true)
    expect(checked('Allow approvals')).toBe(false)
    const body = sentBody()
    expect(body.permission).toBe('comment')
    expect(body.allow_download).toBe(false)
    expect(body).not.toHaveProperty('expires_at')
  })

  it('keeps a change made before the defaults arrive', async () => {
    let answer!: (v: unknown) => void
    get.mockImplementation((url: string) =>
      url === '/instance/settings' ? new Promise((res) => { answer = res }) : Promise.resolve({}),
    )
    renderDialog()
    // Built in, comments on; switch them off before the settings answer.
    fireEvent.click(screen.getByRole('switch', { name: 'Allow comments' }))
    expect(checked('Allow comments')).toBe(false)
    answer({ share_link_defaults: DEFAULTS })
    // The defaults land in the cache, but the dialog keeps the choice.
    await waitFor(() => expect(get).toHaveBeenCalledWith('/instance/settings'))
    await new Promise((r) => setTimeout(r, 0))
    expect(checked('Allow comments')).toBe(false)
    expect(sentBody().permission).toBe('view')
  })
})
