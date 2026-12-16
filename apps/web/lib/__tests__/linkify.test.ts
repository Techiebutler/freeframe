import { describe, it, expect } from 'vitest'
import { linkSegments } from '../linkify'

const text = (t: string) => ({ type: 'text', text: t })
const link = (t: string, href: string) => ({ type: 'link', text: t, href })

describe('linkSegments', () => {
  it('leaves a body without links as one text segment', () => {
    expect(linkSegments('Cut 2s earlier, please.')).toEqual([text('Cut 2s earlier, please.')])
  })

  it('returns nothing for an empty body', () => {
    expect(linkSegments('')).toEqual([])
  })

  it('turns [label](url) into a link that shows the label', () => {
    expect(linkSegments('See [the cut](https://example.com/f/123456) here')).toEqual([
      text('See '),
      link('the cut', 'https://example.com/f/123456'),
      text(' here'),
    ])
  })

  it('keeps umlauts, dashes and a bracketed prefix around a labelled link', () => {
    expect(
      linkSegments('[Werkbank] Fachwort BMS – [281-fw-bms.mov](https://cloud.example.com/f/123456)'),
    ).toEqual([
      text('[Werkbank] Fachwort BMS – '),
      link('281-fw-bms.mov', 'https://cloud.example.com/f/123456'),
    ])
    expect(linkSegments('[Grüße – Übergang](http://example.com/ä)')).toEqual([
      link('Grüße – Übergang', 'http://example.com/ä'),
    ])
  })

  it('links a bare URL with the URL as its text', () => {
    expect(linkSegments('see https://example.com/a?b=1#c now')).toEqual([
      text('see '),
      link('https://example.com/a?b=1#c', 'https://example.com/a?b=1#c'),
      text(' now'),
    ])
  })

  it('leaves sentence punctuation after a bare URL out of the link', () => {
    for (const p of ['.', ',', '!', '?', ':', ';', "'", '...']) {
      expect(linkSegments(`at https://example.com/a${p}`)).toEqual([
        text('at '),
        link('https://example.com/a', 'https://example.com/a'),
        text(p),
      ])
    }
  })

  it('leaves a closing parenthesis out of a bare URL unless the URL opened it', () => {
    expect(linkSegments('(see https://example.com/a).')).toEqual([
      text('(see '),
      link('https://example.com/a', 'https://example.com/a'),
      text(').'),
    ])
    expect(linkSegments('https://en.wikipedia.org/wiki/Cut_(film)')).toEqual([
      link('https://en.wikipedia.org/wiki/Cut_(film)', 'https://en.wikipedia.org/wiki/Cut_(film)'),
    ])
    expect(linkSegments('(see https://en.wikipedia.org/wiki/Cut_(film))')).toEqual([
      text('(see '),
      link('https://en.wikipedia.org/wiki/Cut_(film)', 'https://en.wikipedia.org/wiki/Cut_(film)'),
      text(')'),
    ])
  })

  it('allows balanced parentheses in a labelled URL', () => {
    expect(linkSegments('[Cut](https://en.wikipedia.org/wiki/Cut_(film))')).toEqual([
      link('Cut', 'https://en.wikipedia.org/wiki/Cut_(film)'),
    ])
  })

  it('links several links in one body', () => {
    expect(
      linkSegments('[v1](https://example.com/1) vs [v2](https://example.com/2), or https://example.com/3'),
    ).toEqual([
      link('v1', 'https://example.com/1'),
      text(' vs '),
      link('v2', 'https://example.com/2'),
      text(', or '),
      link('https://example.com/3', 'https://example.com/3'),
    ])
  })

  it('accepts an upper-case scheme', () => {
    expect(linkSegments('HTTPS://EXAMPLE.COM')).toEqual([
      link('HTTPS://EXAMPLE.COM', 'HTTPS://EXAMPLE.COM'),
    ])
  })

  it.each([
    '[x](javascript:alert(1))',
    '[click](JaVaScRiPt:alert(document.cookie))',
    '[x](data:text/html,<script>alert(1)</script>)',
    '[x](vbscript:msgbox(1))',
    '[x](//evil.example.com)',
    '[x](/projects/1)',
    '[x](ftp://example.com/a)',
    'javascript:alert(1)',
    'mailto:a@example.com',
  ])('leaves %s as plain text', (body) => {
    expect(linkSegments(body)).toEqual([text(body)])
  })

  it('leaves HTML as text and stops a bare URL at a tag', () => {
    expect(linkSegments('<script>alert(1)</script>')).toEqual([text('<script>alert(1)</script>')])
    expect(linkSegments('<a href="https://example.com">x</a>')).toEqual([
      text('<a href="'),
      link('https://example.com', 'https://example.com'),
      text('">x</a>'),
    ])
  })

  it('leaves a scheme with nothing after it as text', () => {
    expect(linkSegments('https://.')).toEqual([text('https://.')])
    expect(linkSegments('HTTPS://.')).toEqual([text('HTTPS://.')])
  })

  it('stops a bare URL at < or >', () => {
    expect(linkSegments('https://example.com<b>')).toEqual([
      link('https://example.com', 'https://example.com'),
      text('<b>'),
    ])
  })

  it('takes no labelled link across a line break or a space in the URL', () => {
    expect(linkSegments('[a\nb](https://example.com)')).toEqual([
      text('[a\nb]('),
      link('https://example.com', 'https://example.com'),
      text(')'),
    ])
    expect(linkSegments('[x](https://example.com/a b)')).toEqual([
      text('[x]('),
      link('https://example.com/a', 'https://example.com/a'),
      text(' b)'),
    ])
  })

  // Trimming once took quadratic time: 50 000 `)` after a URL froze the tab for
  // about 20 s. Linear, this is a few milliseconds; the budget is generous.
  it('trims a URL followed by thousands of brackets quickly', () => {
    const start = performance.now()
    expect(linkSegments('https://a' + ')'.repeat(50_000))[0]).toEqual(link('https://a', 'https://a'))
    expect(linkSegments('https://a' + '.)'.repeat(25_000))[0]).toEqual(link('https://a', 'https://a'))
    expect(performance.now() - start).toBeLessThan(1000)
  })
})
