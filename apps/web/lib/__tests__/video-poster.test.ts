import { describe, expect, it } from 'vitest'

import { videoPoster } from '../video-poster'

const current = { id: 'v2', is_current: true }
const older = { id: 'v1', is_current: false }

describe('videoPoster', () => {
  it("is the asset's thumbnail while its current version is on screen", () => {
    expect(videoPoster(current, 'https://s3/thumb.jpg', null)).toBe('https://s3/thumb.jpg')
  })

  it('is nothing for another version: the thumbnail is not its picture', () => {
    expect(videoPoster(older, 'https://s3/thumb.jpg', null)).toBeUndefined()
  })

  it('follows a change: the URL the menu got back replaces the deleted one', () => {
    const after = { versionId: 'v2', url: 'https://s3/thumbnail-custom-new.jpg' }
    expect(videoPoster(current, 'https://s3/thumbnail-custom-old.jpg', after)).toBe(
      'https://s3/thumbnail-custom-new.jpg',
    )
  })

  it('keeps the new URL after switching versions and back', () => {
    const after = { versionId: 'v2', url: 'https://s3/new.jpg' }
    expect(videoPoster(older, 'https://s3/old.jpg', after)).toBeUndefined()
    expect(videoPoster(current, 'https://s3/old.jpg', after)).toBe('https://s3/new.jpg')
  })

  it('ignores a change made to another version', () => {
    const after = { versionId: 'v1', url: 'https://s3/v1.jpg' }
    expect(videoPoster(current, 'https://s3/v2.jpg', after)).toBe('https://s3/v2.jpg')
  })

  it('is nothing without a version or a thumbnail', () => {
    expect(videoPoster(null, 'https://s3/t.jpg', null)).toBeUndefined()
    expect(videoPoster(current, null, null)).toBeUndefined()
  })
})
