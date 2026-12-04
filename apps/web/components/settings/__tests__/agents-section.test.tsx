import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  copyToClipboard: vi.fn(),
  get: vi.fn(),
  post: vi.fn(),
  del: vi.fn(),
  mutate: vi.fn(),
}))

vi.mock('swr', () => ({
  default: () => ({
    data: [{ preset: 'claude', name: 'Claude', avatar_url: null, connected_at: null }],
    error: null,
    mutate: mocks.mutate,
  }),
}))
vi.mock('@/lib/api', () => ({ api: { get: mocks.get, post: mocks.post, delete: mocks.del } }))
vi.mock('@/components/shared/avatar', () => ({ Avatar: () => <span>Avatar</span> }))
vi.mock('@/lib/utils', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/utils')>()
  return { ...actual, copyToClipboard: mocks.copyToClipboard }
})

import { AgentsSection } from '../agents-section'

describe('AgentsSection copySetup', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.post.mockResolvedValue({
      agent: { preset: 'claude', name: 'Claude', avatar_url: null, connected_at: '2026-12-01T00:00:00Z' },
      token: 'ffd_secret_once',
    })
  })

  it('shows Copied only when copyToClipboard succeeds', async () => {
    mocks.copyToClipboard.mockResolvedValue(true)
    render(<AgentsSection />)

    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    const copyBtn = await screen.findByRole('button', { name: 'Copy setup' })
    fireEvent.click(copyBtn)

    await waitFor(() => expect(mocks.copyToClipboard).toHaveBeenCalledTimes(1))
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument()
  })

  it('clears Copied and shows an error if a subsequent copy fails, then clears error on retry', async () => {
    mocks.copyToClipboard
      .mockResolvedValueOnce(true)
      .mockResolvedValueOnce(false)
      .mockResolvedValueOnce(true)
    render(<AgentsSection />)

    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Copy setup' }))
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument()

    // Subsequent failure clears Copied and displays error
    fireEvent.click(screen.getByRole('button', { name: 'Copied' }))
    await waitFor(() => expect(mocks.copyToClipboard).toHaveBeenCalledTimes(2))
    expect(screen.queryByRole('button', { name: 'Copied' })).not.toBeInTheDocument()
    expect(await screen.findByText('Could not copy setup prompt')).toBeInTheDocument()

    // Retry succeeds: clears prior error and switches button label to Copied
    fireEvent.click(screen.getByRole('button', { name: 'Copy setup' }))
    await waitFor(() => expect(mocks.copyToClipboard).toHaveBeenCalledTimes(3))
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument()
    expect(screen.queryByText('Could not copy setup prompt')).not.toBeInTheDocument()
  })
})
