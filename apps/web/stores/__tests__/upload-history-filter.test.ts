/**
 * The uploads panel has to ask for the user's own uploads, not for everything.
 *
 * `GET /me/assets` without a filter returns every asset in every project the
 * user is a member of, in any role, plus anything shared with or assigned to
 * them. So a reviewer who has never uploaded a file saw other people's cuts
 * listed under "Uploads".
 *
 * `filter=owned` was the narrow fix, and it is the creator of the ASSET: a new
 * version the user sent of a colleague's asset was missing, and an asset they
 * created long ago was paged by that date, pages below a version of it they
 * sent today. `filter=uploaded` is the versions they uploaded, newest upload
 * first (#399), and each asset comes with the one it is listed for as
 * `uploaded_version`, which is what the row shows.
 *
 * Both pages are pinned, not just the first. Filtering only `fetchHistory`
 * would be worse than filtering neither: the panel would look right until
 * someone scrolled, and then start filling with strangers' assets halfway down
 * a list nobody would think to distrust.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'

vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  api: { post: vi.fn(), get: vi.fn() },
}))

import { api } from '@/lib/api'
import { useUploadStore, visibleFiles } from '../upload-store'
import { signInAs, row } from '@/test/upload-session'
import type { AssetResponse, AssetVersion } from '@/types'

/** Every `/me/assets` path the store requested, in order. */
function historyRequests(): string[] {
  return vi
    .mocked(api.get)
    .mock.calls.map((c) => String(c[0]))
    .filter((p) => p.startsWith('/me/assets'))
}

const HOUR = 3_600_000

/** Version `n` of asset `assetId`, ready, which `uploadedBy` sent at `at`. */
function version(assetId: string, n: number, uploadedBy: string, at: number, fileName: string): AssetVersion {
  return {
    id: `${assetId}-v${n}`, asset_id: assetId, version_number: n, processing_status: 'ready', created_by: uploadedBy,
    created_at: new Date(at).toISOString(), deleted_at: null, last_activity_at: null,
    files: [{ original_filename: fileName, file_size_bytes: 2048, mime_type: 'video/quicktime' }],
  } as unknown as AssetVersion
}

beforeEach(() => {
  vi.clearAllMocks()
  signInAs('u1')
  vi.mocked(api.get).mockResolvedValue([] as never)
  useUploadStore.setState({
    files: [],
    historyLoaded: false,
    historyLoading: false,
    historySkip: 0,
    historyHasMore: true,
  })
})

describe('the uploads panel asks only for the user’s own uploads', () => {
  it('asks for filter=uploaded on the first page', async () => {
    await useUploadStore.getState().fetchHistory()

    expect(historyRequests()).toHaveLength(1)
    expect(historyRequests()[0]).toContain('filter=uploaded')
  })

  it('asks for filter=uploaded on every later page too', async () => {
    // The mutation this exists for: fixing `fetchHistory` and forgetting
    // `fetchMoreHistory`, which leaves the bug one scroll away.
    useUploadStore.setState({ historySkip: 20, historyHasMore: true })
    await useUploadStore.getState().fetchMoreHistory()

    expect(historyRequests()).toHaveLength(1)
    expect(historyRequests()[0]).toContain('filter=uploaded')
    expect(historyRequests()[0]).toContain('skip=20')
  })

  it('never asks without a filter', async () => {
    await useUploadStore.getState().fetchHistory()
    useUploadStore.setState({ historyLoading: false, historyHasMore: true })
    await useUploadStore.getState().fetchMoreHistory()

    expect(historyRequests()).toHaveLength(2)
    for (const path of historyRequests()) {
      expect(path).toMatch(/[?&]filter=uploaded(&|$)/)
    }
  })
})

describe('a history row is the user’s own upload', () => {
  it('shows the version the user sent of a colleague’s asset, not a newer one of theirs', async () => {
    // A colleague created the asset and has sent a version since the user's,
    // so `latest_version` is theirs. The row is the user's upload: its file,
    // its time, and theirs to see.
    const sent = Date.now() - 2 * HOUR
    vi.mocked(api.get).mockResolvedValue([{
      id: 'a1', project_id: 'p1', name: 'Interview', asset_type: 'video', created_by: 'colleague',
      latest_version: version('a1', 3, 'colleague', Date.now() - HOUR, 'colleague-cut.mov'),
      uploaded_version: version('a1', 2, 'u1', sent, 'my-cut.mov'),
    }] as unknown as AssetResponse[] as never)

    await useUploadStore.getState().fetchHistory()

    const [shown] = visibleFiles(useUploadStore.getState())
    expect(shown).toMatchObject({
      id: 'history-a1-u1', assetId: 'a1', versionId: 'a1-v2', fileName: 'my-cut.mov',
      createdAt: sent, ownerId: 'u1', fromHistory: true,
    })
  })

  it('is not hidden by a row of the asset’s creator, only by one of the user’s own', async () => {
    // The colleague who created the asset sent their version from this browser
    // too. Their row stands in for nothing of the user's, so the history row is
    // listed; a row of the user's own for the asset does stand in, and the
    // asset is not listed twice.
    const answer = [{
      id: 'a1', project_id: 'p1', name: 'Interview', asset_type: 'video', created_by: 'colleague',
      latest_version: version('a1', 3, 'colleague', Date.now() - HOUR, 'colleague-cut.mov'),
      uploaded_version: version('a1', 2, 'u1', Date.now() - 2 * HOUR, 'my-cut.mov'),
    }] as unknown as AssetResponse[]
    vi.mocked(api.get).mockResolvedValue(answer as never)
    const theirs = row({ id: 'theirs', ownerId: 'colleague', assetId: 'a1', versionId: 'a1-v3', status: 'complete' })
    useUploadStore.setState({ files: [theirs] })

    await useUploadStore.getState().fetchHistory()

    expect(visibleFiles(useUploadStore.getState()).map((f) => f.id)).toEqual(['history-a1-u1'])

    const mine = row({ id: 'mine', assetId: 'a1', versionId: 'a1-v2', status: 'complete' })
    useUploadStore.setState({ files: [theirs, mine], historyLoaded: false })

    await useUploadStore.getState().fetchHistory()

    expect(visibleFiles(useUploadStore.getState()).map((f) => f.id)).toEqual(['mine'])
  })

  it('leaves out an asset that comes back without an upload of the user’s', async () => {
    // Nothing for the row to show, and nobody to show it to. The rest of the
    // page is listed as usual.
    vi.mocked(api.get).mockResolvedValue([{
      id: 'a1', project_id: 'p1', name: 'Interview', asset_type: 'video', created_by: 'u1',
      latest_version: version('a1', 1, 'u1', Date.now(), 'cut.mov'),
      uploaded_version: null,
    }, {
      id: 'a2', project_id: 'p1', name: 'B-roll', asset_type: 'video', created_by: 'u1',
      latest_version: version('a2', 4, 'u1', Date.now(), 'b-roll.mov'),
      uploaded_version: version('a2', 4, 'u1', Date.now(), 'b-roll.mov'),
    }] as unknown as AssetResponse[] as never)

    await useUploadStore.getState().fetchHistory()

    expect(useUploadStore.getState().files.map((f) => f.id)).toEqual(['history-a2-u1'])
  })
})
