'use client'

import * as React from 'react'
import { Download, Link as LinkIcon, Pencil, Share2, Trash2 } from 'lucide-react'
import { copyToClipboard } from '@/lib/utils'
import { withBasePath } from '@/lib/base-path'
import { useT } from '@/lib/i18n/use-t'
import { DownloadSubmenu } from '@/components/shared/download-menu'
import { MenuAction, MenuSeparator } from '@/components/shared/item-menu'
import type { Asset, DownloadOption } from '@/types'

export interface AssetMenuHandlers {
  onShare?: () => void
  /** `rendition` is a DownloadOption id; left out, the server picks. */
  onDownload?: (rendition?: string) => void
  /** With this, Download opens a submenu of what the asset can be downloaded as. */
  loadDownloadOptions?: () => Promise<DownloadOption[] | null>
  onRename?: () => void
  onDelete?: () => void
}

/**
 * An asset's menu, for its ⋯ button and its right-click alike. As with the
 * folder menu, an entry is shown only when its action is: Copy Asset URL
 * always, the rest when the page passes a handler.
 */
export function AssetMenuItems({
  asset,
  onShare,
  onDownload,
  loadDownloadOptions,
  onRename,
  onDelete,
}: AssetMenuHandlers & { asset: Pick<Asset, 'id' | 'project_id'> }) {
  const t = useT()
  return (
    <>
      {onShare && (
        <>
          <MenuAction icon={Share2} onSelect={onShare}>
            {t('projects.createShareLink')}
          </MenuAction>
          <MenuSeparator />
        </>
      )}
      {onDownload &&
        (loadDownloadOptions ? (
          <DownloadSubmenu load={loadDownloadOptions} onPick={onDownload} />
        ) : (
          <MenuAction icon={Download} onSelect={() => onDownload()} immediate>
            {t('common.download')}
          </MenuAction>
        ))}
      <MenuAction
        icon={LinkIcon}
        immediate
        onSelect={() => {
          void copyToClipboard(
            `${window.location.origin}${withBasePath(`/projects/${asset.project_id}/assets/${asset.id}`)}`,
          )
        }}
      >
        {t('projects.menu.copyAssetUrl')}
      </MenuAction>
      {(onRename || onDelete) && <MenuSeparator />}
      {onRename && (
        <MenuAction icon={Pencil} onSelect={onRename}>
          {t('common.rename')}
        </MenuAction>
      )}
      {onDelete && (
        <MenuAction icon={Trash2} onSelect={onDelete} danger>
          {t('common.delete')}
        </MenuAction>
      )}
    </>
  )
}
