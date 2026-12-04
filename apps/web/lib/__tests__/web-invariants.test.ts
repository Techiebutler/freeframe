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

function parseTsxWithChecker(
  src: string,
  fileName = 'test.tsx',
): { sf: ts.SourceFile; checker: ts.TypeChecker } {
  const sf = ts.createSourceFile(fileName, src, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  const host: ts.CompilerHost = {
    getSourceFile: (f) => (f === fileName ? sf : undefined),
    writeFile: () => {},
    getCurrentDirectory: () => '',
    getDirectories: () => [],
    fileExists: (f) => f === fileName,
    readFile: (f) => (f === fileName ? src : undefined),
    getCanonicalFileName: (f) => f,
    useCaseSensitiveFileNames: () => true,
    getNewLine: () => '\n',
    getDefaultLibFileName: () => 'lib.d.ts',
  }
  const program = ts.createProgram(
    [fileName],
    { noLib: true, jsx: ts.JsxEmit.Preserve, target: ts.ScriptTarget.Latest },
    host,
  )
  return { sf, checker: program.getTypeChecker() }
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

/** Resolve an identifier through TypeScript's symbol checker so every JS/TS scope
 * (including catch bindings, parameters, destructuring, and shadowed blocks) is exact.
 * Fails closed (returns null) for aliases, catch bindings, parameters, or imports. */
function resolveIdentifierHandler(
  id: ts.Identifier,
  checker: ts.TypeChecker,
): ts.FunctionLikeDeclarationBase | null {
  const sym = checker.getSymbolAtLocation(id)
  const decl = sym?.valueDeclaration ?? sym?.declarations?.[0]
  if (!decl) return null
  if (ts.isFunctionDeclaration(decl)) return decl
  if (ts.isVariableDeclaration(decl)) {
    if (ts.isCatchClause(decl.parent) || !decl.initializer) return null
    return unwrapHandlerFunction(decl.initializer)
  }
  return null
}

/** If a handler is a thin delegating wrapper like `(e) => handleKeyDown(e)` or
 * `(e) => { handleKeyDown(e) }`, follow the local target handler through the checker. */
function unwrapDelegatingHandler(
  fn: ts.FunctionLikeDeclarationBase,
  checker: ts.TypeChecker,
  seen = new Set<ts.FunctionLikeDeclarationBase>(),
): ts.FunctionLikeDeclarationBase {
  if (seen.has(fn) || !fn.body) return fn
  seen.add(fn)
  let callExpr: ts.CallExpression | null = null
  if (ts.isCallExpression(fn.body)) {
    callExpr = fn.body
  } else if (ts.isBlock(fn.body) && fn.body.statements.length === 1) {
    const stmt = fn.body.statements[0]
    if (ts.isExpressionStatement(stmt) && ts.isCallExpression(stmt.expression)) {
      callExpr = stmt.expression
    } else if (ts.isReturnStatement(stmt) && stmt.expression && ts.isCallExpression(stmt.expression)) {
      callExpr = stmt.expression
    }
  }
  if (callExpr && ts.isIdentifier(callExpr.expression) && callExpr.expression.text !== 'isSendEnter') {
    const target = resolveIdentifierHandler(callExpr.expression, checker)
    if (target) {
      return unwrapDelegatingHandler(target, checker, seen)
    }
  }
  return fn
}

function resolveOnKeyDownHandler(
  attr: ts.JsxAttribute,
  checker: ts.TypeChecker,
): ts.FunctionLikeDeclarationBase | null {
  if (!attr.initializer || !ts.isJsxExpression(attr.initializer) || !attr.initializer.expression) {
    return null
  }
  const expr = attr.initializer.expression
  const inline = unwrapHandlerFunction(expr)
  if (inline) return unwrapDelegatingHandler(inline, checker)
  if (ts.isIdentifier(expr)) {
    const resolved = resolveIdentifierHandler(expr, checker)
    return resolved ? unwrapDelegatingHandler(resolved, checker) : null
  }
  return null
}

function callsFunctionInFile(sf: ts.SourceFile, fnName: string): boolean {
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
  visit(sf)
  return found
}

/** True only when `fn`'s own body directly invokes `fnName(...)` (ignoring nested function bodies). */
function handlerCallsFunction(fn: ts.FunctionLikeDeclarationBase, fnName: string): boolean {
  if (!fn.body) return false
  let found = false
  function visit(node: ts.Node) {
    if (found || ts.isFunctionLike(node)) return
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
  visit(fn.body)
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

/** True when `fn`'s own body checks `key === 'Enter'` or `switch (e.key) { case 'Enter': ... }`
 * (ignoring nested function bodies). */
function checksRawEnterKey(fn: ts.FunctionLikeDeclarationBase): boolean {
  if (!fn.body) return false
  let found = false
  function visit(node: ts.Node) {
    if (found || ts.isFunctionLike(node)) return
    if (ts.isBinaryExpression(node) && EQ_OPS.has(node.operatorToken.kind)) {
      if (
        (isKeyExpr(node.left) && isEnterLiteral(node.right)) ||
        (isEnterLiteral(node.left) && isKeyExpr(node.right))
      ) {
        found = true
        return
      }
    }
    if (ts.isSwitchStatement(node) && isKeyExpr(node.expression)) {
      for (const clause of node.caseBlock.clauses) {
        if (ts.isCaseClause(clause) && isEnterLiteral(clause.expression)) {
          found = true
          return
        }
      }
    }
    ts.forEachChild(node, visit)
  }
  visit(fn.body)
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
      const { sf, checker } = parseTsxWithChecker(readWebFile(rel), rel)
      const textareas = findTextareaElements(sf)
      expect(textareas.length, `${rel} must render at least one <textarea>`).toBeGreaterThan(0)
      expect(callsFunctionInFile(sf, 'useAutoGrow'), `${rel} must call useAutoGrow`).toBe(true)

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
        const handler = resolveOnKeyDownHandler(keyDownAttr, checker)
        expect(handler, `Could not resolve <textarea> onKeyDown handler in ${rel}`).not.toBeNull()
        expect(
          handlerCallsFunction(handler!, 'isSendEnter'),
          `<textarea> onKeyDown handler in ${rel} must call isSendEnter`,
        ).toBe(true)
      }
      expect(keyDownCount, `${rel} must have at least one <textarea> using isSendEnter`).toBeGreaterThan(0)
    }
  })

  it('forbids hand-rolling scrollHeight auto-grow or textarea Enter-submit in components/review/', () => {
    for (const rel of reviewComponentFiles()) {
      const { sf, checker } = parseTsxWithChecker(readWebFile(rel), rel)

      // No review component should hand-roll scrollHeight sizing; use useAutoGrow.
      expect(
        touchesScrollHeight(sf),
        `${rel} touches scrollHeight directly; reuse useAutoGrow from '@/hooks/use-auto-grow'`,
      ).toBe(false)

      // Inspect every <textarea> onKeyDown handler via TypeScript symbol resolution.
      for (const el of findTextareaElements(sf)) {
        const keyDownAttr = getJsxAttr(el, 'onKeyDown')
        if (!keyDownAttr) continue
        const handler = resolveOnKeyDownHandler(keyDownAttr, checker)
        expect(
          handler,
          `Could not resolve <textarea> onKeyDown handler in ${rel}`,
        ).not.toBeNull()
        if (checksRawEnterKey(handler!)) {
          expect(
            handlerCallsFunction(handler!, 'isSendEnter'),
            `<textarea> onKeyDown in ${rel} hand-rolls Enter handling; reuse isSendEnter from '@/lib/utils'`,
          ).toBe(true)
        }
      }
    }
  })

  it('resolves textarea onKeyDown handlers via TS symbol checker and rejects bypasses', () => {
    // Two components in the same file defining `handleKeyDown`: second resolves to its own handler
    const twoComponents = parseTsxWithChecker(`
      function Good() {
        const handleKeyDown = (e: KeyboardEvent) => { if (isSendEnter(e)) submit() }
        return <textarea onKeyDown={handleKeyDown} />
      }
      function Bad() {
        const handleKeyDown = (e: KeyboardEvent) => { if (e.key === 'Enter') submit() }
        return <textarea onKeyDown={handleKeyDown} />
      }
    `)
    const [goodTa, badTa] = findTextareaElements(twoComponents.sf)
    const goodHandler = resolveOnKeyDownHandler(getJsxAttr(goodTa, 'onKeyDown')!, twoComponents.checker)
    const badHandler = resolveOnKeyDownHandler(getJsxAttr(badTa, 'onKeyDown')!, twoComponents.checker)
    expect(goodHandler).not.toBeNull()
    expect(handlerCallsFunction(goodHandler!, 'isSendEnter')).toBe(true)
    expect(badHandler).not.toBeNull()
    expect(checksRawEnterKey(badHandler!)).toBe(true)
    expect(handlerCallsFunction(badHandler!, 'isSendEnter')).toBe(false)

    // Shadowed alias, parameter, and catch binding all fail closed (return null)
    for (const src of [
      `
        function handleKeyDown(e: KeyboardEvent) { if (isSendEnter(e)) submit() }
        function Comp() {
          const handleKeyDown = legacyHandler
          return <textarea onKeyDown={handleKeyDown} />
        }
      `,
      `
        function handleKeyDown(e: KeyboardEvent) { if (isSendEnter(e)) submit() }
        function Comp({ handleKeyDown }: { handleKeyDown: any }) {
          return <textarea onKeyDown={handleKeyDown} />
        }
      `,
      `
        function handleKeyDown(e: KeyboardEvent) { if (isSendEnter(e)) submit() }
        function Comp() {
          try {} catch (handleKeyDown) {
            return <textarea onKeyDown={handleKeyDown} />
          }
        }
      `,
    ]) {
      const parsed = parseTsxWithChecker(src)
      expect(
        resolveOnKeyDownHandler(getJsxAttr(findTextareaElements(parsed.sf)[0], 'onKeyDown')!, parsed.checker),
      ).toBeNull()
    }

    // Unused nested function calling isSendEnter must not satisfy the outer handler
    const nestedUnused = parseTsxWithChecker(`
      function Comp() {
        const onKey = (e: KeyboardEvent) => {
          const unused = () => isSendEnter(e)
          if (e.key === 'Enter') submit()
        }
        return <textarea onKeyDown={onKey} />
      }
    `)
    const nestedHandler = resolveOnKeyDownHandler(
      getJsxAttr(findTextareaElements(nestedUnused.sf)[0], 'onKeyDown')!,
      nestedUnused.checker,
    )!
    expect(checksRawEnterKey(nestedHandler)).toBe(true)
    expect(handlerCallsFunction(nestedHandler, 'isSendEnter')).toBe(false)

    // Delegating arrow wrapper calling a hand-rolled switch(e.key) handler is resolved and caught
    const wrappedSwitch = parseTsxWithChecker(`
      function Comp() {
        function handleKeyDown(e: KeyboardEvent) {
          switch (e.key) { case 'Enter': submit(); break }
        }
        return <textarea onKeyDown={(e) => handleKeyDown(e)} />
      }
    `)
    const switchHandler = resolveOnKeyDownHandler(
      getJsxAttr(findTextareaElements(wrappedSwitch.sf)[0], 'onKeyDown')!,
      wrappedSwitch.checker,
    )!
    expect(checksRawEnterKey(switchHandler)).toBe(true)
    expect(handlerCallsFunction(switchHandler, 'isSendEnter')).toBe(false)

    // Commented-out isSendEnter must not pass
    const commentedOut = parseTsxWithChecker(`
      function Comp() {
        const onKey = (e: KeyboardEvent) => {
          // isSendEnter(e)
          if (e.key === 'Enter') submit()
        }
        return <textarea onKeyDown={onKey} />
      }
    `)
    const commentedHandler = resolveOnKeyDownHandler(
      getJsxAttr(findTextareaElements(commentedOut.sf)[0], 'onKeyDown')!,
      commentedOut.checker,
    )!
    expect(checksRawEnterKey(commentedHandler)).toBe(true)
    expect(handlerCallsFunction(commentedHandler, 'isSendEnter')).toBe(false)

    // Generic React.useCallback, async object-literal return type, and `$`-prefixed names all resolve
    const complex = parseTsxWithChecker(`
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
    const [ta1, ta2] = findTextareaElements(complex.sf)
    expect(
      handlerCallsFunction(resolveOnKeyDownHandler(getJsxAttr(ta1, 'onKeyDown')!, complex.checker)!, 'isSendEnter'),
    ).toBe(true)
    expect(
      handlerCallsFunction(resolveOnKeyDownHandler(getJsxAttr(ta2, 'onKeyDown')!, complex.checker)!, 'isSendEnter'),
    ).toBe(true)
  })
})
