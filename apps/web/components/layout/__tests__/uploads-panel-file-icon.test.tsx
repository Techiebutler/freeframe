/**
 * A row that is not media shows the icon the grid gives it once it is
 * uploaded, the generic one included. An .mts the browser calls `video/mp2t`
 * is not media FreeFrame transcodes, so it uploads as a plain file: it must not
 * show a Film icon in the panel and a file icon in the grid.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'

vi.stubGlobal(
  'IntersectionObserver',
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  },
)
import { render } from '@testing-library/react'

vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  api: { post: vi.fn(), get: vi.fn().mockResolvedValue([]) },
}))

import { UploadsPanel } from '../uploads-panel'
import { useUploadStore, type UploadFile } from '@/stores/upload-store'
import { signInAs } from '@/test/upload-session'

beforeEach(() => signInAs('u1'))

function row(patch: Partial<UploadFile>): UploadFile {
  return {
    id: 'row-1', fileName: 'A047C012.mov', fileSize: 1024, fileType: 'video/quicktime',
    projectId: 'p1', projectName: 'Season 2', assetName: 'A047C012',
    progress: 40, processingProgress: 0, status: 'uploading',
    assetId: 'a1', versionId: 'v1', uploadId: 'u1', createdAt: Date.now(), ownerId: 'u1',
    ...patch,
  }
}

function open(file: UploadFile) {
  useUploadStore.setState({
    files: [file], panelOpen: true, historyLoaded: true, historyHasMore: false,
  })
  return render(<UploadsPanel />).container
}

const filmIcon = (container: HTMLElement) => container.querySelector('svg.lucide-film')

describe('the icon of a row in the Uploads panel', () => {
  it('is the generic file icon for an .mts sent as video/mp2t, not Film', () => {
    const container = open(row({ fileName: 'clip.mts', fileType: 'video/mp2t', assetName: 'clip' }))

    expect(filmIcon(container)).toBeNull()
    expect(container.querySelector('svg[data-file-kind="generic"]')).not.toBeNull()
  })

  // The control for the check above: the same selector finds Film on a video
  // FreeFrame transcodes, so its absence above means something.
  it('is Film for a video that is transcoded', () => {
    const container = open(row({}))

    expect(filmIcon(container)).not.toBeNull()
    expect(container.querySelector('svg[data-file-kind]')).toBeNull()
  })
})
