'use client'

import * as React from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { Keyboard, X } from 'lucide-react'
import { cn } from '@/lib/utils'
import { useT } from '@/lib/i18n/use-t'
import type { MessageKey } from '@/lib/i18n/translate'

// ─── Types ────────────────────────────────────────────────────────────────────

interface ShortcutItem {
  keys: string[]
  labelKey: MessageKey
}

interface ShortcutGroup {
  titleKey: MessageKey
  items: ShortcutItem[]
}

// ─── Shortcut definitions ─────────────────────────────────────────────────────

// Only shortcuts that are actually bound. Keep this in step with the handlers:
// the panel went unmounted for a long time while listing keys nothing handled.
const SHORTCUT_GROUPS: ShortcutGroup[] = [
  {
    titleKey: 'workspace.shortcuts.group.navigation',
    items: [
      { keys: ['⌘', 'K'], labelKey: 'workspace.shortcuts.openPalette' },
      { keys: ['?'], labelKey: 'workspace.shortcuts.showShortcuts' },
    ],
  },
  {
    titleKey: 'workspace.shortcuts.group.review',
    items: [
      { keys: ['Space'], labelKey: 'workspace.shortcuts.playPause' },
      { keys: ['J'], labelKey: 'workspace.shortcuts.playReverse' },
      { keys: ['K'], labelKey: 'workspace.shortcuts.stopPlay' },
      { keys: ['L'], labelKey: 'workspace.shortcuts.playForward' },
    ],
  },
  {
    titleKey: 'workspace.shortcuts.group.project',
    items: [
      { keys: ['⌘', 'A'], labelKey: 'workspace.shortcuts.selectAll' },
      { keys: ['Shift', 'Click'], labelKey: 'workspace.shortcuts.selectRange' },
      { keys: ['⌘', 'Click'], labelKey: 'workspace.shortcuts.toggleSelection' },
      { keys: ['Esc'], labelKey: 'workspace.shortcuts.deselectAll' },
    ],
  },
  {
    titleKey: 'workspace.shortcuts.group.comments',
    items: [
      { keys: ['Enter'], labelKey: 'workspace.shortcuts.postComment' },
      { keys: ['Shift', 'Enter'], labelKey: 'workspace.shortcuts.newLine' },
      { keys: ['Esc'], labelKey: 'workspace.shortcuts.cancelReply' },
    ],
  },
]

// ─── Key badge component ──────────────────────────────────────────────────────

function KeyBadge({ children }: { children: React.ReactNode }) {
  return (
    <kbd className="inline-flex min-w-[1.5rem] items-center justify-center rounded border border-border bg-bg-hover px-1.5 py-0.5 font-mono text-xs text-text-secondary">
      {children}
    </kbd>
  )
}

// ─── Main component ───────────────────────────────────────────────────────────

interface KeyboardShortcutsProps {
  /** Controlled open state — pass from parent if needed */
  open?: boolean
  onOpenChange?: (open: boolean) => void
  /** When true the component manages its own open state via `?` keypress */
  standalone?: boolean
}

export function KeyboardShortcuts({
  open: controlledOpen,
  onOpenChange,
  standalone = false,
}: KeyboardShortcutsProps) {
  const t = useT()
  const [internalOpen, setInternalOpen] = React.useState(false)

  const isOpen = standalone ? internalOpen : (controlledOpen ?? false)
  const setOpen = standalone
    ? setInternalOpen
    : (onOpenChange ?? (() => {}))

  // Register `?` key only when in standalone mode
  React.useEffect(() => {
    if (!standalone) return

    function handleKeyDown(e: KeyboardEvent) {
      const target = e.target as HTMLElement
      const isEditable =
        target.tagName === 'INPUT' ||
        target.tagName === 'TEXTAREA' ||
        target.isContentEditable

      if (isEditable) return

      if (e.key === '?') {
        e.preventDefault()
        setInternalOpen((prev) => !prev)
      }
    }

    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [standalone])

  return (
    <Dialog.Root open={isOpen} onOpenChange={setOpen}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/60 backdrop-blur-sm data-[state=open]:animate-fade-in" />
        <Dialog.Content
          className={cn(
            'fixed left-1/2 top-1/2 z-50 w-full max-w-2xl -translate-x-1/2 -translate-y-1/2',
            'rounded-2xl border border-border bg-bg-elevated shadow-2xl',
            // tailwindcss-animate's enter keyframes keep the centering translate;
            // the custom `animate-slide-down` set `transform` outright, so the
            // panel opened off to the bottom right and then jumped to the middle.
            'data-[state=open]:animate-in data-[state=open]:fade-in-0 data-[state=open]:zoom-in-95',
            'data-[state=open]:slide-in-from-left-1/2 data-[state=open]:slide-in-from-top-[48%]',
            'max-h-[80vh] flex flex-col',
          )}
        >
          {/* Header */}
          <div className="flex items-center justify-between border-b border-border px-6 py-4">
            <div className="flex items-center gap-2">
              <Keyboard className="h-5 w-5 text-text-tertiary" />
              <Dialog.Title className="text-base font-semibold text-text-primary">
                {t('workspace.shortcuts.title')}
              </Dialog.Title>
            </div>
            <Dialog.Close asChild>
              <button className="rounded-md p-1 text-text-tertiary transition-colors hover:bg-bg-hover hover:text-text-primary">
                <X className="h-4 w-4" />
                <span className="sr-only">{t('common.close')}</span>
              </button>
            </Dialog.Close>
          </div>

          {/* Shortcut groups */}
          <div className="flex-1 overflow-y-auto px-6 py-4">
            <div className="grid grid-cols-1 gap-8 sm:grid-cols-2">
              {SHORTCUT_GROUPS.map((group) => (
                <div key={group.titleKey} className="space-y-3">
                  <h3 className="text-2xs font-medium uppercase tracking-wider text-text-tertiary">
                    {t(group.titleKey)}
                  </h3>
                  <div className="space-y-2">
                    {group.items.map((item, idx) => (
                      <div
                        key={idx}
                        className="flex items-center justify-between gap-4"
                      >
                        <span className="text-sm text-text-secondary">
                          {t(item.labelKey)}
                        </span>
                        <div className="flex shrink-0 items-center gap-1">
                          {item.keys.map((key, ki) => (
                            <KeyBadge key={ki}>{key}</KeyBadge>
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </div>

          {/* Footer hint */}
          <div className="border-t border-border px-6 py-3">
            <p className="text-2xs text-text-tertiary">
              {t.rich('workspace.shortcuts.footer', {
                key: (
                  <kbd key="key" className="rounded border border-border px-1 py-0.5 font-mono text-2xs">
                    ?
                  </kbd>
                ),
              })}
            </p>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
