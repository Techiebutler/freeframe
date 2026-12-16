import * as React from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

// A video version's thumbnail chosen by hand (#703): the frame at the player's
// position, an uploaded image, or back to the automatic one.

const put = vi.fn()
const upload = vi.fn()
const del = vi.fn()
vi.mock('@/lib/api', () => ({
  api: {
    put: (...a: unknown[]) => put(...a),
    upload: (...a: unknown[]) => upload(...a),
    delete: (...a: unknown[]) => del(...a),
  },
}))
const toast = { success: vi.fn(), error: vi.fn() }
vi.mock('@/components/shared/toast', () => ({ useToast: () => toast }))

import { ThumbnailMenu, withThumbnailChoice } from '../thumbnail-menu'
import type { AssetVersion } from '@/types'

const user = () => userEvent.setup({ pointerEventsCheck: 0 })

function renderMenu(props: Partial<React.ComponentProps<typeof ThumbnailMenu>> = {}) {
  const onChanged = vi.fn()
  render(
    <ThumbnailMenu
      assetId="a1"
      versionId="v1"
      currentTime={42.5}
      hasCustom={false}
      onChanged={onChanged}
      {...props}
    />,
  )
  return { onChanged }
}

async function openMenu() {
  await user().click(screen.getByRole('button', { name: 'Thumbnail' }))
}

describe('ThumbnailMenu', () => {
  beforeEach(() => {
    put.mockReset().mockResolvedValue({ thumbnail_url: 'u', custom: true })
    upload.mockReset().mockResolvedValue({ thumbnail_url: 'u', custom: true })
    del.mockReset().mockResolvedValue({ thumbnail_url: 'u', custom: false })
    toast.success.mockReset()
    toast.error.mockReset()
  })

  it('sets the frame at the player position', async () => {
    const { onChanged } = renderMenu()
    await openMenu()
    await user().click(await screen.findByRole('menuitem', { name: /use current frame/i }))
    await waitFor(() => expect(put).toHaveBeenCalledWith('/assets/a1/versions/v1/thumbnail', { time_seconds: 42.5 }))
    // The server's answer goes to the page, which marks the version on screen.
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith({ thumbnail_url: 'u', custom: true }))
    expect(toast.success).toHaveBeenCalled()
  })

  it('offers no reset while the thumbnail is automatic', async () => {
    renderMenu()
    await openMenu()
    await screen.findByRole('menuitem', { name: /use current frame/i })
    expect(screen.queryByRole('menuitem', { name: /reset to automatic/i })).toBeNull()
  })

  it('resets to the automatic thumbnail', async () => {
    const { onChanged } = renderMenu({ hasCustom: true })
    await openMenu()
    await user().click(await screen.findByRole('menuitem', { name: /reset to automatic/i }))
    await waitFor(() => expect(del).toHaveBeenCalledWith('/assets/a1/versions/v1/thumbnail'))
    await waitFor(() => expect(onChanged).toHaveBeenCalledWith({ thumbnail_url: 'u', custom: false }))
  })

  it('uploads a chosen image', async () => {
    const { onChanged } = renderMenu()
    const input = screen.getByTestId('thumbnail-image-input') as HTMLInputElement
    expect(input.accept).toBe('image/jpeg,image/png')
    const file = new File(['png'], 'cover.png', { type: 'image/png' })
    fireEvent.change(input, { target: { files: [file] } })
    await waitFor(() => expect(upload).toHaveBeenCalled())
    const [path, form] = upload.mock.calls[0]
    expect(path).toBe('/assets/a1/versions/v1/thumbnail/image')
    expect((form as FormData).get('file')).toBe(file)
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
  })

  it('says why when the server refuses', async () => {
    put.mockRejectedValue(new Error('There is no frame at that time'))
    const { onChanged } = renderMenu()
    await openMenu()
    await user().click(await screen.findByRole('menuitem', { name: /use current frame/i }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('There is no frame at that time'))
    expect(onChanged).not.toHaveBeenCalled()
  })

  it('is an icon button, with the touch size the compact transport row uses', () => {
    renderMenu({ compact: true })
    const trigger = screen.getByRole('button', { name: 'Thumbnail' })
    expect(trigger.textContent).toBe('')
    expect(trigger.className).toContain('h-11')
  })

  it('follows a change without a reload: the reset entry comes and goes', async () => {
    // What the page does with onChanged: put the answer on the version shown.
    function Page() {
      const [version, setVersion] = React.useState<AssetVersion>({
        id: 'v1',
        files: [{ id: 'f1', has_custom_thumbnail: false }],
      } as unknown as AssetVersion)
      return (
        <ThumbnailMenu
          assetId="a1"
          versionId="v1"
          currentTime={1}
          hasCustom={version.files?.[0]?.has_custom_thumbnail === true}
          onChanged={(r) => setVersion((v) => withThumbnailChoice(v, r.custom))}
        />
      )
    }
    render(<Page />)
    await openMenu()
    await user().click(await screen.findByRole('menuitem', { name: /use current frame/i }))
    await waitFor(() => expect(put).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByRole('button', { name: 'Thumbnail' })).not.toHaveProperty('disabled', true))
    await openMenu()
    await user().click(await screen.findByRole('menuitem', { name: /reset to automatic/i }))
    await waitFor(() => expect(del).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByRole('button', { name: 'Thumbnail' })).not.toHaveProperty('disabled', true))
    await openMenu()
    await screen.findByRole('menuitem', { name: /use current frame/i })
    expect(screen.queryByRole('menuitem', { name: /reset to automatic/i })).toBeNull()
  })
})

describe('withThumbnailChoice', () => {
  it('marks the first file and leaves the rest alone', () => {
    const v = { id: 'v1', files: [{ id: 'a' }, { id: 'b' }] } as unknown as AssetVersion
    const marked = withThumbnailChoice(v, true)
    expect(marked.files?.[0]).toMatchObject({ id: 'a', has_custom_thumbnail: true })
    expect(marked.files?.[1]).toEqual({ id: 'b' })
    expect(v.files?.[0]).toEqual({ id: 'a' })
  })

  it('leaves a version without files as it is', () => {
    const v = { id: 'v1', files: [] } as unknown as AssetVersion
    expect(withThumbnailChoice(v, true)).toBe(v)
  })
})
