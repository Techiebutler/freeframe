/**
 * A renamed instance should not name FreeFrame in its own interface copy.
 * These screens used to hardcode it, so an instance branded "Northwind
 * Studios" still greeted its admin with "Welcome to FreeFrame" and told every
 * user "Customize how FreeFrame looks on your device."
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { HARDCODED_DEFAULTS, useBrandingStore } from '@/stores/branding-store'

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }))

import AppearancePage from '@/app/(dashboard)/settings/appearance/page'
import { SetupWizard } from '@/components/auth/setup-wizard'
import { FpsPromptDialog } from '@/components/review/fps-prompt-dialog'

beforeEach(() => {
  useBrandingStore.setState({ ...HARDCODED_DEFAULTS, orgName: 'Northwind Studios', loaded: true, loading: false })
})

afterEach(() => {
  useBrandingStore.setState({ ...HARDCODED_DEFAULTS, loaded: false, loading: false })
})

describe('interface copy on a renamed instance', () => {
  it('names the instance on the appearance settings', () => {
    const { container } = render(<AppearancePage />)
    expect(screen.getByText('Customize how Northwind Studios looks on your device.')).toBeInTheDocument()
    expect(container.textContent).not.toContain('FreeFrame')
  })

  it('welcomes the first admin to the instance', () => {
    const { container } = render(<SetupWizard />)
    expect(screen.getByRole('heading', { name: 'Welcome to Northwind Studios' })).toBeInTheDocument()
    expect(container.textContent).not.toContain('FreeFrame')
  })

  it('explains a missing frame rate without naming the product', () => {
    render(<FpsPromptDialog open onOpenChange={vi.fn()} onConfirm={vi.fn()} />)
    expect(screen.getByText(/uploaded before frame rates were captured automatically/)).toBeInTheDocument()
    expect(document.body.textContent).not.toContain('FreeFrame')
  })
})
