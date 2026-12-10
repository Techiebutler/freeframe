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

import { ThumbnailMenu } from '../thumbnail-menu'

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
  await user().click(screen.getByRole('button', { name: /thumbnail/i }))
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
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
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
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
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

  it('fits the transport bar as an icon button with the same menu', async () => {
    renderMenu({ variant: 'icon' })
    const trigger = screen.getByRole('button', { name: 'Thumbnail' })
    expect(trigger.textContent).toBe('')
    await user().click(trigger)
    expect(await screen.findByRole('menuitem', { name: /use current frame/i })).toBeTruthy()
  })
})
