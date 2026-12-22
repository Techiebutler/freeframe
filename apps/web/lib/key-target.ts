/**
 * Whether a key was pressed in an open dialog or menu. Those sit over the page
 * and use Space, the arrows, letters and Escape themselves, so the page's and
 * the players' own shortcuts leave such a key alone.
 */
export function isInDialogOrMenu(target: EventTarget | null): boolean {
  return target instanceof Element && target.closest('[role="dialog"], [role="menu"]') !== null
}
