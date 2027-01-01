'use client'

import { useState } from 'react'
import { useBranding } from '@/components/shared/branding-provider'

/** The identity provider's picture; nothing while none is set, or when it does not load. */
export function OidcIcon() {
  const { oidcButtonIconUrl } = useBranding()
  const [failed, setFailed] = useState(false)
  if (!oidcButtonIconUrl || failed) return null
  return (
    // Any address the admin names, so not one next/image could be configured for.
    // eslint-disable-next-line @next/next/no-img-element
    <img
      src={oidcButtonIconUrl}
      alt=""
      referrerPolicy="no-referrer"
      className="h-5 w-5 shrink-0 object-contain"
      onError={() => setFailed(true)}
    />
  )
}
