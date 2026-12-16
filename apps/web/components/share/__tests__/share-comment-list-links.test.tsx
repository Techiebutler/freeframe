/**
 * A folder share link's comment list links what the review panel links, on a
 * comment and on a reply alike.
 */
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { ShareCommentList, type GuestComment } from '../folder-share-viewer'

function comment(over: Partial<GuestComment>): GuestComment {
  return {
    id: 'c1', body: 'Nice', guest_name: 'Ada', guest_email: '',
    created_at: '2026-01-01T00:00:00Z', ...over,
  }
}

describe('share comment list links', () => {
  it('links [label](url) on a comment and a bare URL on a reply', () => {
    render(
      <ShareCommentList
        loading={false}
        canComment={false}
        comments={[comment({
          body: 'Take [281-fw-bms.mov](https://cloud.example.com/f/123456)',
          replies: [comment({ id: 'r1', body: 'Or https://example.com/r, maybe' })],
        })]}
      />,
    )

    expect(screen.getByRole('link', { name: '281-fw-bms.mov' }).getAttribute('href'))
      .toBe('https://cloud.example.com/f/123456')
    expect(screen.getByRole('link', { name: 'https://example.com/r' }).getAttribute('href'))
      .toBe('https://example.com/r')
  })
})
