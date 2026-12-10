import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { useReviewStore } from '@/stores/review-store'
import { CommentPanel } from '../comment-panel'

// A link in a comment opens in a new tab under its label, and a click on it
// stays on the link: the comment's own click seeks the player to its timecode.

beforeEach(() => {
  useReviewStore.getState().reset()
  Element.prototype.scrollIntoView = vi.fn()
})

const noop = async () => {}

const BODY = 'Fachwort – [281-fw-bms.mov](https://cloud.example.com/f/123456)'

function comment(overrides: Record<string, unknown>) {
  return {
    id: 'c1', asset_id: 'a1', version_id: 'v1', parent_id: null,
    author_id: 'u-me', author: { id: 'u-me', name: 'Maya Chen', avatar_url: null },
    body: BODY, timecode_start: 12, timecode_end: null,
    resolved: false, visibility: 'public',
    created_at: '2026-01-01T10:00:00.000Z', updated_at: '2026-01-01T10:00:00.000Z',
    replies: [], reactions: [], attachments: [],
    ...overrides,
  } as never
}

function renderPanel(comments: never[]) {
  const seek = vi.fn()
  render(
    <CommentPanel
      comments={comments}
      currentUserId="u-me"
      onResolve={noop} onDelete={noop}
      onAddReaction={noop} onRemoveReaction={noop}
      onReply={() => {}}
      onSeekToTimecode={seek}
    />,
  )
  return seek
}

describe('CommentPanel links in a comment', () => {
  it('renders [label](url) as a link that shows the label only', () => {
    renderPanel([comment({})])

    const a = screen.getByRole('link', { name: '281-fw-bms.mov' }) as HTMLAnchorElement
    expect(a.getAttribute('href')).toBe('https://cloud.example.com/f/123456')
    expect(a.target).toBe('_blank')
    expect(a.rel).toBe('noopener noreferrer')
    expect(a.title).toBe('https://cloud.example.com/f/123456')
    expect(screen.queryByText(/cloud\.example\.com/)).toBeNull()
  })

  it('opens the link without seeking or focusing the comment', () => {
    const seek = renderPanel([comment({})])

    // fireEvent.click is false when the default was prevented: the link must still open.
    expect(fireEvent.click(screen.getByRole('link', { name: '281-fw-bms.mov' }))).toBe(true)
    expect(seek).not.toHaveBeenCalled()
    expect(useReviewStore.getState().focusedCommentId).toBeNull()

    // The rest of the body still seeks, so the click above did reach the panel.
    fireEvent.click(screen.getByText(/Fachwort/))
    expect(seek).toHaveBeenCalledWith(12, true)
  })

  it('links a reply too', () => {
    renderPanel([comment({
      body: 'Parent note',
      replies: [comment({ id: 'r1', parent_id: 'c1', body: 'Here: https://example.com/r.' })],
    })])

    const a = screen.getByRole('link', { name: 'https://example.com/r' })
    expect(a.getAttribute('href')).toBe('https://example.com/r')
  })

  it('leaves a javascript: link as text', () => {
    renderPanel([comment({ body: '[x](javascript:alert(1))' })])

    expect(screen.queryByRole('link')).toBeNull()
    expect(screen.getByText('[x](javascript:alert(1))')).toBeTruthy()
  })

  it('edits the raw text, link markup included', () => {
    renderPanel([comment({})])

    fireEvent.click(screen.getByRole('button', { name: 'Comment actions' }))
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe(BODY)
  })
})
