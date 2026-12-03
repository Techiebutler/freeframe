import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const WEB_ROOT = path.resolve(__dirname, '../..')

function readWebFile(relPath: string): string {
  return fs.readFileSync(path.join(WEB_ROOT, relPath), 'utf8')
}

describe('web repository invariants', () => {
  it('disables ManagedMediaSource in hls.js so iOS Safari uses native HLS', () => {
    const player = readWebFile('hooks/use-video-player.ts')
    expect(player).toContain('preferManagedMediaSource: false')
  })

  it('wires useAutoGrow, isSendEnter, and 16px mobile font size on comment/reply/edit textareas', () => {
    for (const rel of ['components/review/comment-input.tsx', 'components/review/comment-panel.tsx']) {
      const src = readWebFile(rel)
      expect(src, `${rel} must use useAutoGrow`).toContain('useAutoGrow')
      expect(src, `${rel} must submit via isSendEnter`).toContain('isSendEnter')
      expect(src, `${rel} must use 16px text on phones to prevent iOS Safari zoom`).toMatch(
        /text-\[16px\]|text-base/,
      )
    }
  })

  it('uses copyToClipboard instead of navigator.clipboard in settings/agents-section', () => {
    const src = readWebFile('components/settings/agents-section.tsx')
    expect(src).toContain('copyToClipboard')
    expect(src).not.toContain('navigator.clipboard')
  })
})
