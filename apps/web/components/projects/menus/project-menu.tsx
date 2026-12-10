'use client'

import * as React from 'react'
import { useRouter } from 'next/navigation'
import { ExternalLink, Link as LinkIcon, Settings, Trash2 } from 'lucide-react'
import { copyToClipboard } from '@/lib/utils'
import { withBasePath } from '@/lib/base-path'
import { useT } from '@/lib/i18n/use-t'
import { MenuAction, MenuLabel, MenuSeparator } from '@/components/shared/item-menu'
import { effectiveProjectRole } from '@/lib/project-role'
import { useAuthStore } from '@/stores/auth-store'
import type { Project } from '@/types'

/**
 * A project's menu, for the card's ⋯ button and right-click on a card or a
 * list row. Owners only: everyone else gets null, and keeps the browser's menu.
 * An instance admin counts as one on every project, including the ones
 * `GET /projects?scope=all` lists with no role because they are not a member.
 * The card is a link, and this menu replaces the browser's, so it carries the
 * two link entries people use there.
 *
 * Settings and Delete both open the project's settings page; deleting happens
 * in its Delete project row, behind a typed confirmation.
 */
export function useProjectMenu(project: Project, { isOwner }: { isOwner?: boolean }) {
  const t = useT()
  const router = useRouter()
  const isSuperAdmin = useAuthStore((s) => s.isSuperAdmin)
  const canManage = isOwner || effectiveProjectRole(project.role, isSuperAdmin) === 'owner'
  const settingsPath = `/settings/projects/${project.id}`

  const projectUrl = () => `${window.location.origin}${withBasePath(`/projects/${project.id}`)}`

  const items = canManage ? (
    <>
      <MenuLabel>{t('projects.project')}</MenuLabel>
      <MenuAction icon={ExternalLink} onSelect={() => window.open(projectUrl(), '_blank')} immediate>
        {t('projects.menu.openInNewTab')}
      </MenuAction>
      <MenuAction icon={LinkIcon} onSelect={() => { void copyToClipboard(projectUrl()) }} immediate>
        {t('projects.menu.copyLink')}
      </MenuAction>
      <MenuSeparator />
      <MenuAction icon={Settings} onSelect={() => router.push(settingsPath)}>
        {t('projects.menu.projectSettings')}
      </MenuAction>
      <MenuSeparator />
      <MenuAction icon={Trash2} onSelect={() => router.push(`${settingsPath}?tab=danger`)} danger>
        {t('projects.menu.deleteProject')}
      </MenuAction>
    </>
  ) : null

  return { items }
}
