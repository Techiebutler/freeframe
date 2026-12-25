'use client'

import * as React from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { AlertTriangle } from 'lucide-react'
import { cn } from '@/lib/utils'
import { Button } from './button'

interface ConfirmDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  title: string
  description?: string
  confirmLabel?: string
  cancelLabel?: string
  variant?: 'danger' | 'default'
  loading?: boolean
  /** Message from a rejected onConfirm — the dialog stays open so the caller can explain the failure. */
  error?: string | null
  /** Holds the confirm button disabled, e.g. until a typed confirmation matches. */
  confirmDisabled?: boolean
  /** Extra content between the description and the buttons, such as a confirmation field. */
  children?: React.ReactNode
  onConfirm: () => void | Promise<void>
  /**
   * Where the keyboard focus goes on close: call `preventDefault()` and focus
   * it here. Without this it falls to <body>. Radix returns it only to a
   * Dialog.Trigger, and this dialog has none.
   */
  onCloseAutoFocus?: (event: Event) => void
}

export function ConfirmDialog({
  open,
  onOpenChange,
  title,
  description,
  confirmLabel = 'Confirm',
  cancelLabel = 'Cancel',
  variant = 'default',
  loading = false,
  error,
  confirmDisabled = false,
  children,
  onConfirm,
  onCloseAutoFocus,
}: ConfirmDialogProps) {
  const [isLoading, setIsLoading] = React.useState(false)

  async function handleConfirm() {
    if (confirmDisabled) return
    setIsLoading(true)
    try {
      await onConfirm()
      onOpenChange(false)
    } catch {
      // let caller handle errors
    } finally {
      setIsLoading(false)
    }
  }

  const busy = loading || isLoading

  return (
    <Dialog.Root open={open} onOpenChange={(next) => { if (!busy) onOpenChange(next) }}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-black/60 backdrop-blur-sm data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0" />
        <Dialog.Content
          onCloseAutoFocus={onCloseAutoFocus}
          className={cn(
            'fixed left-1/2 top-1/2 z-50 w-full max-w-sm -translate-x-1/2 -translate-y-1/2 data-[state=open]:slide-in-from-left-1/2 data-[state=open]:slide-in-from-top-[48%] data-[state=closed]:slide-out-to-left-1/2 data-[state=closed]:slide-out-to-top-[48%]',
            'rounded-xl border border-border bg-bg-secondary shadow-xl p-6',
            'data-[state=open]:animate-in data-[state=closed]:animate-out',
            'data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0',
            'data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95',
          )}
        >
          <div className="flex gap-4">
            {variant === 'danger' && (
              <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-status-error/10">
                <AlertTriangle className="h-5 w-5 text-status-error" />
              </div>
            )}
            <div className="flex-1 min-w-0">
              <Dialog.Title className="text-sm font-semibold text-text-primary">
                {title}
              </Dialog.Title>
              {description && (
                <Dialog.Description className="mt-1.5 text-sm text-text-tertiary leading-relaxed">
                  {description}
                </Dialog.Description>
              )}
            </div>
          </div>

          {children && <div className="mt-4">{children}</div>}

          {error && (
            <p role="alert" className="mt-3 text-xs text-status-error">{error}</p>
          )}

          <div className="flex items-center justify-end gap-2 mt-5">
            <Button
              variant="secondary"
              size="sm"
              onClick={() => onOpenChange(false)}
              disabled={busy}
            >
              {cancelLabel}
            </Button>
            <Button
              variant={variant === 'danger' ? 'destructive' : 'primary'}
              size="sm"
              onClick={handleConfirm}
              loading={busy}
              disabled={confirmDisabled}
            >
              {confirmLabel}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
