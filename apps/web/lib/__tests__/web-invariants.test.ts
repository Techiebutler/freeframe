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

/** Extract each `<textarea ... />` JSX opening tag from a TSX file (brace-aware). */
function extractTextareaTags(src: string): string[] {
  const tags: string[] = []
  let i = 0
  while (i < src.length) {
    const start = src.indexOf('<textarea', i)
    if (start === -1) break
    let j = start + '<textarea'.length
    let depth = 0
    let quote: string | null = null
    while (j < src.length) {
      const ch = src[j]
      if (quote) {
        if (ch === '\\') {
          j += 2
          continue
        }
        if (ch === quote) quote = null
      } else if (ch === '"' || ch === "'" || ch === '`') {
        quote = ch
      } else if (ch === '{') {
        depth++
      } else if (ch === '}') {
        depth = Math.max(0, depth - 1)
      } else if (ch === '>' && depth === 0) {
        tags.push(src.slice(start, j + 1))
        i = j + 1
        break
      }
      j++
    }
    if (j >= src.length) break
  }
  return tags
}

describe('web repository invariants', () => {
  it('disables ManagedMediaSource in hls.js so iOS Safari uses native HLS', () => {
    const player = readWebFile('hooks/use-video-player.ts')
    expect(player).toContain('preferManagedMediaSource: false')
  })

  it('wires useAutoGrow, isSendEnter, and 16px mobile font size on comment/reply/edit textareas', () => {
    for (const rel of ['components/review/comment-input.tsx', 'components/review/comment-panel.tsx']) {
      const src = readWebFile(rel)
      const tags = extractTextareaTags(src)
      expect(tags.length, `${rel} must render at least one <textarea>`).toBeGreaterThan(0)
      expect(src, `${rel} must use useAutoGrow`).toContain('useAutoGrow')
      expect(src, `${rel} must submit via isSendEnter`).toContain('isSendEnter')
      for (const tag of tags) {
        expect(
          tag,
          `Every <textarea> in ${rel} must use 16px mobile font size to prevent iOS Safari zoom`,
        ).toMatch(/(?:^|\s|["'`])(text-\[16px\]|text-base)(?:\s|["'`]|$)/)
      }
    }
  })

  it('forbids hand-rolling scrollHeight auto-grow or textarea Enter-submit in components/review/', () => {
    for (const rel of reviewComponentFiles()) {
      const src = readWebFile(rel)

      // No review component should hand-roll scrollHeight sizing; use useAutoGrow.
      expect(
        src,
        `${rel} touches scrollHeight directly; reuse useAutoGrow from '@/hooks/use-auto-grow'`,
      ).not.toMatch(/\bscrollHeight\b/)

      // Inspect every individual <textarea> tag so a file cannot pass by using isSendEnter
      // on one textarea while hand-rolling Enter handling on another.
      for (const tag of extractTextareaTags(src)) {
        if (/\bkey\s*[!=]==?\s*['"]Enter['"]/.test(tag)) {
          expect(
            tag,
            `<textarea> in ${rel} hand-rolls Enter handling; reuse isSendEnter from '@/lib/utils'`,
          ).toContain('isSendEnter')
        }
      }
    }
  })
})
