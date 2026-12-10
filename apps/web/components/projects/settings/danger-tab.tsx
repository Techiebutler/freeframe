'use client'

import * as React from 'react'
import { useRouter } from 'next/navigation'
import { mutate as globalMutate } from 'swr'
import { AlertTriangle } from 'lucide-react'
import { api } from '@/lib/api'
import { isProjectListKey } from '@/lib/project-keys'
import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { useT } from '@/lib/i18n/use-t'

/**
 * The Delete project row at the end of General in project settings: deleting
 * the project.
 *
 * Typing the project's name is the confirmation, so the target is explicit.
 * The copy says what really happens: the project goes from the app at once,
 * its data is purged after the instance's retention period, and until then
 * only an instance admin can bring it back, from Settings, Instance, Storage.
 */
export function ProjectDangerTab({ projectId, projectName }: { projectId: string; projectName: string }) {
  const t = useT()
  const router = useRouter()
  const [open, setOpen] = React.useState(false)
  const [typed, setTyped] = React.useState('')
  const [error, setError] = React.useState<string | null>(null)
  const inputId = React.useId()

  const matches = typed.trim() === projectName.trim()

  async function deleteProject() {
    setError(null)
    try {
      await api.delete(`/projects/${projectId}`)
    } catch (err) {
      setError(err instanceof Error && err.message ? err.message : t('admin.danger.couldNotDelete'))
      // Keeps the dialog open with the reason.
      throw err
    }
    void globalMutate(isProjectListKey)
    router.push('/projects')
  }

  return (
    <section className="rounded-xl border border-status-error/40 bg-status-error/5">
      <div className="flex items-start gap-3 p-5">
        <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-status-error" />
        <div className="min-w-0 space-y-1">
          <h3 className="text-sm font-semibold text-text-primary">{t('admin.danger.title')}</h3>
          <p className="text-sm text-text-secondary">
            {t.rich('admin.danger.description', {
              name: (
                <span key="name" className="font-medium text-text-primary">
                  {projectName}
                </span>
              ),
            })}
          </p>
        </div>
      </div>
      <div className="flex justify-end border-t border-status-error/25 px-5 py-3">
        <Button
          variant="destructive"
          size="sm"
          onClick={() => {
            setTyped('')
            setError(null)
            setOpen(true)
          }}
        >
          {t('admin.projects.deleteProject')}
        </Button>
      </div>

      <ConfirmDialog
        open={open}
        onOpenChange={setOpen}
        title={t('admin.danger.confirmTitle', { name: projectName })}
        description={t('admin.danger.confirmDescription')}
        confirmLabel={t('admin.projects.deleteProject')}
        variant="danger"
        confirmDisabled={!matches}
        error={error}
        onConfirm={deleteProject}
      >
        <label htmlFor={inputId} className="block space-y-1.5">
          <span className="text-xs text-text-tertiary">
            {t.rich('admin.danger.typeToConfirm', {
              name: (
                <span key="name" className="font-medium text-text-primary">
                  {projectName}
                </span>
              ),
            })}
          </span>
          <input
            id={inputId}
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            autoComplete="off"
            spellCheck={false}
            className="h-9 w-full rounded-md border border-border bg-bg-primary px-3 text-[16px] text-text-primary outline-none focus:border-border-focus [@media(hover:hover)]:text-sm"
          />
        </label>
      </ConfirmDialog>
    </section>
  )
}
