'use client'

import * as React from 'react'
import { Upload, X, Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'

import { api } from '@/lib/api'
import { withBasePath } from '@/lib/base-path'
import { logoUrlFromApi } from '@/lib/branding-logo'
import { useT } from '@/lib/i18n/use-t'

const TYPE_MAP: Record<string, string> = {
  logo_light: 'logo-light',
  logo_dark: 'logo-dark',
  favicon: 'favicon',
  apple_icon: 'apple-icon',
  login_logo: 'login-logo',
}

// Browsers ignore an `accept` list of human-readable labels ("ICO,PNG"), so map the
// labels shown in the helper text to tokens a file picker understands.
const ACCEPT_TOKENS: Record<string, string> = {
  PNG: 'image/png,.png',
  SVG: 'image/svg+xml,.svg',
  WEBP: 'image/webp,.webp',
  ICO: 'image/x-icon,image/vnd.microsoft.icon,.ico',
  JPG: 'image/jpeg,.jpg,.jpeg',
  JPEG: 'image/jpeg,.jpg,.jpeg',
}

interface BrandingLogoUploadProps {
  slotKey: string
  label: string
  /** One line on where the image is used. Kept short: five of these sit in a
   *  grid together, and a paragraph each turns the section into a wall. */
  description: string
  acceptedFormats: string[]
  minResolution: string
  currentUrl: string | null
  defaultUrl?: string
  previewBg?: string
  disabled?: boolean
  onUpload: (url: string, key: string) => void
  onRemove: () => void
}

export function BrandingLogoUpload({
  slotKey,
  label,
  description,
  acceptedFormats,
  minResolution,
  currentUrl,
  defaultUrl,
  previewBg = 'bg-zinc-900',
  disabled,
  onUpload,
  onRemove,
}: BrandingLogoUploadProps) {
  const t = useT()
  const fileInputRef = React.useRef<HTMLInputElement>(null)
  const [uploading, setUploading] = React.useState(false)
  const [error, setError] = React.useState<string | null>(null)

  async function handleFile(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0]
    if (!file) return
    e.target.value = ''

    setError(null)

    if (file.size > 2 * 1024 * 1024) {
      setError(t('admin.branding.fileTooLarge'))
      return
    }

    setUploading(true)
    try {
      // Step 1: Get presigned URL. The signature covers the content type, so the same
      // value has to go on the PUT below — browsers report an empty file.type for .ico.
      const uploadKey = slotKey.replace(/_/g, '-')
      const contentType = file.type || 'image/png'
      const presignData = await api.post<{ upload_url: string; key: string }>(
        `/instance/branding/${uploadKey}-upload?content_type=${encodeURIComponent(contentType)}`
      )
      const { upload_url: presignedUrl, key: s3Key } = presignData

      // Step 2: Upload to S3 via nginx proxy
      const uploadRes = await fetch(presignedUrl, {
        method: 'PUT',
        body: file,
        headers: { 'Content-Type': contentType },
      })
      if (!uploadRes.ok) throw new Error(t('admin.branding.failedToUploadFile'))

      // Step 3: Update branding with new key
      const updateBody: Record<string, string> = {}
      updateBody[`${slotKey}_key`] = s3Key
      const updated = await api.put<{
        logo_light_url?: string
        logo_dark_url?: string
        favicon_url?: string
        apple_icon_url?: string
        login_logo_url?: string
      }>('/instance/branding', updateBody)

      // Extract the URL
      const urlKey = `${slotKey}_url`
      const logoUrl = logoUrlFromApi(updated[urlKey as keyof typeof updated])
      if (logoUrl) {
        onUpload(logoUrl, s3Key)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : t('admin.branding.uploadFailed'))
    } finally {
      setUploading(false)
    }
  }

  async function handleRemove() {
    setError(null)
    const type = TYPE_MAP[slotKey]
    if (!type) {
      setError(t('admin.branding.unknownLogoType'))
      return
    }
    try {
      await api.delete(`/instance/branding/logo/${type}`)
      onRemove()
    } catch (err) {
      setError(err instanceof Error ? err.message : t('admin.branding.resetFailed'))
    }
  }

  const acceptString = acceptedFormats
    .map((format) => ACCEPT_TOKENS[format.toUpperCase()] ?? `.${format.toLowerCase()}`)
    .join(',')
  const hasLogo = !!currentUrl

  return (
    <div className="flex items-start gap-4 p-4 rounded-lg border border-border bg-bg-secondary">
      <div
        className={`h-16 w-16 rounded-xl border border-border flex items-center justify-center overflow-hidden shrink-0 ${previewBg}`}
      >
        {currentUrl ? (
          // eslint-disable-next-line @next/next/no-img-element
          <img src={currentUrl} alt={label} className="h-full w-full object-contain p-1" />
        ) : (
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={withBasePath(defaultUrl || '/logo-icon.png')}
            alt={t('admin.branding.defaultAlt')}
            className="h-full w-full object-contain p-1 opacity-40"
          />
        )}
      </div>

      <div className="flex-1 min-w-0">
        <p className="text-sm font-medium text-text-primary">{label}</p>
        <p className="text-xs text-text-tertiary mt-0.5 mb-3">{description}</p>

        {error && (
          <p className="text-xs text-status-error mb-2">{error}</p>
        )}

        <div className="flex items-center gap-2 flex-wrap">
          <input
            ref={fileInputRef}
            type="file"
            accept={acceptString}
            className="hidden"
            onChange={handleFile}
            disabled={disabled || uploading}
          />
          <Button
            variant="secondary"
            size="sm"
            onClick={() => fileInputRef.current?.click()}
            disabled={disabled || uploading}
          >
            {uploading ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Upload className="h-3.5 w-3.5" />
            )}
            {hasLogo ? t('admin.branding.replace') : t('common.upload')}
          </Button>
          {hasLogo && (
            <Button
              variant="ghost"
              size="sm"
              onClick={handleRemove}
              disabled={disabled || uploading}
              className="text-status-error hover:text-status-error hover:bg-status-error/10"
            >
              <X className="h-3.5 w-3.5" />
              {t('common.remove')}
            </Button>
          )}
        </div>

        <p className="text-2xs text-text-tertiary mt-2">
          {acceptedFormats.join(' · ')} · {minResolution} · {t('admin.branding.max2mb')}
        </p>
      </div>
    </div>
  )
}
