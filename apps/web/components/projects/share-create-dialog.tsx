'use client'

import { FileTypeIcon } from '@/components/shared/file-type-icon'
import * as React from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import {
  X,
  Copy,
  Check,
  Globe,
  Pencil,
  ExternalLink,
  FolderIcon,
  Image,
  Film,
  Music,
  Images,
  ChevronRight,
  ChevronLeft,
  ChevronDown,
  MessageSquare,
  CheckCircle2,
  Download,
  Key,
  Clock,
  Droplets,
  LayoutGrid,
  Paintbrush,
} from 'lucide-react'
import * as Switch from '@radix-ui/react-switch'
import { cn, copyToClipboard, dateInputValue, endOfDayISO } from '@/lib/utils'
import { withBasePath } from '@/lib/base-path'
import { Button } from '@/components/ui/button'
import { api } from '@/lib/api'
import { SHARE_PASSWORD_TOO_LONG, sharePasswordTooLong } from '@/lib/share-password'
import { permissionForApprovals, permissionForComments, togglesFrom } from '@/lib/share-permission'
import { appearanceFromDefaults, expiryDateFromDays, useShareLinkDefaults } from '@/lib/share-link-defaults'
import {
  ShareAppearanceFields,
  DEFAULT_SHARE_APPEARANCE,
  appearanceFromView,
} from '@/components/projects/share-appearance-fields'
import type { AssetResponse, Folder, ShareLink, ShareLinkAppearance, ShareLinkDefaults, SharePermission } from '@/types'

// ─── Types ────────────────────────────────────────────────────────────────────

interface ShareCreateDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  projectId: string
  currentFolderId: string | null
  assets: AssetResponse[]
  folders: Folder[]
  preselectedItem?: { type: 'folder' | 'asset'; id: string; name: string } | null
  preselectedItems?: { type: 'folder' | 'asset'; id: string; name: string }[]
  /** Open dialog directly in result phase with a pre-created share link */
  initialResult?: CreatedShareResult | null
  onShareCreated: () => void
  onAdvancedSettings?: (token: string) => void
  /**
   * Whether the dialog opens over a folder view, so "Use my current view" has
   * something on screen to copy. The asset review page passes false.
   */
  currentViewAvailable?: boolean
}

type SelectedItem =
  | { type: 'asset'; id: string; name: string; thumbnailUrl: string | null; assetType: string }
  | { type: 'folder'; id: string; name: string }

interface CreatedShareResult {
  token: string
  title: string
  itemType: 'asset' | 'folder'
  thumbnailUrl: string | null
  assetId?: string | null
  folderId?: string | null
  projectId?: string | null
  short_code?: string | null
}

// ─── Asset type icon helper ──────────────────────────────────────────────────

function AssetTypeIcon({ type, className }: { type: string; className?: string }) {
  switch (type) {
    case 'video':
      return <Film className={className} />
    case 'audio':
      return <Music className={className} />
    case 'image_carousel':
      return <Images className={className} />
    case 'file':
      return <FileTypeIcon kind="generic" className={className} />
    case 'image':
    default:
      return <Image className={className} />
  }
}

// ─── Share URL helper ────────────────────────────────────────────────────────

function buildShareUrl(token: string, shortCode?: string | null): string {
  const path = withBasePath(shortCode ? `/s/${shortCode}` : `/share/${token}`)
  return typeof window !== 'undefined' ? `${window.location.origin}${path}` : path
}

// ─── Copy button ─────────────────────────────────────────────────────────────

type CopyStatus = 'idle' | 'copied' | 'failed'

function useCopyStatus(text: string) {
  const [status, setStatus] = React.useState<CopyStatus>('idle')

  async function copy() {
    const ok = await copyToClipboard(text)
    if (ok) {
      setStatus('copied')
      setTimeout(() => setStatus('idle'), 2000)
    } else {
      setStatus('failed')
      setTimeout(() => setStatus('idle'), 3000)
    }
  }

  return { status, copy }
}

function CopyAnnouncer({ status }: { status: CopyStatus }) {
  return (
    <div className="sr-only" aria-live="polite" role="status">
      {status === 'copied' ? 'URL copied to clipboard' : status === 'failed' ? 'Copy failed' : ''}
    </div>
  )
}

function CopyButton({ text, label }: { text: string; label?: string }) {
  const { status, copy: handleCopy } = useCopyStatus(text)

  return (
    <>
      <CopyAnnouncer status={status} />
      <Button variant="secondary" size="sm" onClick={handleCopy}>
        {status === 'copied' ? (
          <>
            <Check className="h-3.5 w-3.5 text-status-success" />
            {label ? 'Copied!' : ''}
          </>
        ) : status === 'failed' ? (
          <>
            <X className="h-3.5 w-3.5 text-status-error" />
            {label ? 'Failed' : ''}
          </>
        ) : (
          <>
            <Copy className="h-3.5 w-3.5" />
            {label ?? ''}
          </>
        )}
      </Button>
    </>
  )
}

// ─── Share Invite Input (autocomplete for user search) ──────────────────────

interface InviteUser { id: string; name: string; email: string }

function ShareInviteInput({ token, shareLink }: { token: string; shareLink: { asset_id: string | null; folder_id: string | null; project_id?: string | null; permission: string } }) {
  const [query, setQuery] = React.useState('')
  const [suggestions, setSuggestions] = React.useState<InviteUser[]>([])
  const [showDrop, setShowDrop] = React.useState(false)
  const [sent, setSent] = React.useState<string | null>(null)
  const [invitedUsers, setInvitedUsers] = React.useState<InviteUser[]>([])
  const timerRef = React.useRef<ReturnType<typeof setTimeout> | null>(null)
  const ref = React.useRef<HTMLDivElement>(null)

  // Fetch already invited users
  React.useEffect(() => {
    async function loadInvited() {
      try {
        const targetId = shareLink.folder_id || shareLink.asset_id
        if (!targetId) return
        const type = shareLink.folder_id ? 'folders' : 'assets'
        const shares = await api.get<Array<{ shared_with_user_id: string | null; permission: string }>>(`/${type}/${targetId}/direct-shares`)
        if (shares?.length) {
          const userIds = shares.filter(s => s.shared_with_user_id).map(s => s.shared_with_user_id).join(',')
          if (userIds) {
            const users = await api.get<InviteUser[]>(`/users?ids=${userIds}`)
            setInvitedUsers(users)
          }
        }
      } catch {}
    }
    loadInvited()
  }, [shareLink.asset_id, shareLink.folder_id])

  function search(q: string) {
    if (timerRef.current) clearTimeout(timerRef.current)
    if (!q.trim()) { setSuggestions([]); setShowDrop(false); return }
    timerRef.current = setTimeout(async () => {
      try {
        const r = await api.get<InviteUser[]>(`/users/search?q=${encodeURIComponent(q.trim())}`)
        setSuggestions(r)
        setShowDrop(r.length > 0)
      } catch { setSuggestions([]) }
    }, 250)
  }

  async function invite(userId?: string, email?: string) {
    try {
      const body: Record<string, unknown> = { permission: shareLink.permission || 'view', share_token: token }
      if (userId) body.user_id = userId
      if (email) body.email = email
      if (shareLink.folder_id) {
        await api.post(`/folders/${shareLink.folder_id}/share/user`, body)
      } else if (shareLink.asset_id) {
        await api.post(`/assets/${shareLink.asset_id}/share/user`, body)
      } else if (shareLink.project_id) {
        await api.post(`/projects/${shareLink.project_id}/share/user`, body)
      }
      const name = suggestions.find(s => s.id === userId)?.name || email || 'user'
      setSent(name)
      if (userId) {
        const u = suggestions.find(s => s.id === userId)
        if (u) setInvitedUsers(prev => [...prev.filter(p => p.id !== u.id), u])
      }
      setQuery('')
      setSuggestions([])
      setShowDrop(false)
      setTimeout(() => setSent(null), 3000)
    } catch {}
  }

  React.useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setShowDrop(false)
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [])

  return (
    <div className="relative" ref={ref}>
      <input
        type="text"
        value={query}
        onChange={(e) => { setQuery(e.target.value); search(e.target.value) }}
        onFocus={() => suggestions.length > 0 && setShowDrop(true)}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && query.includes('@') && !showDrop) invite(undefined, query.trim())
        }}
        placeholder="Send to name or email"
        className="flex h-9 w-full rounded-md border border-border bg-bg-secondary px-3 text-sm text-text-primary placeholder:text-text-tertiary focus:outline-none focus:border-accent"
      />
      {showDrop && (
        <div className="absolute z-[100] left-0 right-0 mt-1 rounded-lg border border-border bg-bg-secondary shadow-xl overflow-hidden">
          {suggestions.map((u) => (
            <button
              key={u.id}
              onClick={() => invite(u.id, u.email)}
              className="w-full flex items-center gap-3 px-3 py-2 text-left hover:bg-bg-hover transition-colors"
            >
              <div className="h-6 w-6 rounded-full bg-accent/20 flex items-center justify-center shrink-0">
                <span className="text-2xs font-medium text-accent">{(u.name || u.email).charAt(0).toUpperCase()}</span>
              </div>
              <div className="min-w-0 flex-1">
                <p className="text-sm text-text-primary truncate">{u.name}</p>
                <p className="text-2xs text-text-tertiary truncate">{u.email}</p>
              </div>
            </button>
          ))}
        </div>
      )}
      {sent && <p className="text-2xs text-status-success mt-1">Invited {sent}</p>}
      {!sent && !invitedUsers.length && <p className="text-2xs text-text-tertiary mt-1">Type to search or enter email</p>}

      {/* Invited users list */}
      {invitedUsers.length > 0 && (
        <div className="mt-2 space-y-1">
          {invitedUsers.map((u) => (
            <div key={u.id} className="flex items-center gap-2 rounded-md bg-bg-tertiary px-2.5 py-1.5">
              <div className="h-5 w-5 rounded-full bg-accent/20 flex items-center justify-center shrink-0">
                <span className="text-2xs font-medium text-accent">{(u.name || u.email).charAt(0).toUpperCase()}</span>
              </div>
              <span className="text-xs text-text-primary truncate flex-1">{u.name || u.email}</span>
              <span className="text-2xs text-text-tertiary shrink-0">{u.email}</span>
              <button
                onClick={() => setInvitedUsers(prev => prev.filter(p => p.id !== u.id))}
                className="text-text-tertiary hover:text-status-error transition-colors shrink-0"
                title="Remove"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

// ─── Allow approvals row ─────────────────────────────────────────────────────

/** The approvals switch under Comments. It carries a name and a description, since a client choosing it should know what it lets people do. */
function AllowApprovalsRow({ checked, onCheckedChange }: { checked: boolean; onCheckedChange: (checked: boolean) => void }) {
  const id = React.useId()
  return (
    <div className="flex items-center justify-between gap-3 py-2.5">
      <div className="flex items-center gap-2.5 min-w-0">
        <CheckCircle2 className="h-4 w-4 shrink-0 text-text-tertiary" />
        <div className="min-w-0">
          <p id={`${id}-label`} className="text-sm text-text-primary">Allow approvals</p>
          <p id={`${id}-desc`} className="text-2xs text-text-tertiary">Let viewers approve, ask for changes or reject</p>
        </div>
      </div>
      <Switch.Root
        checked={checked}
        onCheckedChange={onCheckedChange}
        aria-labelledby={`${id}-label`}
        aria-describedby={`${id}-desc`}
        className="w-9 h-5 shrink-0 rounded-full relative bg-bg-tertiary border border-border data-[state=checked]:bg-accent transition-colors"
      >
        <Switch.Thumb className="block w-4 h-4 rounded-full bg-white shadow transition-transform translate-x-0.5 data-[state=checked]:translate-x-[18px]" />
      </Switch.Root>
    </div>
  )
}

// ─── Share Config (pre-creation settings) ────────────────────────────────────

interface ShareConfig {
  title: string
  permission: SharePermission
  allowDownloads: boolean
  passphrase: string | null
  expiresAt: string | null
  watermark: boolean
  visibility: 'public' | 'secure'
  appearance: ShareLinkAppearance
}

// ─── Configure Phase ──────────────────────────────────────────────────────────

interface ConfigurePhaseProps {
  defaultTitle: string
  onBack: () => void
  onCreate: (config: ShareConfig) => void
  creating: boolean
  /** Set once the link exists; the settings lock and the footer offers Copy and Close */
  createdUrl: string | null
  onClose: () => void
  /** A single asset makes an asset link, which only takes a theme and accent */
  linkKind: 'asset' | 'collection'
  canCopyCurrentView: boolean
  /**
   * What the settings start on: the instance's share link defaults, or the
   * built-in ones until the settings answer (#704). They are almost always
   * cached already. When they arrive after the phase opened, the settings
   * move to them, unless the person has already changed something here.
   */
  defaults: ShareLinkDefaults
}

function ConfigurePhase({ defaultTitle, onBack, onCreate, creating, createdUrl, onClose, linkKind, canCopyCurrentView, defaults }: ConfigurePhaseProps) {
  const [title, setTitle] = React.useState(defaultTitle)
  // Built in, comments on and downloads off, matching ShareLinkCreate on the
  // API (#266); an admin can change both for the instance (#704). Comments and
  // approvals are one value, so approvals can never show on over comments off.
  const [permission, setPermission] = React.useState<SharePermission>(defaults.permission)
  const [allowDownloads, setAllowDownloads] = React.useState(defaults.allow_download)
  const [passphrase, setPassphrase] = React.useState(false)
  const [passphraseValue, setPassphraseValue] = React.useState('')
  const [showPassphraseInput, setShowPassphraseInput] = React.useState(false)
  const [watermark, setWatermark] = React.useState(false)
  // An expiry default is a number of days, counted from the day the dialog opens.
  const [expiresAt, setExpiresAt] = React.useState(() => expiryDateFromDays(defaults.expires_in_days))
  const [visibility, setVisibility] = React.useState<'public' | 'secure'>('public')
  // The link's own look, editable right here. It starts on the share link
  // defaults, not on the viewer's current view, so a link never depends on how
  // one browser happened to be set up. "Use my current view" inside the block
  // copies the view in once, at the click. No accent: the link falls back to
  // the project's branding colour, then the instance's.
  const [appearance, setAppearance] = React.useState<ShareLinkAppearance>(() => appearanceFromDefaults(defaults))
  // Defaults that arrive after the phase opened replace the ones it started on,
  // as long as nothing has been touched: a click or an edit anywhere in the
  // settings counts, so a choice the person made is never overwritten.
  // Adjusted during render rather than in an effect.
  const defaultsKey = JSON.stringify(defaults)
  const [appliedDefaultsKey, setAppliedDefaultsKey] = React.useState(defaultsKey)
  const [touched, setTouched] = React.useState(false)
  if (appliedDefaultsKey !== defaultsKey && !touched) {
    setAppliedDefaultsKey(defaultsKey)
    setPermission(defaults.permission)
    setAllowDownloads(defaults.allow_download)
    setExpiresAt(expiryDateFromDays(defaults.expires_in_days))
    setAppearance(appearanceFromDefaults(defaults))
  }
  const markTouched = () => {
    if (!touched) setTouched(true)
  }
  const [showAppearance, setShowAppearance] = React.useState(false)
  const { status: copyStatus, copy } = useCopyStatus(createdUrl ?? '')

  function handleCreate() {
    onCreate({
      title: title.trim() || defaultTitle,
      permission,
      allowDownloads,
      passphrase: passphrase && passphraseValue ? passphraseValue : null,
      expiresAt: expiresAt || null,
      watermark,
      visibility,
      appearance,
    })
  }

  return (
    <>
      {/* Header */}
      <div className="flex items-center justify-between border-b border-border px-5 py-4">
        <div className="flex items-center gap-2 min-w-0">
          {!createdUrl && (
            <button onClick={onBack} className="text-text-tertiary hover:text-text-primary transition-colors shrink-0">
              <ChevronLeft className="h-4 w-4" />
            </button>
          )}
          <Dialog.Title className="text-sm font-semibold text-text-primary truncate">
            {createdUrl ? 'Share Link Created' : 'Configure Share Link'}
          </Dialog.Title>
        </div>
        <Dialog.Close className="text-text-tertiary hover:text-text-primary transition-colors">
          <X className="h-4 w-4" />
        </Dialog.Close>
      </div>

      {/* Content — locked once the link exists, since the settings are already
          applied. The scrollbar's space stays reserved (`[scrollbar-gutter:stable]`)
          so the content box keeps one width: hiding the grid-only rows on list
          layout made the scrollbar come and go, which visibly widened the dialog. */}
      <fieldset
        disabled={!!createdUrl}
        onClickCapture={markTouched}
        onChangeCapture={markTouched}
        onKeyDownCapture={markTouched}
        className="px-5 py-4 space-y-4 max-h-[60vh] overflow-y-auto min-w-0 disabled:opacity-60 [scrollbar-gutter:stable]"
      >
        {/* Link name */}
        <div className="space-y-1.5">
          <label className="text-xs font-medium text-text-secondary">Link name</label>
          <input
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder={defaultTitle}
            className="flex h-9 w-full rounded-md border border-border bg-bg-secondary px-3 text-sm text-text-primary placeholder:text-text-tertiary focus:outline-none focus:border-accent"
          />
        </div>

        <div className="space-y-1">
          {/* Visibility */}
          <div className="flex items-center justify-between py-2.5">
            <div className="flex items-center gap-2.5">
              <Globe className="h-4 w-4 text-text-tertiary" />
              <span className="text-sm text-text-primary">Visibility</span>
            </div>
            <select
              value={visibility}
              onChange={(e) => setVisibility(e.target.value as 'public' | 'secure')}
              className="shrink-0 rounded-full border border-border bg-bg-secondary px-2 py-0.5 text-2xs font-medium text-text-primary outline-none cursor-pointer"
            >
              <option value="public">🌐 Public</option>
              <option value="secure">🔒 Secure</option>
            </select>
          </div>

          {/* Allow comments */}
          <div className="flex items-center justify-between py-2.5">
            <div className="flex items-center gap-2.5">
              <MessageSquare className="h-4 w-4 text-text-tertiary" />
              <span className="text-sm text-text-primary">Allow comments</span>
            </div>
            <Switch.Root
              checked={togglesFrom(permission).comments}
              onCheckedChange={(v) => setPermission(permissionForComments(v))}
              aria-label="Allow comments"
              className="w-9 h-5 rounded-full relative bg-bg-tertiary border border-border data-[state=checked]:bg-accent transition-colors"
            >
              <Switch.Thumb className="block w-4 h-4 rounded-full bg-white shadow transition-transform translate-x-0.5 data-[state=checked]:translate-x-[18px]" />
            </Switch.Root>
          </div>

          {/* Allow approvals */}
          <AllowApprovalsRow
            checked={togglesFrom(permission).approvals}
            onCheckedChange={(v) => setPermission(permissionForApprovals(v))}
          />

          {/* Allow downloads */}
          <div className="flex items-center justify-between py-2.5">
            <div className="flex items-center gap-2.5">
              <Download className="h-4 w-4 text-text-tertiary" />
              <span className="text-sm text-text-primary">Allow downloads</span>
            </div>
            <Switch.Root
              checked={allowDownloads}
              onCheckedChange={setAllowDownloads}
              className="w-9 h-5 rounded-full relative bg-bg-tertiary border border-border data-[state=checked]:bg-accent transition-colors"
            >
              <Switch.Thumb className="block w-4 h-4 rounded-full bg-white shadow transition-transform translate-x-0.5 data-[state=checked]:translate-x-[18px]" />
            </Switch.Root>
          </div>

          {/* Passphrase */}
          <div className="space-y-2">
            <div className="flex items-center justify-between py-2.5">
              <div className="flex items-center gap-2.5">
                <Key className="h-4 w-4 text-text-tertiary" />
                <span className="text-sm text-text-primary">Passphrase</span>
              </div>
              <Switch.Root
                checked={passphrase}
                onCheckedChange={(v) => {
                  setPassphrase(v)
                  setShowPassphraseInput(v)
                  if (!v) setPassphraseValue('')
                }}
                className="w-9 h-5 rounded-full relative bg-bg-tertiary border border-border data-[state=checked]:bg-accent transition-colors"
              >
                <Switch.Thumb className="block w-4 h-4 rounded-full bg-white shadow transition-transform translate-x-0.5 data-[state=checked]:translate-x-[18px]" />
              </Switch.Root>
            </div>
            {passphrase && (
              <div className="relative">
                <input
                  type={showPassphraseInput ? 'text' : 'password'}
                  value={passphraseValue}
                  onChange={(e) => setPassphraseValue(e.target.value)}
                  placeholder="Enter passphrase"
                  className="w-full rounded-md border border-border bg-bg-secondary px-3 py-2 pr-14 text-sm text-text-primary placeholder:text-text-tertiary focus:outline-none focus:border-accent"
                />
                <button
                  type="button"
                  onClick={() => setShowPassphraseInput(!showPassphraseInput)}
                  className="absolute right-2 top-1/2 -translate-y-1/2 text-2xs text-text-tertiary hover:text-text-primary transition-colors px-1 py-0.5"
                >
                  {showPassphraseInput ? 'Hide' : 'Show'}
                </button>
              </div>
            )}
          </div>

          {/* Expiration date */}
          <div className="flex items-center justify-between py-2.5">
            <div className="flex items-center gap-2.5">
              <Clock className="h-4 w-4 text-text-tertiary" />
              <span className="text-sm text-text-primary">Expiration date</span>
            </div>
            <div className="flex items-center gap-1.5">
              <input
                type="date"
                value={expiresAt}
                onChange={(e) => setExpiresAt(e.target.value)}
                className="w-[120px] rounded border border-border bg-bg-tertiary px-2 py-1 text-xs text-text-primary outline-none focus:border-accent [color-scheme:dark]"
              />
              {expiresAt && (
                <button onClick={() => setExpiresAt('')} className="text-text-tertiary hover:text-text-primary">
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>
          </div>

          {/* Watermark */}
          <div className="flex items-center justify-between py-2.5">
            <div className="flex items-center gap-2.5">
              <Droplets className="h-4 w-4 text-text-tertiary" />
              <span className="text-sm text-text-primary">Watermark</span>
            </div>
            <Switch.Root
              checked={watermark}
              onCheckedChange={setWatermark}
              className="w-9 h-5 rounded-full relative bg-bg-tertiary border border-border data-[state=checked]:bg-accent transition-colors"
            >
              <Switch.Thumb className="block w-4 h-4 rounded-full bg-white shadow transition-transform translate-x-0.5 data-[state=checked]:translate-x-[18px]" />
            </Switch.Root>
          </div>
        </div>

        {/* Appearance — same block as the link panel's Settings > Appearance,
            so how the client sees the link is picked here, not rebuilt by
            hand afterwards. Goes out with the create request itself. */}
        <div className="border-t border-border pt-1">
          <button
            type="button"
            onClick={() => setShowAppearance((v) => !v)}
            className="flex w-full items-center justify-between py-2.5"
          >
            <div className="flex items-center gap-2.5">
              <Paintbrush className="h-4 w-4 text-text-tertiary" />
              <span className="text-sm text-text-primary">Appearance</span>
            </div>
            {showAppearance ? (
              <ChevronDown className="h-4 w-4 text-text-tertiary" />
            ) : (
              <ChevronRight className="h-4 w-4 text-text-tertiary" />
            )}
          </button>
          {showAppearance && (
            <div className="rounded-lg border border-border bg-bg-tertiary/50 p-3">
              <ShareAppearanceFields
                appearance={appearance}
                kind={linkKind}
                onChange={(patch) => setAppearance((a) => ({ ...a, ...patch }))}
                onUseCurrentView={
                  canCopyCurrentView
                    ? () => setAppearance((a) => ({ ...a, ...appearanceFromView() }))
                    : undefined
                }
              />
            </div>
          )}
        </div>
      </fieldset>

      {/* Footer, one line: URL | Create→Copy | Back→Close. The buttons have
          fixed widths and the footer's height doesn't change once the link
          exists, so the dialog stays put and Copy lands exactly where Create
          was. It is the same button element, so it keeps focus too. */}
      <div className="flex items-center gap-3 border-t border-border px-5 py-3">
        <div className="flex-1 min-w-0">
          {createdUrl && (
            <p className="truncate rounded-md border border-border bg-bg-tertiary px-3 py-1.5 font-mono text-xs text-text-primary">
              {createdUrl}
            </p>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <CopyAnnouncer status={copyStatus} />
          <Button
            size="sm"
            className="w-24"
            onClick={createdUrl ? copy : handleCreate}
            loading={creating}
            disabled={creating}
          >
            {!createdUrl ? (
              'Create'
            ) : copyStatus === 'copied' ? (
              <>
                <Check className="h-3.5 w-3.5" />
                Copied!
              </>
            ) : copyStatus === 'failed' ? (
              <>
                <X className="h-3.5 w-3.5" />
                Failed
              </>
            ) : (
              <>
                <Copy className="h-3.5 w-3.5" />
                Copy
              </>
            )}
          </Button>
          {createdUrl ? (
            <Button key="close" variant="secondary" size="sm" className="w-20" onClick={onClose}>
              Close
            </Button>
          ) : (
            <Button key="back" variant="secondary" size="sm" className="w-20" onClick={onBack}>
              Back
            </Button>
          )}
        </div>
      </div>
    </>
  )
}

// ─── Selection Phase ─────────────────────────────────────────────────────────

interface SelectionPhaseProps {
  assets: AssetResponse[]
  folders: Folder[]
  currentFolderId: string | null
  selectedItems: Map<string, SelectedItem>
  onToggle: (item: SelectedItem) => void
  onCancel: () => void
  onCreate: () => void
}

function SelectionPhase({
  assets,
  folders,
  currentFolderId,
  selectedItems,
  onToggle,
  onCancel,
  onCreate,
}: SelectionPhaseProps) {
  const hasItems = folders.length > 0 || assets.length > 0
  const totalItems = folders.length + assets.length
  const folderCount = folders.length
  const assetCount = assets.length

  return (
    <>
      {/* Header */}
      <div className="flex items-center justify-between border-b border-border px-5 py-4">
        <Dialog.Title className="text-sm font-semibold text-text-primary">
          Create Share Link
        </Dialog.Title>
        <Dialog.Close className="text-text-tertiary hover:text-text-primary transition-colors">
          <X className="h-4 w-4" />
        </Dialog.Close>
      </div>

      {/* Content */}
      <div className="px-5 py-4">
        <div className="rounded-lg border border-border bg-bg-tertiary px-4 py-4">
          <div className="flex items-center gap-3 mb-3">
            <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-accent/10 shrink-0">
              <FolderIcon className="h-5 w-5 text-accent" />
            </div>
            <div>
              <p className="text-sm font-semibold text-text-primary">
                {currentFolderId ? 'Share this folder' : 'Share project'}
              </p>
              <p className="text-xs text-text-tertiary">
                One link with all contents included
              </p>
            </div>
          </div>

          {/* Item summary */}
          <div className="flex items-center gap-3 text-xs text-text-secondary">
            {folderCount > 0 && (
              <span className="flex items-center gap-1">
                <FolderIcon className="h-3.5 w-3.5 text-text-tertiary" />
                {folderCount} folder{folderCount !== 1 ? 's' : ''}
              </span>
            )}
            {assetCount > 0 && (
              <span className="flex items-center gap-1">
                <Image className="h-3.5 w-3.5 text-text-tertiary" />
                {assetCount} asset{assetCount !== 1 ? 's' : ''}
              </span>
            )}
            {totalItems === 0 && <span>Empty — no items to share</span>}
          </div>
        </div>
      </div>

      {/* Footer */}
      <div className="flex items-center justify-end border-t border-border px-5 py-3 gap-2">
        <Button variant="secondary" size="sm" onClick={onCancel}>
          Cancel
        </Button>
        <Button
          size="sm"
          onClick={onCreate}
          disabled={totalItems === 0}
        >
          Next
        </Button>
      </div>
    </>
  )
}

// ─── Link Created Phase ──────────────────────────────────────────────────────

interface LinkCreatedPhaseProps {
  result: CreatedShareResult
  allResults?: CreatedShareResult[]
  onSelectResult?: (result: CreatedShareResult) => void
  onDone: () => void
  onAdvancedSettings?: (token: string) => void
}

function LinkCreatedPhase({ result, allResults, onSelectResult, onDone, onAdvancedSettings }: LinkCreatedPhaseProps) {
  const [title, setTitle] = React.useState(result.title)
  const [editingTitle, setEditingTitle] = React.useState(false)
  const [savingTitle, setSavingTitle] = React.useState(false)
  const [showSettings, setShowSettings] = React.useState(false)
  const [visibility, setVisibility] = React.useState<'public' | 'secure'>('public')
  // Same defaults as the single-item path above. (#266)
  const [permission, setPermission] = React.useState<SharePermission>('comment')
  const [allowDownloads, setAllowDownloads] = React.useState(false)
  const [passphrase, setPassphrase] = React.useState(false)
  const [passphraseValue, setPassphraseValue] = React.useState('')
  // The link already has a password, which the details call does not send back.
  const [passphraseStored, setPassphraseStored] = React.useState(false)
  // The typed password is over the API's limit, so it is not being saved.
  const [passphraseTooLong, setPassphraseTooLong] = React.useState(false)
  const [showPassphraseInput, setShowPassphraseInput] = React.useState(false)
  const [watermark, setWatermark] = React.useState(false)
  const [expiresAt, setExpiresAt] = React.useState<string>('')

  // Sync title when switching between results
  React.useEffect(() => {
    setTitle(result.title)
    setEditingTitle(false)
    setShowSettings(false)
  }, [result.token, result.title])
  const [urlCopied, setUrlCopied] = React.useState(false)
  const [urlCopyFailed, setUrlCopyFailed] = React.useState(false)
  // The full appearance, not just the layout: the PATCH below replaces the
  // whole object server-side, so switching layout must carry the rest along.
  const [appearance, setAppearance] = React.useState<ShareLinkAppearance>(DEFAULT_SHARE_APPEARANCE)
  // The token whose appearance `appearance` holds. Until it matches the link
  // shown, the layout switch is disabled: patching then would send the
  // defaults, or the previous link's appearance, over this link's own.
  const [appearanceToken, setAppearanceToken] = React.useState<string | null>(null)
  const titleInputRef = React.useRef<HTMLInputElement>(null)
  const debounceRef = React.useRef<ReturnType<typeof setTimeout> | null>(null)

  // Fetch share link details to initialize settings
  React.useEffect(() => {
    // Switching between created links refetches; a late answer for the link
    // switched away from must not land on the one now shown.
    let cancelled = false
    api.get<ShareLink>(`/share/${result.token}/details`).then((data) => {
      if (cancelled) return
      setPermission(data.permission)
      setAllowDownloads(data.allow_download)
      setPassphrase(data.has_password ?? false)
      setPassphraseStored(data.has_password ?? false)
      setWatermark(data.show_watermark)
      setExpiresAt(dateInputValue(data.expires_at))
      setAppearance({ ...DEFAULT_SHARE_APPEARANCE, ...(data.appearance ?? {}) })
      setAppearanceToken(result.token)
      setVisibility(data.visibility === 'secure' ? 'secure' : 'public')
    }).catch(() => {})
    return () => { cancelled = true }
  }, [result.token])

  const shareUrl = buildShareUrl(result.token, result.short_code)

  async function handleSaveTitle() {
    if (!title.trim() || title === result.title) {
      setTitle(result.title)
      setEditingTitle(false)
      return
    }
    setSavingTitle(true)
    try {
      await api.patch(`/share/${result.token}`, { title: title.trim() })
    } catch {
      setTitle(result.title)
    } finally {
      setSavingTitle(false)
      setEditingTitle(false)
    }
  }

  async function patchLink(updates: Record<string, unknown>) {
    try {
      await api.patch(`/share/${result.token}`, updates)
    } catch {
      // silent fail
    }
  }

  function debouncedPatch(updates: Record<string, unknown>) {
    if (debounceRef.current) clearTimeout(debounceRef.current)
    debounceRef.current = setTimeout(() => patchLink(updates), 400)
  }

  React.useEffect(() => {
    if (editingTitle && titleInputRef.current) {
      titleInputRef.current.focus()
      titleInputRef.current.select()
    }
  }, [editingTitle])

  // Compute settings summary
  const settingsSummary = [
    'view',
    allowDownloads ? 'download' : null,
    togglesFrom(permission).comments ? 'comment' : null,
    togglesFrom(permission).approvals ? 'approve' : null,
  ].filter(Boolean)

  return (
    <>
      {/* Header */}
      <div className="flex items-center justify-between border-b border-border px-5 py-4">
        <div className="flex items-center gap-2 min-w-0">
          {editingTitle ? (
            <input
              ref={titleInputRef}
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              onBlur={handleSaveTitle}
              onKeyDown={(e) => {
                if (e.key === 'Enter') handleSaveTitle()
                if (e.key === 'Escape') {
                  setTitle(result.title)
                  setEditingTitle(false)
                }
              }}
              disabled={savingTitle}
              className="text-sm font-semibold text-text-primary bg-transparent border-b border-accent outline-none min-w-0"
            />
          ) : (
            <Dialog.Title className="text-sm font-semibold text-text-primary truncate">
              {title}
            </Dialog.Title>
          )}
          {!editingTitle && (
            <button
              onClick={() => setEditingTitle(true)}
              className="text-text-tertiary hover:text-text-primary transition-colors shrink-0"
            >
              <Pencil className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
        <Dialog.Close className="text-text-tertiary hover:text-text-primary transition-colors">
          <X className="h-4 w-4" />
        </Dialog.Close>
      </div>

      {/* Content — scrollbar gutter reserved here too; the Settings tab's
          layout switch hides rows the same way the configure phase does */}
      <div className="px-5 py-4 space-y-4 max-h-[60vh] overflow-y-auto [scrollbar-gutter:stable]">
        {/* Multiple share links switcher */}
        {allResults && allResults.length > 1 && (
          <div className="space-y-1">
            <p className="text-2xs font-medium text-text-tertiary uppercase tracking-wider">
              {allResults.length} share links created
            </p>
            <div className="flex flex-wrap gap-1.5">
              {allResults.map((r) => (
                <button
                  key={r.token}
                  onClick={() => onSelectResult?.(r)}
                  className={cn(
                    'flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs transition-colors border',
                    r.token === result.token
                      ? 'bg-accent/10 border-accent/30 text-accent font-medium'
                      : 'bg-bg-tertiary border-border text-text-secondary hover:bg-bg-hover',
                  )}
                >
                  {r.itemType === 'folder' ? <FolderIcon className="h-3 w-3" /> : <Image className="h-3 w-3" />}
                  <span className="truncate max-w-[120px]">{r.title}</span>
                </button>
              ))}
            </div>
          </div>
        )}

        {/* Share URL + Visibility */}
        <div className="flex items-center gap-2 rounded-md border border-border bg-bg-tertiary px-3 py-2">
          <span className="flex-1 truncate font-mono text-xs text-text-primary">{shareUrl}</span>
          <button
            onClick={async () => {
              if (await copyToClipboard(shareUrl)) {
                setUrlCopied(true)
                setTimeout(() => setUrlCopied(false), 2000)
              } else {
                setUrlCopyFailed(true)
                setTimeout(() => setUrlCopyFailed(false), 3000)
              }
            }}
            className="text-text-tertiary hover:text-text-primary transition-colors shrink-0"
            aria-label={urlCopyFailed ? 'Copy failed' : 'Copy share URL'}
          >
            {urlCopied ? (
              <Check className="h-3.5 w-3.5 text-status-success" />
            ) : urlCopyFailed ? (
              <X className="h-3.5 w-3.5 text-status-error" />
            ) : (
              <Copy className="h-3.5 w-3.5" />
            )}
          </button>
          <select
            value={visibility}
            onChange={(e) => {
              const v = e.target.value as 'public' | 'secure'
              setVisibility(v)
              patchLink({ visibility: v })
            }}
            className="shrink-0 rounded-full border border-border bg-bg-secondary px-2 py-0.5 text-2xs font-medium text-text-primary outline-none cursor-pointer"
          >
            <option value="public">🌐 Public</option>
            <option value="secure">🔒 Secure</option>
          </select>
        </div>

        {/* Send to name or email — with autocomplete */}
        <ShareInviteInput token={result.token} shareLink={{ asset_id: result.assetId ?? null, folder_id: result.folderId ?? null, project_id: result.projectId ?? null, permission: 'view' }} />

        {/* Preview thumbnail or Settings */}
        {!showSettings ? (
          <>
            {/* Preview */}
            {result.thumbnailUrl ? (
              <div className="rounded-lg border border-border bg-bg-tertiary overflow-hidden">
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img src={result.thumbnailUrl} alt={title} className="w-full h-32 object-cover" />
              </div>
            ) : (
              <div className="rounded-lg border border-border bg-bg-tertiary h-32 flex items-center justify-center">
                {result.itemType === 'folder' ? (
                  <FolderIcon className="h-10 w-10 text-text-tertiary/40" />
                ) : (
                  <Image className="h-10 w-10 text-text-tertiary/40" />
                )}
              </div>
            )}

            {/* Settings disclosure */}
            <button
              onClick={() => setShowSettings(true)}
              className="w-full flex items-center justify-between rounded-lg border border-border bg-bg-tertiary px-4 py-3 hover:bg-bg-hover transition-colors"
            >
              <div className="text-left">
                <p className="text-sm font-medium text-text-primary">Settings</p>
                <p className="text-xs text-text-tertiary">
                  Anyone with the link can {settingsSummary.join(', ')}.
                </p>
              </div>
              <ChevronRight className="h-4 w-4 text-text-tertiary" />
            </button>
          </>
        ) : (
          <>
            {/* Inline settings panel */}
            <button
              onClick={() => setShowSettings(false)}
              className="flex items-center gap-1 text-sm font-medium text-text-primary hover:text-accent transition-colors"
            >
              <ChevronLeft className="h-4 w-4" />
              Back
            </button>

            <div className="space-y-1">
              {/* Layout */}
              <div className="flex items-center justify-between py-2.5">
                <div className="flex items-center gap-2.5">
                  <LayoutGrid className="h-4 w-4 text-text-tertiary" />
                  <span className="text-sm text-text-primary">Layout</span>
                </div>
                <div className="flex items-center gap-1 rounded-lg border border-border bg-bg-tertiary p-0.5">
                  {(['grid', 'list'] as const).map((l) => (
                    <button
                      key={l}
                      disabled={appearanceToken !== result.token}
                      onClick={() => {
                        const next = { ...appearance, layout: l }
                        setAppearance(next)
                        patchLink({ appearance: next })
                      }}
                      className={cn('rounded-md px-3 py-1 text-2xs font-medium capitalize', appearance.layout === l ? 'bg-accent text-accent-foreground' : 'text-text-tertiary hover:text-text-primary', 'disabled:opacity-50')}
                    >{l}</button>
                  ))}
                </div>
              </div>

              {/* Allow comments */}
              <div className="flex items-center justify-between py-2.5">
                <div className="flex items-center gap-2.5">
                  <MessageSquare className="h-4 w-4 text-text-tertiary" />
                  <span className="text-sm text-text-primary">Allow comments</span>
                </div>
                <Switch.Root
                  checked={togglesFrom(permission).comments}
                  onCheckedChange={(v) => { const next = permissionForComments(v); setPermission(next); patchLink({ permission: next }) }}
                  aria-label="Allow comments"
                  className="w-9 h-5 rounded-full relative bg-bg-tertiary border border-border data-[state=checked]:bg-accent transition-colors"
                >
                  <Switch.Thumb className="block w-4 h-4 rounded-full bg-white shadow transition-transform translate-x-0.5 data-[state=checked]:translate-x-[18px]" />
                </Switch.Root>
              </div>

              {/* Allow approvals */}
              <AllowApprovalsRow
                checked={togglesFrom(permission).approvals}
                onCheckedChange={(v) => { const next = permissionForApprovals(v); setPermission(next); patchLink({ permission: next }) }}
              />

              {/* Allow downloads */}
              <div className="flex items-center justify-between py-2.5">
                <div className="flex items-center gap-2.5">
                  <Download className="h-4 w-4 text-text-tertiary" />
                  <span className="text-sm text-text-primary">Allow downloads</span>
                </div>
                <Switch.Root
                  checked={allowDownloads}
                  onCheckedChange={(v) => { setAllowDownloads(v); patchLink({ allow_download: v }) }}
                  className="w-9 h-5 rounded-full relative bg-bg-tertiary border border-border data-[state=checked]:bg-accent transition-colors"
                >
                  <Switch.Thumb className="block w-4 h-4 rounded-full bg-white shadow transition-transform translate-x-0.5 data-[state=checked]:translate-x-[18px]" />
                </Switch.Root>
              </div>

              {/* Passphrase */}
              <div className="space-y-2">
                <div className="flex items-center justify-between py-2.5">
                  <div className="flex items-center gap-2.5">
                    <Key className="h-4 w-4 text-text-tertiary" />
                    <span className="text-sm text-text-primary">Passphrase</span>
                  </div>
                  <Switch.Root
                    checked={passphrase}
                    onCheckedChange={(v) => {
                      setPassphrase(v)
                      setShowPassphraseInput(v)
                      if (!v) {
                        if (debounceRef.current) clearTimeout(debounceRef.current)
                        setPassphraseValue('')
                        setPassphraseStored(false)
                        setPassphraseTooLong(false)
                        patchLink({ password: null })
                      }
                    }}
                    className="w-9 h-5 rounded-full relative bg-bg-tertiary border border-border data-[state=checked]:bg-accent transition-colors"
                  >
                    <Switch.Thumb className="block w-4 h-4 rounded-full bg-white shadow transition-transform translate-x-0.5 data-[state=checked]:translate-x-[18px]" />
                  </Switch.Root>
                </div>
                {passphrase && (
                  <div className="relative">
                    <input
                      type={showPassphraseInput ? 'text' : 'password'}
                      value={passphraseValue}
                      // Keeps the browser from filling in a saved password over the link's.
                      autoComplete="new-password"
                      onChange={(e) => {
                        setPassphraseValue(e.target.value)
                        // Over the limit the API refuses the save, and this
                        // dialog would not show that, so it is never sent and
                        // the message below says why.
                        const tooLong = sharePasswordTooLong(e.target.value)
                        setPassphraseTooLong(tooLong)
                        // An empty box is not "remove the password": the switch does that.
                        if (e.target.value && !tooLong) {
                          debouncedPatch({ password: e.target.value })
                        } else if (debounceRef.current) {
                          clearTimeout(debounceRef.current)
                        }
                      }}
                      aria-invalid={passphraseTooLong || undefined}
                      placeholder={passphraseStored ? 'Password set. Type a new one to replace it' : 'Enter passphrase'}
                      className="w-full rounded-md border border-border bg-bg-secondary px-3 py-2 pr-14 text-sm text-text-primary placeholder:text-text-tertiary focus:outline-none focus:border-accent"
                    />
                    <button
                      type="button"
                      onClick={() => setShowPassphraseInput(!showPassphraseInput)}
                      className="absolute right-2 top-1/2 -translate-y-1/2 text-2xs text-text-tertiary hover:text-text-primary transition-colors px-1 py-0.5"
                    >
                      {showPassphraseInput ? 'Hide' : 'Show'}
                    </button>
                  </div>
                )}
                {passphrase && passphraseTooLong && (
                  <p role="alert" className="text-xs text-status-error">{SHARE_PASSWORD_TOO_LONG}</p>
                )}
              </div>

              {/* Expiration date */}
              <div className="flex items-center justify-between py-2.5">
                <div className="flex items-center gap-2.5">
                  <Clock className="h-4 w-4 text-text-tertiary" />
                  <span className="text-sm text-text-primary">Expiration date</span>
                </div>
                <div className="flex items-center gap-1.5">
                  <input
                    type="date"
                    value={expiresAt}
                    onChange={(e) => { setExpiresAt(e.target.value); patchLink({ expires_at: e.target.value ? endOfDayISO(e.target.value) : null }) }}
                    className="w-[120px] rounded border border-border bg-bg-tertiary px-2 py-1 text-xs text-text-primary outline-none focus:border-accent [color-scheme:dark]"
                  />
                  {expiresAt && (
                    <button onClick={() => { setExpiresAt(''); patchLink({ expires_at: null }) }} className="text-text-tertiary hover:text-text-primary">
                      <X className="h-3 w-3" />
                    </button>
                  )}
                </div>
              </div>

              {/* Watermark */}
              <div className="flex items-center justify-between py-2.5">
                <div className="flex items-center gap-2.5">
                  <Droplets className="h-4 w-4 text-text-tertiary" />
                  <span className="text-sm text-text-primary">Watermark</span>
                </div>
                <Switch.Root
                  checked={watermark}
                  onCheckedChange={(v) => { setWatermark(v); patchLink({ show_watermark: v }) }}
                  className="w-9 h-5 rounded-full relative bg-bg-tertiary border border-border data-[state=checked]:bg-accent transition-colors"
                >
                  <Switch.Thumb className="block w-4 h-4 rounded-full bg-white shadow transition-transform translate-x-0.5 data-[state=checked]:translate-x-[18px]" />
                </Switch.Root>
              </div>
            </div>
          </>
        )}
      </div>

      {/* Footer */}
      <div className="flex items-center justify-between border-t border-border px-5 py-3">
        <button
          onClick={() => {
            onAdvancedSettings?.(result.token)
            onDone()
          }}
          className="text-xs text-text-tertiary hover:text-text-secondary transition-colors flex items-center gap-1"
        >
          Advanced settings
          <ExternalLink className="h-3 w-3" />
        </button>
        <div className="flex items-center gap-2">
          <CopyButton text={shareUrl} label="Copy Link" />
          <Button size="sm" onClick={onDone}>
            Done
          </Button>
        </div>
      </div>
    </>
  )
}

// ─── Main Dialog ─────────────────────────────────────────────────────────────

export function ShareCreateDialog({
  open,
  onOpenChange,
  projectId,
  currentFolderId,
  assets,
  folders,
  preselectedItem,
  preselectedItems,
  initialResult,
  onShareCreated,
  onAdvancedSettings,
  currentViewAvailable = true,
}: ShareCreateDialogProps) {
  type Phase = 'selection' | 'configure' | 'result'

  const [selectedItems, setSelectedItems] = React.useState<Map<string, SelectedItem>>(new Map())
  const [phase, setPhase] = React.useState<Phase>(initialResult ? 'result' : 'selection')
  const { defaults: shareDefaults } = useShareLinkDefaults()
  const [configureDefaultTitle, setConfigureDefaultTitle] = React.useState('')
  const [creating, setCreating] = React.useState(false)
  const [error, setError] = React.useState<string | null>(null)
  const [createdResult, setCreatedResult] = React.useState<CreatedShareResult | null>(null)
  const [allCreatedResults, setAllCreatedResults] = React.useState<CreatedShareResult[]>([])
  const [createdUrl, setCreatedUrl] = React.useState<string | null>(null)

  // Compute default title from a given items map (avoids stale state reads)
  function computeDefaultTitle(items: Map<string, SelectedItem>): string {
    const list = Array.from(items.values())
    const singleItem = list.length === 1 ? list[0] : null
    if (singleItem) return singleItem.name
    if (currentFolderId) return folders.find(f => f.id === currentFolderId)?.name || 'Shared Folder'
    return 'Shared Project'
  }

  // Reset only when the dialog opens. The other deps are read for the reset but
  // must not trigger one: `assets` is a new array after every SWR revalidation
  // (fresh signed thumbnail URLs), and resetting after Create would turn Copy
  // back into Create and post a second link.
  const wasOpenRef = React.useRef(false)
  React.useEffect(() => {
    const justOpened = open && !wasOpenRef.current
    wasOpenRef.current = open
    if (justOpened) {
      const initial = new Map<string, SelectedItem>()
      if (preselectedItem) {
        const key = `${preselectedItem.type}:${preselectedItem.id}`
        if (preselectedItem.type === 'folder') {
          initial.set(key, { type: 'folder', id: preselectedItem.id, name: preselectedItem.name })
        } else {
          const asset = assets.find(a => a.id === preselectedItem.id)
          initial.set(key, {
            type: 'asset',
            id: preselectedItem.id,
            name: preselectedItem.name,
            thumbnailUrl: asset?.thumbnail_url ?? null,
            assetType: asset?.asset_type ?? 'image',
          })
        }
      } else if (preselectedItems && preselectedItems.length > 0) {
        for (const item of preselectedItems) {
          const key = `${item.type}:${item.id}`
          if (item.type === 'folder') {
            initial.set(key, { type: 'folder', id: item.id, name: item.name })
          } else {
            const asset = assets.find(a => a.id === item.id)
            if (asset) {
              initial.set(key, {
                type: 'asset',
                id: item.id,
                name: item.name,
                thumbnailUrl: asset.thumbnail_url ?? null,
                assetType: asset.asset_type ?? 'image',
              })
            } else {
              initial.set(key, {
                type: 'asset',
                id: item.id,
                name: item.name,
                thumbnailUrl: null,
                assetType: 'image',
              })
            }
          }
        }
      }
      setSelectedItems(initial)
      setConfigureDefaultTitle(computeDefaultTitle(initial))
      // Skip selection phase when we already know what to share
      setPhase(initialResult ? 'result' : (preselectedItem || (preselectedItems && preselectedItems.length > 0)) ? 'configure' : 'selection')
      setCreating(false)
      setError(null)
      setCreatedResult(initialResult ?? null)
      setAllCreatedResults(initialResult ? [initialResult] : [])
      setCreatedUrl(null)
    }
  }, [open, preselectedItem, preselectedItems, assets])

  function handleToggle(item: SelectedItem) {
    const key = `${item.type}:${item.id}`
    setSelectedItems((prev) => {
      const next = new Map(prev)
      if (next.has(key)) {
        next.delete(key)
      } else {
        next.set(key, item)
      }
      return next
    })
  }

  async function handleCreate(config: ShareConfig) {
    setCreating(true)
    setError(null)

    try {
      let shareLink: ShareLink
      let itemType: 'asset' | 'folder' = 'folder'
      let thumbUrl: string | null = null

      // Check if a specific item is selected (single asset or single folder)
      const items = Array.from(selectedItems.values())

      // Every create endpoint takes the link's settings, so they go in the
      // create request itself. A follow-up PATCH could fail after the link
      // was live, leaving it public without its passphrase or expiry.
      const settings: Record<string, unknown> = {
        title: config.title,
        permission: config.permission,
        visibility: config.visibility,
        allow_download: config.allowDownloads,
        show_watermark: config.watermark,
        appearance: config.appearance,
      }
      if (config.passphrase) settings.password = config.passphrase
      if (config.expiresAt) settings.expires_at = endOfDayISO(config.expiresAt)

      // Multi-item share — use the /share/multi endpoint
      if (items.length >= 2) {
        const body: Record<string, unknown> = {
          ...settings,
          asset_ids: items.filter(i => i.type === 'asset').map(i => i.id),
          folder_ids: items.filter(i => i.type === 'folder').map(i => i.id),
        }

        const link = await api.post<ShareLink>(`/projects/${projectId}/share/multi`, body)
        shareLink = link
      } else {
        const singleItem = items.length === 1 ? items[0] : null

        if (singleItem?.type === 'asset') {
          shareLink = await api.post<ShareLink>(`/assets/${singleItem.id}/share`, settings)
          itemType = 'asset'
          thumbUrl = singleItem.thumbnailUrl
        } else if (singleItem?.type === 'folder') {
          shareLink = await api.post<ShareLink>(`/folders/${singleItem.id}/share`, settings)
        } else if (currentFolderId) {
          shareLink = await api.post<ShareLink>(`/folders/${currentFolderId}/share`, settings)
        } else {
          shareLink = await api.post<ShareLink>(`/projects/${projectId}/share`, settings)
        }
      }

      onShareCreated()
      // Stay open so the person can copy the new link; Create becomes Close.
      setCreatedUrl(buildShareUrl(shareLink.token, shareLink.short_code))
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to create share link')
    } finally {
      setCreating(false)
    }
  }

  function handleDone() {
    onOpenChange(false)
  }

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-black/60 backdrop-blur-sm data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0" />
        <Dialog.Content
          className={cn(
            'fixed left-1/2 top-1/2 z-50 w-full max-w-lg -translate-x-1/2 -translate-y-1/2 data-[state=open]:slide-in-from-left-1/2 data-[state=open]:slide-in-from-top-[48%] data-[state=closed]:slide-out-to-left-1/2 data-[state=closed]:slide-out-to-top-[48%]',
            'rounded-xl border border-border bg-bg-secondary shadow-xl',
            'max-h-[90vh] flex flex-col',
            'data-[state=open]:animate-in data-[state=closed]:animate-out',
            'data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0',
            'data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95',
          )}
        >
          <Dialog.Description className="sr-only">
            Select items to share and create a public share link.
          </Dialog.Description>

          {error && (
            <div className="mx-5 mt-4 rounded-md border border-status-error/30 bg-status-error/10 px-3 py-2">
              <p className="text-xs text-status-error">{error}</p>
            </div>
          )}

          {phase === 'result' && createdResult ? (
            <LinkCreatedPhase
              result={createdResult}
              allResults={allCreatedResults}
              onSelectResult={(r) => setCreatedResult(r)}
              onDone={handleDone}
              onAdvancedSettings={onAdvancedSettings}
            />
          ) : phase === 'configure' ? (
            <ConfigurePhase
              defaults={shareDefaults}
              defaultTitle={configureDefaultTitle}
              onBack={preselectedItem ? () => onOpenChange(false) : () => setPhase('selection')}
              onCreate={handleCreate}
              creating={creating}
              createdUrl={createdUrl}
              onClose={handleDone}
              linkKind={
                selectedItems.size === 1 &&
                Array.from(selectedItems.values())[0].type === 'asset'
                  ? 'asset'
                  : 'collection'
              }
              canCopyCurrentView={currentViewAvailable}
            />
          ) : (
            <SelectionPhase
              assets={assets}
              folders={folders}
              currentFolderId={currentFolderId}
              selectedItems={selectedItems}
              onToggle={handleToggle}
              onCancel={() => onOpenChange(false)}
              onCreate={() => {
                setConfigureDefaultTitle(computeDefaultTitle(selectedItems))
                setPhase('configure')
              }}
            />
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
