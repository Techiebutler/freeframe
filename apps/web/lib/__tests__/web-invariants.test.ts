import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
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

function parseTsx(src: string, fileName = 'test.tsx'): ts.SourceFile {
  return ts.createSourceFile(fileName, src, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
}

function findTextareaElements(
  sf: ts.SourceFile,
): Array<ts.JsxOpeningElement | ts.JsxSelfClosingElement> {
  const found: Array<ts.JsxOpeningElement | ts.JsxSelfClosingElement> = []
  function visit(node: ts.Node) {
    if (
      (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) &&
      ts.isIdentifier(node.tagName) &&
      node.tagName.text === 'textarea'
    ) {
      found.push(node)
    }
    ts.forEachChild(node, visit)
  }
  visit(sf)
  return found
}

function getJsxAttr(
  el: ts.JsxOpeningElement | ts.JsxSelfClosingElement,
  attrName: string,
): ts.JsxAttribute | undefined {
  for (const prop of el.attributes.properties) {
    if (ts.isJsxAttribute(prop) && ts.isIdentifier(prop.name) && prop.name.text === attrName) {
      return prop
    }
  }
  return undefined
}

function unwrapHandlerFunction(expr: ts.Expression): ts.FunctionLikeDeclarationBase | null {
  let cur: ts.Expression = expr
  while (true) {
    if (
      ts.isParenthesizedExpression(cur) ||
      ts.isAsExpression(cur) ||
      ts.isSatisfiesExpression(cur) ||
      ts.isTypeAssertionExpression(cur) ||
      ts.isNonNullExpression(cur)
    ) {
      cur = cur.expression
      continue
    }
    break
  }
  if (ts.isArrowFunction(cur) || ts.isFunctionExpression(cur)) {
    return cur
  }
  if (ts.isCallExpression(cur) && cur.arguments.length > 0) {
    const callee = cur.expression
    const isUseCallback =
      (ts.isIdentifier(callee) && callee.text === 'useCallback') ||
      (ts.isPropertyAccessExpression(callee) && callee.name.text === 'useCallback')
    if (isUseCallback) {
      return unwrapHandlerFunction(cur.arguments[0])
    }
  }
  return null
}

function bindingDeclaresName(name: ts.BindingName, target: string): boolean {
  if (ts.isIdentifier(name)) return name.text === target
  for (const el of name.elements) {
    if (ts.isOmittedExpression(el)) continue
    if (bindingDeclaresName(el.name, target)) return true
  }
  return false
}

/** Resolve a named handler from the nearest enclosing lexical scope of `fromNode`.
 * Returns null if the binding is an alias, parameter, or not a resolvable function. */
function resolveLexicalHandler(
  fromNode: ts.Node,
  name: string,
): ts.FunctionLikeDeclarationBase | null {
  let cur: ts.Node | undefined = fromNode.parent
  while (cur) {
    if (
      ts.isBlock(cur) ||
      ts.isSourceFile(cur) ||
      ts.isModuleBlock(cur) ||
      ts.isCaseClause(cur) ||
      ts.isDefaultClause(cur)
    ) {
      for (const stmt of cur.statements) {
        if (ts.isFunctionDeclaration(stmt) && stmt.name?.text === name) {
          return stmt
        }
        if (ts.isVariableStatement(stmt)) {
          for (const decl of stmt.declarationList.declarations) {
            if (ts.isIdentifier(decl.name) && decl.name.text === name) {
              return decl.initializer ? unwrapHandlerFunction(decl.initializer) : null
            }
            if (!ts.isIdentifier(decl.name) && bindingDeclaresName(decl.name, name)) {
              return null
            }
          }
        }
      }
    }
    if (ts.isFunctionLike(cur)) {
      for (const param of cur.parameters) {
        if (bindingDeclaresName(param.name, name)) {
          return null
        }
      }
    }
    cur = cur.parent
  }
  return null
}

function resolveOnKeyDownHandler(attr: ts.JsxAttribute): ts.FunctionLikeDeclarationBase | null {
  if (!attr.initializer || !ts.isJsxExpression(attr.initializer) || !attr.initializer.expression) {
    return null
  }
  const expr = attr.initializer.expression
  const inline = unwrapHandlerFunction(expr)
  if (inline) return inline
  if (ts.isIdentifier(expr)) {
    return resolveLexicalHandler(attr, expr.text)
  }
  return null
}

function callsFunctionNamed(root: ts.Node, fnName: string): boolean {
  let found = false
  function visit(node: ts.Node) {
    if (found) return
    if (ts.isCallExpression(node)) {
      const callee = node.expression
      if (
        (ts.isIdentifier(callee) && callee.text === fnName) ||
        (ts.isPropertyAccessExpression(callee) && callee.name.text === fnName)
      ) {
        found = true
        return
      }
    }
    ts.forEachChild(node, visit)
  }
  visit(root)
  return found
}

const EQ_OPS = new Set<ts.SyntaxKind>([
  ts.SyntaxKind.EqualsEqualsToken,
  ts.SyntaxKind.EqualsEqualsEqualsToken,
  ts.SyntaxKind.ExclamationEqualsToken,
  ts.SyntaxKind.ExclamationEqualsEqualsToken,
])

function isKeyExpr(node: ts.Expression): boolean {
  return (
    (ts.isIdentifier(node) && node.text === 'key') ||
    (ts.isPropertyAccessExpression(node) && node.name.text === 'key')
  )
}

function isEnterLiteral(node: ts.Expression): boolean {
  return ts.isStringLiteralLike(node) && node.text === 'Enter'
}

function checksRawEnterKey(root: ts.Node): boolean {
  let found = false
  function visit(node: ts.Node) {
    if (found) return
    if (ts.isBinaryExpression(node) && EQ_OPS.has(node.operatorToken.kind)) {
      if (
        (isKeyExpr(node.left) && isEnterLiteral(node.right)) ||
        (isEnterLiteral(node.left) && isKeyExpr(node.right))
      ) {
        found = true
        return
      }
    }
    ts.forEachChild(node, visit)
  }
  visit(root)
  return found
}

function touchesScrollHeight(sf: ts.SourceFile): boolean {
  let found = false
  function visit(node: ts.Node) {
    if (found) return
    if (
      (ts.isPropertyAccessExpression(node) && node.name.text === 'scrollHeight') ||
      (ts.isElementAccessExpression(node) &&
        ts.isStringLiteralLike(node.argumentExpression) &&
        node.argumentExpression.text === 'scrollHeight')
    ) {
      found = true
      return
    }
    ts.forEachChild(node, visit)
  }
  visit(sf)
  return found
}

describe('web repository invariants', () => {
  it('disables ManagedMediaSource in hls.js so iOS Safari uses native HLS', () => {
    const player = readWebFile('hooks/use-video-player.ts')
    expect(player).toContain('preferManagedMediaSource: false')
  })

  it('wires useAutoGrow, isSendEnter, and 16px mobile font size on comment/reply/edit textareas', () => {
    for (const rel of ['components/review/comment-input.tsx', 'components/review/comment-panel.tsx']) {
      const sf = parseTsx(readWebFile(rel), rel)
      const textareas = findTextareaElements(sf)
      expect(textareas.length, `${rel} must render at least one <textarea>`).toBeGreaterThan(0)
      expect(callsFunctionNamed(sf, 'useAutoGrow'), `${rel} must call useAutoGrow`).toBe(true)

      let keyDownCount = 0
      for (const el of textareas) {
        const classAttr = getJsxAttr(el, 'className')
        expect(
          classAttr?.getText(sf) ?? '',
          `Every <textarea> in ${rel} must use 16px mobile font size to prevent iOS Safari zoom`,
        ).toMatch(/(?:^|\s|["'`])(text-\[16px\]|text-base)(?:\s|["'`]|$)/)

        const keyDownAttr = getJsxAttr(el, 'onKeyDown')
        if (!keyDownAttr) continue
        keyDownCount++
        const handler = resolveOnKeyDownHandler(keyDownAttr)
        expect(handler, `Could not resolve <textarea> onKeyDown handler in ${rel}`).not.toBeNull()
        expect(
          callsFunctionNamed(handler!, 'isSendEnter'),
          `<textarea> onKeyDown handler in ${rel} must call isSendEnter`,
        ).toBe(true)
      }
      expect(keyDownCount, `${rel} must have at least one <textarea> using isSendEnter`).toBeGreaterThan(0)
    }
  })

  it('forbids hand-rolling scrollHeight auto-grow or textarea Enter-submit in components/review/', () => {
    for (const rel of reviewComponentFiles()) {
      const sf = parseTsx(readWebFile(rel), rel)

      // No review component should hand-roll scrollHeight sizing; use useAutoGrow.
      expect(
        touchesScrollHeight(sf),
        `${rel} touches scrollHeight directly; reuse useAutoGrow from '@/hooks/use-auto-grow'`,
      ).toBe(false)

      // Inspect every <textarea> onKeyDown handler in its own lexical scope.
      for (const el of findTextareaElements(sf)) {
        const keyDownAttr = getJsxAttr(el, 'onKeyDown')
        if (!keyDownAttr) continue
        const handler = resolveOnKeyDownHandler(keyDownAttr)
        expect(
          handler,
          `Could not resolve <textarea> onKeyDown handler in ${rel}`,
        ).not.toBeNull()
        if (checksRawEnterKey(handler!)) {
          expect(
            callsFunctionNamed(handler!, 'isSendEnter'),
            `<textarea> onKeyDown in ${rel} hand-rolls Enter handling; reuse isSendEnter from '@/lib/utils'`,
          ).toBe(true)
        }
      }
    }
  })

  it('resolves textarea onKeyDown handlers strictly in lexical scope and rejects bypasses', () => {
    // Two components in the same file defining `handleKeyDown`: second must resolve to its own handler
    const twoComponents = parseTsx(`
      function Good() {
        const handleKeyDown = (e: KeyboardEvent) => { if (isSendEnter(e)) submit() }
        return <textarea onKeyDown={handleKeyDown} />
      }
      function Bad() {
        const handleKeyDown = (e: KeyboardEvent) => { if (e.key === 'Enter') submit() }
        return <textarea onKeyDown={handleKeyDown} />
      }
    `)
    const [goodTa, badTa] = findTextareaElements(twoComponents)
    const goodHandler = resolveOnKeyDownHandler(getJsxAttr(goodTa, 'onKeyDown')!)
    const badHandler = resolveOnKeyDownHandler(getJsxAttr(badTa, 'onKeyDown')!)
    expect(goodHandler).not.toBeNull()
    expect(callsFunctionNamed(goodHandler!, 'isSendEnter')).toBe(true)
    expect(badHandler).not.toBeNull()
    expect(checksRawEnterKey(badHandler!)).toBe(true)
    expect(callsFunctionNamed(badHandler!, 'isSendEnter')).toBe(false)

    // Shadowed alias must return null instead of falling back to an outer function
    const shadowedAlias = parseTsx(`
      function handleKeyDown(e: KeyboardEvent) { if (isSendEnter(e)) submit() }
      function Comp() {
        const handleKeyDown = legacyHandler
        return <textarea onKeyDown={handleKeyDown} />
      }
    `)
    expect(
      resolveOnKeyDownHandler(getJsxAttr(findTextareaElements(shadowedAlias)[0], 'onKeyDown')!),
    ).toBeNull()

    // Parameter shadowing an outer handler must return null (fail closed)
    const paramShadowed = parseTsx(`
      function handleKeyDown(e: KeyboardEvent) { if (isSendEnter(e)) submit() }
      function Comp({ handleKeyDown }: { handleKeyDown: any }) {
        return <textarea onKeyDown={handleKeyDown} />
      }
    `)
    expect(
      resolveOnKeyDownHandler(getJsxAttr(findTextareaElements(paramShadowed)[0], 'onKeyDown')!),
    ).toBeNull()

    // Commented-out isSendEnter must not pass
    const commentedOut = parseTsx(`
      function Comp() {
        const onKey = (e: KeyboardEvent) => {
          // isSendEnter(e)
          if (e.key === 'Enter') submit()
        }
        return <textarea onKeyDown={onKey} />
      }
    `)
    const commentedHandler = resolveOnKeyDownHandler(
      getJsxAttr(findTextareaElements(commentedOut)[0], 'onKeyDown')!,
    )!
    expect(checksRawEnterKey(commentedHandler)).toBe(true)
    expect(callsFunctionNamed(commentedHandler, 'isSendEnter')).toBe(false)

    // Generic React.useCallback, async object-literal return type, and `$`-prefixed names all resolve
    const complex = parseTsx(`
      function Comp() {
        const $onKey = React.useCallback<(e: KeyboardEvent) => void>((e) => {
          if (isSendEnter(e)) submit()
        }, [])
        const onAsync = async (e: KeyboardEvent): Promise<{ ok: boolean }> => {
          if (isSendEnter(e)) submit()
          return { ok: true }
        }
        return (
          <>
            <textarea onKeyDown={$onKey} />
            <textarea onKeyDown={onAsync} />
          </>
        )
      }
    `)
    const [ta1, ta2] = findTextareaElements(complex)
    expect(callsFunctionNamed(resolveOnKeyDownHandler(getJsxAttr(ta1, 'onKeyDown')!)!, 'isSendEnter')).toBe(true)
    expect(callsFunctionNamed(resolveOnKeyDownHandler(getJsxAttr(ta2, 'onKeyDown')!)!, 'isSendEnter')).toBe(true)
  })
})
