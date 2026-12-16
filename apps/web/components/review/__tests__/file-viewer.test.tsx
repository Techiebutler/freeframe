/**
 * The review screen for an asset that is not media: no preview, the file's
 * kind and name, and a download where the viewer may have one.
 */
import { describe, it, expect, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { FileViewer } from '../file-viewer'

describe('FileViewer', () => {
  it('shows the name, the kind, the extension and the size', () => {
    const { container } = render(
      <FileViewer name="rushes.zip" fileName="rushes.zip" mimeType="application/zip" sizeBytes={5 * 1024 * 1024} />,
    )

    expect(screen.getByText('rushes.zip')).toBeInTheDocument()
    expect(screen.getByText(/^Archive · ZIP · 5(\.0)? MB$/)).toBeInTheDocument()
    expect(container.querySelector('svg[data-file-kind="archive"]')).toBeInTheDocument()
  })

  it('does not say the kind twice when it is the extension', () => {
    render(<FileViewer name="contract" fileName="contract.pdf" />)
    expect(screen.getByText('PDF')).toBeInTheDocument()
  })

  it('works from the extension a share link sends, given with its dot', () => {
    const { container } = render(<FileViewer name="Brief" fileName=".docx" />)
    expect(screen.getByText('Document · DOCX')).toBeInTheDocument()
    expect(container.querySelector('svg[data-file-kind="document"]')).toBeInTheDocument()
  })

  it('says there is no preview and offers the download', async () => {
    const onDownload = vi.fn().mockResolvedValue(undefined)
    render(<FileViewer name="rushes.zip" fileName="rushes.zip" onDownload={onDownload} />)

    expect(screen.getByText(/this file has no preview\. download it to open it\./i)).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Download' }))

    expect(onDownload).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Download' })).not.toBeDisabled())
  })

  it('does not start a second download while one is being prepared', async () => {
    let finish!: () => void
    const onDownload = vi.fn(() => new Promise<void>((resolve) => { finish = resolve }))
    render(<FileViewer name="rushes.zip" fileName="rushes.zip" onDownload={onDownload} />)

    const button = screen.getByRole('button', { name: 'Download' })
    await userEvent.click(button)
    expect(button).toBeDisabled()
    await userEvent.click(button)
    expect(onDownload).toHaveBeenCalledTimes(1)

    finish()
    await waitFor(() => expect(button).not.toBeDisabled())
  })

  it('has no download button where the viewer may not download', () => {
    // A share link with downloads turned off.
    render(<FileViewer name="rushes.zip" fileName="rushes.zip" />)

    expect(screen.queryByRole('button', { name: 'Download' })).toBeNull()
    expect(screen.getByText('This file has no preview.')).toBeInTheDocument()
  })
})
