import * as React from 'react'

export type LinkSegment =
  | { type: 'text'; text: string }
  | { type: 'link'; text: string; href: string }

// `[label](https://…)` (one level of balanced parentheses allowed in the URL),
// or a bare http(s) URL. Only http and https ever become links: anything else,
// `[x](javascript:…)` included, matches neither branch and stays plain text.
const LINK_RE =
  /\[([^\[\]\n]+)\]\((https?:\/\/(?:[^\s()]|\([^\s()]*\))+)\)|https?:\/\/[^\s<>"]+/gi

const TRAILING_PUNCTUATION = ".,;:!?'"

/** Drop what ends a sentence rather than the URL: `see https://x.test/a.` */
function trimBareUrl(url: string): string {
  // Count once and keep the count as characters are dropped: recounting on
  // every step made a URL followed by thousands of `)` take seconds.
  let open = 0
  let close = 0
  for (const c of url) {
    if (c === '(') open++
    else if (c === ')') close++
  }
  let end = url.length
  for (;;) {
    const c = url[end - 1]
    if (TRAILING_PUNCTUATION.includes(c)) {
      end--
    } else if (c === ')' && open < close) {
      // An unbalanced closing parenthesis belongs to the text around it:
      // `(see https://x.test/a)`.
      close--
      end--
    } else {
      return url.slice(0, end)
    }
  }
}

/** Split a comment body into plain text and http(s) links. */
export function linkSegments(body: string): LinkSegment[] {
  const segments: LinkSegment[] = []
  let last = 0
  for (const match of body.matchAll(LINK_RE)) {
    const [whole, label, labelledUrl] = match
    const url = label === undefined ? trimBareUrl(whole) : labelledUrl
    if (/^https?:\/\/$/i.test(url)) continue
    if (match.index > last) segments.push({ type: 'text', text: body.slice(last, match.index) })
    segments.push({ type: 'link', text: label ?? url, href: url })
    last = match.index + (label === undefined ? url.length : whole.length)
  }
  if (last < body.length) segments.push({ type: 'text', text: body.slice(last) })
  return segments
}

/**
 * A comment body with its links clickable. Everything else is rendered as
 * text, so React escapes it. A click on a link opens it in a new tab and does
 * not reach the comment, whose own click seeks the player.
 */
export function CommentBody({ body }: { body: string }) {
  return (
    <>
      {linkSegments(body).map((s, i) =>
        s.type === 'text' ? (
          <React.Fragment key={i}>{s.text}</React.Fragment>
        ) : (
          <a
            key={i}
            href={s.href}
            // A label can read like another address; the tooltip shows the real one.
            title={s.href}
            target="_blank"
            rel="noopener noreferrer"
            onClick={(e) => e.stopPropagation()}
            className="text-accent underline underline-offset-2 hover:opacity-80 [overflow-wrap:anywhere]"
          >
            {s.text}
          </a>
        ),
      )}
    </>
  )
}
