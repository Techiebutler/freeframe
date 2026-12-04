import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const WEB_ROOT = path.resolve(__dirname, '../..')

function readWebFile(relPath: string): string {
  return fs.readFileSync(path.join(WEB_ROOT, relPath), 'utf8')
}

function reviewComponentFiles(): string[] {
  const dir = path.join(WEB_ROOT, 'components/review')
  return fs
    .readdirSync(dir)
    .filter((name) => name.endsWith('.tsx'))
    .sort()
    .map((name) => `components/review/${name}`)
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
        /(?:^|\s|["'`])(text-\[16px\]|text-base)(?:\s|["'`]|$)/,
      )
    }
  })

  it('forbids hand-rolling Enter-submit or scrollHeight auto-grow on review textareas', () => {
    for (const rel of reviewComponentFiles()) {
      const src = readWebFile(rel)
      if (!src.includes('<textarea')) continue

      // Any review textarea with a custom Enter key handler must reuse isSendEnter
      // (handles IME keyCode 229 and coarse touch pointers consistently).
      if (/\bkey\s*[!=]==?\s*['"]Enter['"]/.test(src)) {
        expect(
          src,
          `${rel} hand-rolls Enter handling on a review textarea; reuse isSendEnter from '@/lib/utils'`,
        ).toContain('isSendEnter')
      }

      // Any review textarea that resizes dynamically via scrollHeight must reuse useAutoGrow.
      if (/\bscrollHeight\b/.test(src)) {
        expect(
          src,
          `${rel} hand-rolls scrollHeight resizing; reuse useAutoGrow from '@/hooks/use-auto-grow'`,
        ).toContain('useAutoGrow')
      }
    }
  })

  it('uses copyToClipboard instead of navigator.clipboard in settings/agents-section', () => {
    const src = readWebFile('components/settings/agents-section.tsx')
    expect(src).toContain('copyToClipboard')
    expect(src).not.toContain('navigator.clipboard')
  })
})
