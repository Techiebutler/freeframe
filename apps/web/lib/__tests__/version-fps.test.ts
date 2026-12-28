import { describe, it, expect } from 'vitest'
import { versionFps } from '../utils'

describe('versionFps', () => {
  it('returns the fps of the first file', () => {
    expect(versionFps({ files: [{ fps: 25 }] })).toBe(25)
  })

  it('keeps fractional frame rates', () => {
    expect(versionFps({ files: [{ fps: 29.97 }] })).toBe(29.97)
  })

  it('skips files whose fps is null or 0 and uses the next one', () => {
    expect(versionFps({ files: [{ fps: null }, { fps: 25 }] })).toBe(25)
    expect(versionFps({ files: [{ fps: 0 }, { fps: 30 }] })).toBe(30)
  })

  it('returns undefined when no file records an fps', () => {
    expect(versionFps({ files: [{ fps: null }] })).toBeUndefined()
    expect(versionFps({ files: [] })).toBeUndefined()
    expect(versionFps({})).toBeUndefined()
  })

  it('returns undefined for a missing version', () => {
    expect(versionFps(null)).toBeUndefined()
    expect(versionFps(undefined)).toBeUndefined()
  })

  it('ignores non-finite or non-positive fps values', () => {
    expect(versionFps({ files: [{ fps: NaN }, { fps: Infinity }, { fps: -25 }] })).toBeUndefined()
    expect(versionFps({ files: [{ fps: NaN }, { fps: 50 }] })).toBe(50)
  })

  it('accepts 240 fps and ignores higher stored time bases', () => {
    expect(versionFps({ files: [{ fps: 240 }] })).toBe(240)
    expect(versionFps({ files: [{ fps: 240.01 }] })).toBeUndefined()
    expect(versionFps({ files: [{ fps: 241 }] })).toBeUndefined()
    expect(versionFps({ files: [{ fps: 1000 }] })).toBeUndefined()
    expect(versionFps({ files: [{ fps: 90000 }] })).toBeUndefined()
  })

  it('skips an implausible frame rate and uses the next usable one', () => {
    expect(versionFps({ files: [{ fps: 90000 }, { fps: 25 }] })).toBe(25)
    expect(versionFps({ files: [{ fps: 1000 }, { fps: 30 }] })).toBe(30)
  })
})
