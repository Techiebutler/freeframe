'use client'

import { useEffect, useState, type ReactNode } from 'react'
import { bootstrapSession, refreshAccessTokenQuietly } from '@/lib/auth'
import { usesRefreshCookie } from '@/lib/auth-transport'
import { currentAppPath, withBasePath } from '@/lib/base-path'
import { useT } from '@/lib/i18n/use-t'

/** Do not start protected requests until the browser has tried its cookie. */
export function AuthBootstrap({ children }: { children: ReactNode }) {
  const [state, setState] = useState<'pending' | 'ready' | 'unavailable'>('pending')
  const [attempt, setAttempt] = useState(0)
  const t = useT()

  useEffect(() => {
    if (!usesRefreshCookie()) {
      setState('ready')
      return
    }
    let active = true
    const pending = attempt ? refreshAccessTokenQuietly({ skipCooldown: true }) : bootstrapSession()
    void pending.then((outcome) => {
      if (!active) return
      if ('token' in outcome) setState('ready')
      else if (outcome.failed === 'transient') setState('unavailable')
      else {
        window.location.replace(withBasePath(`/login?from=${encodeURIComponent(currentAppPath())}`))
      }
    })
    return () => { active = false }
  }, [attempt])

  if (state === 'unavailable') {
    return <div className="p-6" role="alert">
      {t('auth.restoreFailed')}{' '}
      <button className="underline" onClick={() => setAttempt(value => value + 1)}>{t('common.retry')}</button>
    </div>
  }
  if (state !== 'ready') return <p className="p-6" role="status">{t('auth.restoring')}</p>
  return children
}
