'use client'

import { AppearancePopoverFrame, LayoutRow, CardSizeRow, ToggleRow } from './appearance-popover'
import { useProjectsViewStore } from '@/stores/projects-view-store'
import { useT } from '@/lib/i18n/use-t'

/** Appearance options for the Projects page — only the ones that apply to project cards. */
export function ProjectsAppearancePopover() {
  const t = useT()
  const {
    layout, setLayout,
    cardSize, setCardSize,
    showCardInfo, setShowCardInfo,
  } = useProjectsViewStore()

  return (
    <AppearancePopoverFrame>
      <LayoutRow value={layout} onChange={setLayout} />

      {/* Card options — list rows have no cards */}
      {layout === 'grid' && (
        <>
          <CardSizeRow value={cardSize} onChange={setCardSize} />
          <ToggleRow label={t('projects.appearance.showCardInfo')} checked={showCardInfo} onCheckedChange={setShowCardInfo} />
        </>
      )}
    </AppearancePopoverFrame>
  )
}
