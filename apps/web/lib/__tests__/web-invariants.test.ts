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

function unwrapExpr(expr: ts.Expression): ts.Expression {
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
    return cur
  }
}

function unwrapHandlerFunction(expr: ts.Expression): ts.FunctionLikeDeclarationBase | null {
  const cur = unwrapExpr(expr)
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
 * Returns null when the symbol is not a local function declaration or function-valued
 * variable (e.g., catch bindings, parameters, imports, or non-function initializers). */
function resolveIdentifierHandler(
  id: ts.Identifier,
  checker: ts.TypeChecker,
): ts.FunctionLikeDeclarationBase | null {
  const sym = checker.getSymbolAtLocation(id)
  const decls = sym?.declarations ?? (sym?.valueDeclaration ? [sym.valueDeclaration] : [])
  if (decls.length === 0) return null

  const fnImpl = decls.find(
    (d): d is ts.FunctionDeclaration => ts.isFunctionDeclaration(d) && Boolean(d.body),
  )
  if (fnImpl) return fnImpl

  const decl = sym?.valueDeclaration ?? decls[0]
  if (ts.isVariableDeclaration(decl)) {
    if (ts.isCatchClause(decl.parent) || !decl.initializer) return null
    return unwrapHandlerFunction(decl.initializer)
  }
  return null
}

function resolveOnKeyDownHandler(
  attr: ts.JsxAttribute,
  checker: ts.TypeChecker,
): ts.FunctionLikeDeclarationBase | null {
  if (!attr.initializer || !ts.isJsxExpression(attr.initializer) || !attr.initializer.expression) {
    return null
  }
  const expr = unwrapExpr(attr.initializer.expression)
  const inline = unwrapHandlerFunction(expr)
  if (inline) return inline
  if (ts.isIdentifier(expr)) {
    return resolveIdentifierHandler(expr, checker)
  }
  return null
}

function importDeclModuleSpecifier(node: ts.Node): string | null {
  let cur: ts.Node | undefined = node.parent
  while (cur) {
    if (ts.isImportDeclaration(cur)) {
      return ts.isStringLiteralLike(cur.moduleSpecifier) ? cur.moduleSpecifier.text : null
    }
    cur = cur.parent
  }
  return null
}

/** True only when `callee` resolves through TypeScript's symbol checker to an import
 * of `exportName` from `moduleSpec` (rejecting shadowed local definitions or other modules). */
function isImportedFrom(
  callee: ts.Expression,
  moduleSpec: string,
  exportName: string,
  checker: ts.TypeChecker,
): boolean {
  const cur = unwrapExpr(callee)
  if (ts.isIdentifier(cur)) {
    const sym = checker.getSymbolAtLocation(cur)
    for (const decl of sym?.declarations ?? []) {
      if (ts.isImportSpecifier(decl)) {
        const imported = (decl.propertyName ?? decl.name).text
        if (imported === exportName && importDeclModuleSpecifier(decl) === moduleSpec) {
          return true
        }
      }
    }
    return false
  }
  if (ts.isPropertyAccessExpression(cur) && cur.name.text === exportName) {
    const base = unwrapExpr(cur.expression)
    if (ts.isIdentifier(base)) {
      const sym = checker.getSymbolAtLocation(base)
      for (const decl of sym?.declarations ?? []) {
        if (ts.isNamespaceImport(decl) && importDeclModuleSpecifier(decl) === moduleSpec) {
          return true
        }
      }
    }
  }
  return false
}

/** Collect `rootFn` plus any local functions directly invoked by its body (recursively),
 * strictly ignoring uncalled nested function bodies. */
function collectDirectlyInvokedHandlers(
  rootFn: ts.FunctionLikeDeclarationBase,
  checker: ts.TypeChecker,
): ts.FunctionLikeDeclarationBase[] {
  const result: ts.FunctionLikeDeclarationBase[] = []
  const visited = new Set<ts.FunctionLikeDeclarationBase>()

  function scan(fn: ts.FunctionLikeDeclarationBase) {
    if (visited.has(fn) || !fn.body) return
    visited.add(fn)
    result.push(fn)

    function visit(node: ts.Node) {
      if (ts.isFunctionLike(node)) return
      if (ts.isCallExpression(node)) {
        const callee = unwrapExpr(node.expression)
        if (ts.isIdentifier(callee)) {
          const localTarget = resolveIdentifierHandler(callee, checker)
          if (localTarget) scan(localTarget)
        }
      }
      ts.forEachChild(node, visit)
    }
    visit(fn.body)
  }

  scan(rootFn)
  return result
}

function callsImportedInFile(
  sf: ts.SourceFile,
  moduleSpec: string,
  exportName: string,
  checker: ts.TypeChecker,
): boolean {
  let found = false
  function visit(node: ts.Node) {
    if (found) return
    if (ts.isCallExpression(node) && isImportedFrom(node.expression, moduleSpec, exportName, checker)) {
      found = true
      return
    }
    ts.forEachChild(node, visit)
  }
  visit(sf)
  return found
}

/** True only when `fn` (or a local helper directly called by `fn`, excluding uncalled nested
 * function bodies) invokes `exportName` imported from `moduleSpec`. */
function handlerCallsImported(
  fn: ts.FunctionLikeDeclarationBase,
  moduleSpec: string,
  exportName: string,
  checker: ts.TypeChecker,
): boolean {
  for (const target of collectDirectlyInvokedHandlers(fn, checker)) {
    if (!target.body) continue
    let found = false
    const visit = (node: ts.Node) => {
      if (found || ts.isFunctionLike(node)) return
      if (ts.isCallExpression(node) && isImportedFrom(node.expression, moduleSpec, exportName, checker)) {
        found = true
        return
      }
      ts.forEachChild(node, visit)
    }
    visit(target.body)
    if (found) return true
  }
  return false
}

const EQ_OPS = new Set<ts.SyntaxKind>([
  ts.SyntaxKind.EqualsEqualsToken,
  ts.SyntaxKind.EqualsEqualsEqualsToken,
  ts.SyntaxKind.ExclamationEqualsToken,
  ts.SyntaxKind.ExclamationEqualsEqualsToken,
])

function isPropNamed(node: ts.Expression, names: ReadonlySet<string>): boolean {
  const cur = unwrapExpr(node)
  return (
    (ts.isIdentifier(cur) && names.has(cur.text)) ||
    (ts.isPropertyAccessExpression(cur) && names.has(cur.name.text)) ||
    (ts.isElementAccessExpression(cur) &&
      ts.isStringLiteralLike(unwrapExpr(cur.argumentExpression)) &&
      names.has((unwrapExpr(cur.argumentExpression) as ts.StringLiteralLike).text))
  )
}

const KEY_PROPS = new Set(['key', 'code'])
const KEYCODE_PROPS = new Set(['keyCode', 'which'])

function isKeyExpr(node: ts.Expression): boolean {
  return isPropNamed(node, KEY_PROPS)
}

function isKeyCodeExpr(node: ts.Expression): boolean {
  return isPropNamed(node, KEYCODE_PROPS)
}

function isEnterLiteral(node: ts.Expression): boolean {
  const cur = unwrapExpr(node)
  return ts.isStringLiteralLike(cur) && (cur.text === 'Enter' || cur.text === 'NumpadEnter')
}

function isNumeric13(node: ts.Expression): boolean {
  const cur = unwrapExpr(node)
  return ts.isNumericLiteral(cur) && Number(cur.text) === 13
}

/** True when `fn` (or a directly-called local helper, excluding uncalled nested functions)
 * checks raw Enter key handling (`e.key === 'Enter'`, `e['key']`, `e.code`, `switch (e.key)`,
 * `e.keyCode === 13`, `switch (e.keyCode)`, or `['Enter'].includes(e.key)`). */
function checksRawEnterKey(fn: ts.FunctionLikeDeclarationBase, checker: ts.TypeChecker): boolean {
  for (const target of collectDirectlyInvokedHandlers(fn, checker)) {
    if (!target.body) continue
    let found = false
    const visit = (node: ts.Node) => {
      if (found || ts.isFunctionLike(node)) return
      if (ts.isBinaryExpression(node) && EQ_OPS.has(node.operatorToken.kind)) {
        if (
          (isKeyExpr(node.left) && isEnterLiteral(node.right)) ||
          (isEnterLiteral(node.left) && isKeyExpr(node.right)) ||
          (isKeyCodeExpr(node.left) && isNumeric13(node.right)) ||
          (isNumeric13(node.left) && isKeyCodeExpr(node.right))
        ) {
          found = true
          return
        }
      }
      if (ts.isSwitchStatement(node)) {
        if (isKeyExpr(node.expression)) {
          for (const clause of node.caseBlock.clauses) {
            if (ts.isCaseClause(clause) && isEnterLiteral(clause.expression)) {
              found = true
              return
            }
          }
        }
        if (isKeyCodeExpr(node.expression)) {
          for (const clause of node.caseBlock.clauses) {
            if (ts.isCaseClause(clause) && isNumeric13(clause.expression)) {
              found = true
              return
            }
          }
        }
      }
      if (ts.isCallExpression(node)) {
        const callee = unwrapExpr(node.expression)
        let includesRecv: ts.Expression | null = null
        if (ts.isPropertyAccessExpression(callee) && callee.name.text === 'includes') {
          includesRecv = unwrapExpr(callee.expression)
        } else if (ts.isElementAccessExpression(callee)) {
          const propArg = unwrapExpr(callee.argumentExpression)
          if (ts.isStringLiteralLike(propArg) && propArg.text === 'includes') {
            includesRecv = unwrapExpr(callee.expression)
          }
        }
        if (
          includesRecv &&
          ts.isArrayLiteralExpression(includesRecv) &&
          ((includesRecv.elements.some((el) => ts.isExpression(el) && isEnterLiteral(el)) &&
            node.arguments.some((arg) => isKeyExpr(arg))) ||
            (includesRecv.elements.some((el) => ts.isExpression(el) && isNumeric13(el)) &&
              node.arguments.some((arg) => isKeyCodeExpr(arg))))
        ) {
          found = true
          return
        }
      }
      ts.forEachChild(node, visit)
    }
    visit(target.body)
    if (found) return true
  }
  return false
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
      expect(
        callsImportedInFile(sf, '@/hooks/use-auto-grow', 'useAutoGrow', checker),
        `${rel} must call useAutoGrow imported from '@/hooks/use-auto-grow'`,
      ).toBe(true)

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
          handlerCallsImported(handler!, '@/lib/utils', 'isSendEnter', checker),
          `<textarea> onKeyDown handler in ${rel} must call isSendEnter imported from '@/lib/utils'`,
        ).toBe(true)
        expect(
          checksRawEnterKey(handler!, checker),
          `<textarea> onKeyDown handler in ${rel} must not bypass isSendEnter with raw Enter checks`,
        ).toBe(false)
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

      // Inspect every <textarea> onKeyDown handler via TypeScript symbol resolution;
      // raw Enter checks are forbidden even alongside a call to isSendEnter.
      for (const el of findTextareaElements(sf)) {
        const keyDownAttr = getJsxAttr(el, 'onKeyDown')
        if (!keyDownAttr) continue
        const handler = resolveOnKeyDownHandler(keyDownAttr, checker)
        expect(
          handler,
          `Could not resolve <textarea> onKeyDown handler in ${rel}`,
        ).not.toBeNull()
        expect(
          checksRawEnterKey(handler!, checker),
          `<textarea> onKeyDown in ${rel} hand-rolls raw Enter handling; use only isSendEnter from '@/lib/utils'`,
        ).toBe(false)
      }
    }
  })

  it('resolves textarea onKeyDown handlers via TS symbol checker and rejects bypasses', () => {
    // Two components in the same file defining `handleKeyDown`: second resolves to its own handler
    const twoComponents = parseTsxWithChecker(`
      import { isSendEnter } from '@/lib/utils'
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
    const goodHandler = resolveOnKeyDownHandler(getJsxAttr(goodTa, 'onKeyDown')!, twoComponents.checker)!
    const badHandler = resolveOnKeyDownHandler(getJsxAttr(badTa, 'onKeyDown')!, twoComponents.checker)!
    expect(handlerCallsImported(goodHandler, '@/lib/utils', 'isSendEnter', twoComponents.checker)).toBe(true)
    expect(checksRawEnterKey(badHandler, twoComponents.checker)).toBe(true)
    expect(handlerCallsImported(badHandler, '@/lib/utils', 'isSendEnter', twoComponents.checker)).toBe(false)

    // Shadowed local `isSendEnter` must NOT satisfy the import check
    const shadowedHelper = parseTsxWithChecker(`
      import { isSendEnter } from '@/lib/utils'
      function Comp() {
        const isSendEnter = (e: KeyboardEvent) => e.key === 'Enter'
        const onKey = (e: KeyboardEvent) => { if (isSendEnter(e)) submit() }
        return <textarea onKeyDown={onKey} />
      }
    `)
    const shadowedHandler = resolveOnKeyDownHandler(
      getJsxAttr(findTextareaElements(shadowedHelper.sf)[0], 'onKeyDown')!,
      shadowedHelper.checker,
    )!
    expect(handlerCallsImported(shadowedHandler, '@/lib/utils', 'isSendEnter', shadowedHelper.checker)).toBe(false)
    expect(checksRawEnterKey(shadowedHandler, shadowedHelper.checker)).toBe(true)

    // Shadowed alias, parameter, and catch binding all fail closed (return null)
    for (const src of [
      `
        import { isSendEnter } from '@/lib/utils'
        function handleKeyDown(e: KeyboardEvent) { if (isSendEnter(e)) submit() }
        function Comp() {
          const handleKeyDown = legacyHandler
          return <textarea onKeyDown={handleKeyDown} />
        }
      `,
      `
        import { isSendEnter } from '@/lib/utils'
        function handleKeyDown(e: KeyboardEvent) { if (isSendEnter(e)) submit() }
        function Comp({ handleKeyDown }: { handleKeyDown: any }) {
          return <textarea onKeyDown={handleKeyDown} />
        }
      `,
      `
        import { isSendEnter } from '@/lib/utils'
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
      import { isSendEnter } from '@/lib/utils'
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
    expect(checksRawEnterKey(nestedHandler, nestedUnused.checker)).toBe(true)
    expect(handlerCallsImported(nestedHandler, '@/lib/utils', 'isSendEnter', nestedUnused.checker)).toBe(false)

    // Multi-statement wrapper calling a hand-rolled switch/keyCode/includes handler is caught
    for (const badBody of [
      `switch (e.key) { case 'Enter': submit(); break }`,
      `if (e.keyCode === 13) submit()`,
      `if (['Enter'].includes(e.key)) submit()`,
    ]) {
      const wrapped = parseTsxWithChecker(`
        function Comp() {
          function handleKeyDown(e: KeyboardEvent) { ${badBody} }
          return <textarea onKeyDown={(e) => { track(); handleKeyDown(e) }} />
        }
      `)
      const h = resolveOnKeyDownHandler(
        getJsxAttr(findTextareaElements(wrapped.sf)[0], 'onKeyDown')!,
        wrapped.checker,
      )!
      expect(checksRawEnterKey(h, wrapped.checker)).toBe(true)
      expect(handlerCallsImported(h, '@/lib/utils', 'isSendEnter', wrapped.checker)).toBe(false)
    }

    // Raw Enter alongside isSendEnter (including parenthesized/cast operands or callees) is still flagged
    for (const bypassBody of [
      `if (isSendEnter(e) || e.key === 'Enter') submit()`,
      `if (isSendEnter(e) || (e.key) === ('Enter')) submit()`,
      `if (isSendEnter(e) || (['Enter'].includes)(e.key)) submit()`,
      `if (isSendEnter(e) || (['Enter']['includes'])(e.key)) submit()`,
      `if (e['key'] === 'Enter') submit()`,
      `if (e.code === 'Enter') submit()`,
      `if ([13].includes((e.keyCode))) submit()`,
      `switch (e.keyCode) { case 13: submit(); break }`,
    ]) {
      const bypass = parseTsxWithChecker(`
        import { isSendEnter } from '@/lib/utils'
        function Comp() {
          const onKey = (e: KeyboardEvent) => { ${bypassBody} }
          return <textarea onKeyDown={onKey} />
        }
      `)
      const bh = resolveOnKeyDownHandler(
        getJsxAttr(findTextareaElements(bypass.sf)[0], 'onKeyDown')!,
        bypass.checker,
      )!
      expect(checksRawEnterKey(bh, bypass.checker)).toBe(true)
    }

    // Commented-out isSendEnter must not pass
    const commentedOut = parseTsxWithChecker(`
      import { isSendEnter } from '@/lib/utils'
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
    expect(checksRawEnterKey(commentedHandler, commentedOut.checker)).toBe(true)
    expect(handlerCallsImported(commentedHandler, '@/lib/utils', 'isSendEnter', commentedOut.checker)).toBe(false)

    // Overloaded function, generic React.useCallback, async object-literal return type, and `$`-prefixed names all resolve
    const complex = parseTsxWithChecker(`
      import { isSendEnter } from '@/lib/utils'
      function Comp() {
        function overloaded(e: KeyboardEvent): void
        function overloaded(e: any): void {
          if (isSendEnter(e)) submit()
        }
        const $onKey = React.useCallback<(e: KeyboardEvent) => void>((e) => {
          if (isSendEnter(e)) submit()
        }, [])
        const onAsync = async (e: KeyboardEvent): Promise<{ ok: boolean }> => {
          if (isSendEnter(e)) submit()
          return { ok: true }
        }
        return (
          <>
            <textarea onKeyDown={(overloaded)} />
            <textarea onKeyDown={$onKey} />
            <textarea onKeyDown={onAsync} />
          </>
        )
      }
    `)
    for (const ta of findTextareaElements(complex.sf)) {
      const h = resolveOnKeyDownHandler(getJsxAttr(ta, 'onKeyDown')!, complex.checker)!
      expect(handlerCallsImported(h, '@/lib/utils', 'isSendEnter', complex.checker)).toBe(true)
    }
  })
})
