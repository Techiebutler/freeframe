import { describe, it, expect, vi } from 'vitest'
import * as React from 'react'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import { DownloadMenu, DownloadSubmenu } from '../download-menu'
import type { DownloadOption } from '@/types'

const OPTIONS: DownloadOption[] = [
  { id: 'original', label: 'Original', format: 'MOV', size_bytes: 5 * 1024 ** 3 },
  { id: 'transcode', label: '1080p', format: 'MP4', size_bytes: null },
]

function renderMenu(load: () => Promise<DownloadOption[] | null>) {
  const onPick = vi.fn()
  render(
    <DownloadMenu load={load} onPick={onPick}>
      <button>Download</button>
    </DownloadMenu>,
  )
  return onPick
}

describe('DownloadMenu', () => {
  it('asks for the options only once it is opened', async () => {
    const load = vi.fn().mockResolvedValue(OPTIONS)
    renderMenu(load)
    expect(load).not.toHaveBeenCalled()

    await userEvent.click(screen.getByRole('button', { name: 'Download' }))
    expect(load).toHaveBeenCalledTimes(1)
  })

  it('lists the original and the transcode, and downloads the one picked', async () => {
    const onPick = renderMenu(vi.fn().mockResolvedValue(OPTIONS))
    await userEvent.click(screen.getByRole('button', { name: 'Download' }))

    expect(await screen.findByText('Original')).toBeTruthy()
    expect(screen.getByText('MOV · 5 GB')).toBeTruthy()
    // A size storage would not give is left out rather than shown as nothing.
    expect(screen.getByText('MP4')).toBeTruthy()

    await userEvent.click(screen.getByText('Original'))
    expect(onPick).toHaveBeenCalledWith('original')
  })

  it('still downloads when the options cannot be had', async () => {
    const onPick = renderMenu(vi.fn().mockRejectedValue(new Error('offline')))
    await userEvent.click(screen.getByRole('button', { name: 'Download' }))

    const fallback = await screen.findByRole('menuitem', { name: 'Download' })
    await userEvent.click(fallback)
    // No choice named: the server serves what a download always served.
    await waitFor(() => expect(onPick).toHaveBeenCalledWith())
  })

  it('moves keyboard focus to the first option once the options arrive', async () => {
    // Opened from the keyboard before the list loads, Radix focuses the menu
    // itself; Enter must still pick something without an arrow key first.
    let resolve!: (o: DownloadOption[]) => void
    const onPick = renderMenu(() => new Promise((r) => { resolve = r }))
    screen.getByRole('button', { name: 'Download' }).focus()
    await userEvent.keyboard('{Enter}')
    await screen.findByText('Loading…')

    resolve(OPTIONS)

    const first = await screen.findByRole('menuitem', { name: /Original/ })
    await waitFor(() => expect(document.activeElement).toBe(first))
    await userEvent.keyboard('{Enter}')
    expect(onPick).toHaveBeenCalledWith('original')
  })
})

describe('DownloadSubmenu', () => {
  // As in the asset ⋯ menu on the project page: the version switcher's
  // `label` and `overParent` change nothing where they are not passed.
  it('opens on hover beside its entry, with no heading, when nothing else is asked for', async () => {
    const load = vi.fn().mockResolvedValue(OPTIONS)
    render(
      <DropdownMenu.Root open>
        <DropdownMenu.Trigger>Menu</DropdownMenu.Trigger>
        <DropdownMenu.Portal>
          <DropdownMenu.Content>
            <DownloadSubmenu load={load} onPick={vi.fn()} />
          </DropdownMenu.Content>
        </DropdownMenu.Portal>
      </DropdownMenu.Root>,
    )

    await userEvent.setup({ pointerEventsCheck: 0 }).hover(screen.getByRole('menuitem', { name: 'Download' }))

    await screen.findByRole('menuitem', { name: /Original/ })
    const list = screen.getAllByRole('menu').at(-1)!
    expect(list.textContent).toMatch(/^Original/)
    expect(load).toHaveBeenCalledTimes(1)
  })

  // jsdom lays nothing out, so the entry is given a place and the window a
  // size: the list's position is then floating-ui's arithmetic, as in a
  // browser. Without them every rect is 0 and the list flips at random.
  it('lays the list over the menu it opens from, `overParent` back from the far side of the entry', async () => {
    const size = (name: 'clientWidth' | 'clientHeight', value: number | undefined) =>
      value === undefined
        ? delete (document.documentElement as unknown as Record<string, unknown>)[name]
        : Object.defineProperty(document.documentElement, name, { configurable: true, value })
    size('clientWidth', 1024)
    size('clientHeight', 768)
    try {
      for (const [overParent, left] of [[undefined, 296], [190, 100]] as const) {
        const { unmount } = render(
          <DropdownMenu.Root open>
            <DropdownMenu.Trigger>Menu</DropdownMenu.Trigger>
            <DropdownMenu.Portal>
              <DropdownMenu.Content>
                <DownloadSubmenu load={vi.fn().mockResolvedValue(OPTIONS)} onPick={vi.fn()} overParent={overParent} />
              </DropdownMenu.Content>
            </DropdownMenu.Portal>
          </DropdownMenu.Root>,
        )
        const entry = screen.getByRole('menuitem', { name: 'Download' })
        vi.spyOn(entry, 'getBoundingClientRect').mockReturnValue(
          { x: 100, y: 50, left: 100, top: 50, right: 290, bottom: 80, width: 190, height: 30, toJSON: () => ({}) } as DOMRect,
        )
        await userEvent.setup({ pointerEventsCheck: 0 }).click(entry)
        await screen.findByRole('menuitem', { name: /Original/ })

        // Beside the entry, 6px off, as before; or over it, from its left edge.
        const list = screen.getAllByRole('menu').at(-1)!
        await waitFor(() => expect(list.parentElement!.style.transform).toBe(`translate(${left}px, 50px)`))
        unmount()
      }
    } finally {
      size('clientWidth', undefined)
      size('clientHeight', undefined)
    }
  })
})
