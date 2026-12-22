import { afterEach, describe, expect, it } from 'vitest'
import { isInDialogOrMenu } from '../key-target'

afterEach(() => { document.body.innerHTML = '' })

describe('isInDialogOrMenu', () => {
  it.each(['dialog', 'menu'])('is true in a %s, at any depth, and on it', (role) => {
    document.body.innerHTML = `<div role="${role}"><p><button></button></p></div>`
    expect(isInDialogOrMenu(document.querySelector('button'))).toBe(true)
    expect(isInDialogOrMenu(document.querySelector('[role]'))).toBe(true)
  })

  it('is false on the page beside one, and for a target that is no element', () => {
    document.body.innerHTML = '<div role="dialog"></div><button></button>'
    expect(isInDialogOrMenu(document.querySelector('button'))).toBe(false)
    expect(isInDialogOrMenu(document)).toBe(false)
    expect(isInDialogOrMenu(window)).toBe(false)
    expect(isInDialogOrMenu(null)).toBe(false)
  })
})
