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

/** Extract the brace-delimited expression of `onKeyDown={...}` from a JSX tag. */
function extractOnKeyDownExpr(tag: string): string | null {
  const idx = tag.indexOf('onKeyDown={')
  if (idx === -1) return null
  let j = idx + 'onKeyDown={'.length
  let depth = 1
  let quote: string | null = null
  while (j < tag.length && depth > 0) {
    const ch = tag[j]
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
      depth--
    }
    j++
  }
  return tag.slice(idx + 'onKeyDown={'.length, j - 1).trim()
}

/** Extract the body of a named `function foo(...) { ... }` or `const foo = [useCallback]((...) => { ... })`. */
function extractNamedHandlerBody(src: string, name: string): string | null {
  const fnRe = new RegExp(`(?:function\\s+${name}\\b|const\\s+${name}\\s*=\\s*(?:(?:React\\.)?useCallback\\s*\\(\\s*)?)`)
  const match = fnRe.exec(src)
  if (!match) return null
  // Skip past the parameter list `(...)` so destructured params don't match as the body `{`
  const parenStart = src.indexOf('(', match.index + match[0].length)
  if (parenStart === -1) return null
  let p = parenStart + 1
  let pDepth = 1
  while (p < src.length && pDepth > 0) {
    if (src[p] === '(') pDepth++
    else if (src[p] === ')') pDepth--
    p++
  }
  const rest = src.slice(p)
  const bodyPrefix = /^\s*(?::[^=>{]+)?(?:=>)?\s*\{/.exec(rest)
  if (!bodyPrefix) return null
  const braceStart = p + bodyPrefix[0].length - 1
  let j = braceStart + 1
  let depth = 1
  let quote: string | null = null
  while (j < src.length && depth > 0) {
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
      depth--
    }
    j++
  }
  return src.slice(braceStart, j)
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
      let keyDownCount = 0
      for (const tag of tags) {
        expect(
          tag,
          `Every <textarea> in ${rel} must use 16px mobile font size to prevent iOS Safari zoom`,
        ).toMatch(/(?:^|\s|["'`])(text-\[16px\]|text-base)(?:\s|["'`]|$)/)

        const keyDown = extractOnKeyDownExpr(tag)
        if (!keyDown) continue
        keyDownCount++
        const handlerSrc = /^[A-Za-z_$][\w$]*$/.test(keyDown)
          ? extractNamedHandlerBody(src, keyDown) ?? keyDown
          : keyDown
        expect(
          handlerSrc,
          `<textarea> onKeyDown handler in ${rel} must call isSendEnter`,
        ).toContain('isSendEnter(')
      }
      expect(keyDownCount, `${rel} must have at least one <textarea> using isSendEnter`).toBeGreaterThan(0)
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

      // Inspect every individual <textarea> tag (inline or named handler) so a file
      // cannot hand-roll Enter handling while keeping an unused isSendEnter import.
      for (const tag of extractTextareaTags(src)) {
        const keyDown = extractOnKeyDownExpr(tag)
        if (!keyDown) continue
        const handlerSrc = /^[A-Za-z_$][\w$]*$/.test(keyDown)
          ? extractNamedHandlerBody(src, keyDown) ?? keyDown
          : keyDown
        if (/\bkey\s*[!=]==?\s*['"]Enter['"]/.test(handlerSrc)) {
          expect(
            handlerSrc,
            `<textarea> onKeyDown in ${rel} hand-rolls Enter handling; reuse isSendEnter from '@/lib/utils'`,
          ).toContain('isSendEnter(')
        }
      }
    }
  })
})
