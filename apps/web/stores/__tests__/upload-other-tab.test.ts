/**
 * An upload another tab is still sending.
 *
 * Rows are persisted to `localStorage`, which every tab of the origin shares, so
 * a second tab reads the first tab's in-flight rows. It used to rewrite every one
 * of them to `interrupted` and offer Discard, and the server accepted the discard,
 * because the version really was still uploading: the first tab's next part got
 * NoSuchUpload, and hours of transfer were gone from a row that said it had
 * already stopped.
 *
 * The same happens without a second tab. History rows for a version still
 * `uploading` come back as `interrupted` too, so a laptop showed a phone's live
 * upload the same way -- which is why the server's activity timestamp is asked as
 * well, and not only the heartbeat tabs leave for each other.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'

vi.mock('@/lib/api', () => ({
  api: { post: vi.fn(), get: vi.fn() },
  ApiError: class ApiError extends Error {
    status: number
    detail: string
    constructor(status: number, detail: string) {
      super(detail)
      this.name = 'ApiError'
      this.status = status
      this.detail = detail
    }
  },
}))

import { api } from '@/lib/api'
import { useUploadStore, currentTabId, LIVE_WINDOW_MS, RESUME_CLAIM_PREFIX, resumeClaimKey, __uploadQueueTesting } from '../upload-store'
import type { UploadFile } from '../upload-store'
import { installXhrFake, ok, type PartHandler } from '@/test/xhr-fake'
import { signInAs } from '@/test/upload-session'
import { answerBatch } from '@/test/assets-batch'

// The upload queue is tab-wide module state: start every test from an empty one.
beforeEach(() => __uploadQueueTesting.reset())
// Rows belong to the account that added them, and only its rows are shown and polled.
beforeEach(() => signInAs('u1'))

const MB = 1024 * 1024
const VERSION_ID = 'version-1'
const ASSET_ID = 'asset-1'
const OTHER_TAB = 'some-other-tab'

function row(overrides: Partial<UploadFile> = {}): UploadFile {
  return {
    id: 'row-1', fileName: 'clip.mp4', fileSize: 23 * MB, fileType: 'video/mp4',
    projectId: 'project-1', assetName: 'clip', progress: 41, processingProgress: 0,
    status: 'uploading', assetId: ASSET_ID, versionId: VERSION_ID, uploadId: 'u1',
    createdAt: Date.now(),
    ownerId: 'u1',
    ...overrides,
  }
}

function rowOf(id: string) {
  return useUploadStore.getState().files.find((f) => f.id === id)!
}

/** What zustand's persist middleware does on the way in. */
function rehydrate(stored: UploadFile[]): UploadFile[] {
  const opts = (useUploadStore as unknown as {
    persist: { getOptions: () => { merge?: (p: unknown, c: unknown) => { files: UploadFile[] } } }
  }).persist.getOptions()
  return opts.merge!({ files: stored }, { files: [] }).files
}

function resumeInfo(lastActivity: Date | null) {
  return {
    state: 'resumable', upload_id: 'u1', s3_key: 'raw/p/a/v/original.mp4',
    asset_id: ASSET_ID, version_id: VERSION_ID, chunk_size_bytes: 10 * MB,
    file_size_bytes: 23 * MB, original_filename: 'clip.mp4', mime_type: 'video/mp4',
    held_part_numbers: [], last_activity_at: lastActivity?.toISOString() ?? null,
  }
}

const secondsAgo = (n: number) => new Date(Date.now() - n * 1000)

// ---------------------------------------------------------- reading a stored row

describe('a stored in-flight row, judged by the tab that loads it', () => {
  it('is another tab\'s live transfer while that tab keeps stamping it', () => {
    const [loaded] = rehydrate([row({ ownerTab: OTHER_TAB, heartbeatAt: Date.now() - 5_000 })])

    expect(loaded.status).toBe('elsewhere')
  })

  it('is interrupted once that tab has stopped stamping it', () => {
    const [loaded] = rehydrate([
      row({ ownerTab: OTHER_TAB, heartbeatAt: Date.now() - LIVE_WINDOW_MS - 1 }),
    ])

    expect(loaded.status).toBe('interrupted')
  })

  it('is interrupted straight away after this tab reloads, however fresh the stamp', () => {
    // The case the persisted rows exist for. The transfer died with the page,
    // and making the user wait out a window before Resume appears would be
    // the feature failing at the one moment it is for.
    const [loaded] = rehydrate([row({ ownerTab: currentTabId(), heartbeatAt: Date.now() })])

    expect(loaded.status).toBe('interrupted')
  })

  it('stays a running upload when it came from history, which has no upload id', () => {
    // Found by driving two tabs in a real browser: the history row for a
    // running upload was stored as Elsewhere, and the next tab to load it
    // turned it into "Failed -- Upload interrupted", with no way to resume.
    const [loaded] = rehydrate([
      row({ id: 'history-asset-1', status: 'elsewhere', uploadId: undefined, elsewhereUntil: Date.now() + 60_000 }),
    ])

    expect(loaded.status).toBe('elsewhere')
  })

  it('offers it as interrupted once the window it was held for has passed', () => {
    const [loaded] = rehydrate([
      row({ id: 'history-asset-1', status: 'elsewhere', uploadId: undefined, elsewhereUntil: Date.now() - 1 }),
    ])

    expect(loaded.status).toBe('interrupted')
  })

  it('is still failed when it never got an upload id', () => {
    const [loaded] = rehydrate([
      row({ ownerTab: OTHER_TAB, heartbeatAt: Date.now(), versionId: undefined, uploadId: undefined }),
    ])

    expect(loaded.status).toBe('failed')
  })
})

// ---------------------------------------------------------- noticing it stopped

describe('a row sent from elsewhere, while this tab watches', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.localStorage.clear()
    signInAs('u1')
    vi.mocked(api.get).mockResolvedValue(null as never)
  })

  /** What the sending tab last wrote to shared storage. */
  function otherTabWrote(heartbeatAt: number) {
    window.localStorage.setItem('ff-uploads', JSON.stringify({
      state: { files: [row({ ownerTab: OTHER_TAB, heartbeatAt })] }, version: 0,
    }))
  }

  it('stays elsewhere while the other tab is still stamping it', async () => {
    // Its own copy of the stamp is from when this tab loaded, long ago. What
    // counts is what the sending tab is writing now.
    useUploadStore.setState({
      files: [row({ status: 'elsewhere', ownerTab: OTHER_TAB, heartbeatAt: Date.now() - LIVE_WINDOW_MS * 2 })],
    })
    otherTabWrote(Date.now())

    await useUploadStore.getState().refreshProcessingItems()

    expect(rowOf('row-1').status).toBe('elsewhere')
  })

  it('becomes interrupted when the other tab has gone quiet', async () => {
    useUploadStore.setState({
      files: [row({ status: 'elsewhere', ownerTab: OTHER_TAB, heartbeatAt: Date.now() })],
    })
    otherTabWrote(Date.now() - LIVE_WINDOW_MS - 1)

    await useUploadStore.getState().refreshProcessingItems()

    expect(rowOf('row-1').status).toBe('interrupted')
  })

  it('stays elsewhere for the window the server named, which leaves no stamp here', async () => {
    // Another device sends no heartbeat into this browser's storage.
    useUploadStore.setState({
      files: [row({ status: 'elsewhere', elsewhereUntil: Date.now() + 60_000 })],
    })

    await useUploadStore.getState().refreshProcessingItems()

    expect(rowOf('row-1').status).toBe('elsewhere')
  })
})

// ---------------------------------------------------------- refusing to touch it

describe('discarding or resuming an upload that is still moving somewhere else', () => {
  let put = vi.fn<PartHandler>()

  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.post).mockResolvedValue({} as never)
    put = vi.fn<PartHandler>(() => ok('"e"'))
    installXhrFake(put)
  })

  it('does not discard a row this tab did not start when the server saw it move just now', async () => {
    useUploadStore.setState({ files: [row({ status: 'interrupted', ownerTab: undefined })] })
    vi.mocked(api.get).mockResolvedValue(resumeInfo(secondsAgo(20)) as never)

    const refused = await useUploadStore.getState().discardUpload('row-1')

    expect(refused).toMatch(/another tab or on another device/)
    expect(api.post).not.toHaveBeenCalledWith('/upload/abort', expect.anything())
    expect(rowOf('row-1').status).toBe('elsewhere')
  })

  it('discards it once the server has not seen it move for the whole window', async () => {
    useUploadStore.setState({ files: [row({ status: 'interrupted', ownerTab: undefined })] })
    vi.mocked(api.get).mockResolvedValue(
      resumeInfo(new Date(Date.now() - LIVE_WINDOW_MS - 1000)) as never,
    )

    await useUploadStore.getState().discardUpload('row-1')

    expect(api.post).toHaveBeenCalledWith('/upload/abort', expect.objectContaining({ discard: true }), { pinSubject: 'u1' })
    expect(useUploadStore.getState().files).toEqual([])
  })

  it('discards this tab\'s own row without waiting, since this tab knows it stopped', async () => {
    // A network drop a few seconds ago is recent activity too. Refusing here
    // would lock the user out of their own upload for the length of the window.
    // With the heartbeat this tab wrote while it was sending: a row it owns
    // always has one, and it is what says how long ago this tab stopped.
    useUploadStore.setState({
      files: [row({ status: 'interrupted', ownerTab: currentTabId(), heartbeatAt: Date.now() })],
    })
    vi.mocked(api.get).mockResolvedValue(resumeInfo(secondsAgo(5)) as never)

    await useUploadStore.getState().discardUpload('row-1')

    expect(api.post).toHaveBeenCalledWith('/upload/abort', expect.objectContaining({ discard: true }), { pinSubject: 'u1' })
  })

  it('refuses to discard an upload another device has taken over', async () => {
    // The row still carries this tab's id, because this tab started the
    // transfer -- and then it died, its catch wrote `interrupted`, and the user
    // picked the upload up on their phone. Keying the exemption on that id let
    // the laptop abort the multipart upload, delete the objects and soft-delete
    // the version, after which the phone got a 403 on its next presign. The tab
    // stopped stamping when its transfer died, so its own heartbeat is what
    // says it is no longer the one sending.
    useUploadStore.setState({
      files: [row({
        status: 'interrupted',
        ownerTab: currentTabId(),
        heartbeatAt: Date.now() - 10 * 60 * 1000,
      })],
    })
    vi.mocked(api.get).mockResolvedValue(resumeInfo(secondsAgo(2)) as never)

    const refused = await useUploadStore.getState().discardUpload('row-1')

    expect(refused).toMatch(/another tab or on another device/)
    expect(api.post).not.toHaveBeenCalledWith('/upload/abort', expect.anything())
    expect(rowOf('row-1').status).toBe('elsewhere')
  })

  it('refuses to discard while a cancelled resume of it is still waiting for /parts', async () => {
    // Cancel puts the resume back to plain `interrupted`, which offers Discard,
    // but its run keeps its controller until `/parts` answers. That controller
    // sends nothing, and counting it as this tab sending let the Discard abort
    // an upload the server had just seen another device move.
    useUploadStore.setState({ files: [row({ status: 'interrupted', ownerTab: undefined })] })
    let answerResume: (info: unknown) => void = () => {}
    vi.mocked(api.get)
      .mockImplementationOnce(() => new Promise((resolve) => { answerResume = resolve }) as never)
      .mockResolvedValue(resumeInfo(secondsAgo(2)) as never)

    useUploadStore.getState().resumeUpload('row-1', new File([new Uint8Array(10)], 'clip.mp4'))
    await vi.waitFor(() => expect(api.get).toHaveBeenCalledTimes(1))
    useUploadStore.getState().cancelUpload('row-1')
    expect(rowOf('row-1').status).toBe('interrupted')
    expect(__uploadQueueTesting.hasAbortController('row-1')).toBe(true)

    const refused = await useUploadStore.getState().discardUpload('row-1')

    expect(refused).toMatch(/another tab or on another device/)
    expect(vi.mocked(api.post).mock.calls.map(([path]) => path)).not.toContain('/upload/abort')
    expect(rowOf('row-1').status).toBe('elsewhere')
    answerResume(resumeInfo(secondsAgo(2)))
    await vi.waitFor(() => expect(__uploadQueueTesting.runningIds()).toEqual([]))
    expect(put).not.toHaveBeenCalled()
  })

  it('does not resume into an upload another tab is still sending parts into', async () => {
    // Two tabs PUTting the same part numbers leave the completing tab with
    // ETags that no longer match what is stored.
    useUploadStore.setState({ files: [row({ status: 'interrupted', ownerTab: undefined })] })
    vi.mocked(api.get).mockResolvedValue(resumeInfo(secondsAgo(20)) as never)

    useUploadStore.getState().resumeUpload('row-1', new File([new Uint8Array(10)], 'clip.mp4'))
    await vi.waitFor(() => expect(rowOf('row-1').status).toBe('elsewhere'))

    expect(api.post).not.toHaveBeenCalledWith('/upload/presign-part', expect.anything())
    expect(put).not.toHaveBeenCalled()
  })
})

// ---------------------------------------------------------- the second attempt

describe('after a refusal', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.post).mockResolvedValue({} as never)
  })

  it('holds the row only until the server stops counting the upload as live', async () => {
    // Held for a fresh window from the refusal, the row kept saying Elsewhere
    // for up to two and a half minutes after a second attempt could already
    // have worked -- which, with a refusal that also renewed the activity it
    // refused on, read as a resume that never became possible.
    useUploadStore.setState({ files: [row({ status: 'interrupted', ownerTab: undefined })] })
    const lastMoved = secondsAgo(100)
    vi.mocked(api.get).mockResolvedValue(resumeInfo(lastMoved) as never)

    await useUploadStore.getState().discardUpload('row-1')

    expect(rowOf('row-1').elsewhereUntil).toBe(lastMoved.getTime() + LIVE_WINDOW_MS)
  })
})

// ---------------------------------------------------------- history from another device

describe('an upload that only history knows about', () => {
  function assetUploading(lastActivity: Date) {
    return {
      id: 'asset-9', project_id: 'project-1', name: 'clip', asset_type: 'video',
      uploaded_version: {
        id: 'version-9', asset_id: 'asset-9', version_number: 1,
        processing_status: 'uploading', created_by: 'u', created_at: new Date().toISOString(),
        deleted_at: null, last_activity_at: lastActivity.toISOString(), files: [],
      },
    }
  }

  beforeEach(() => {
    vi.clearAllMocks()
    useUploadStore.setState({ files: [], historyLoaded: false })
  })

  it('is shown as running elsewhere while the other device is still sending it', async () => {
    // It came back as Interrupted, with Resume and Discard, while another
    // browser was still uploading it.
    vi.mocked(api.get).mockResolvedValue([assetUploading(secondsAgo(20))] as never)

    await useUploadStore.getState().fetchHistory()

    expect(useUploadStore.getState().files[0].status).toBe('elsewhere')
  })

  it('is interrupted once it has not moved for the whole window', async () => {
    vi.mocked(api.get).mockResolvedValue([assetUploading(secondsAgo(600))] as never)

    await useUploadStore.getState().fetchHistory()

    expect(useUploadStore.getState().files[0].status).toBe('interrupted')
  })
})

// ---------------------------------------------------------- stamping its own

describe('a tab that is sending', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useUploadStore.setState({ files: [] })
  })

  // A hidden tab's timers run about once a minute and its requests do not, so
  // on the timer alone the stamp fell behind the transfer. Every finished part
  // stamps the row too. Many parts, because progress also stamps and reports
  // at most 96 times: with one part, a stamp per percent and a stamp per part
  // are the same thing, and a test of one part cannot tell them apart.
  const PARTS = 201
  const PART = 1000
  const SIZE = (PARTS - 1) * PART + 500

  const ways: Array<[string, () => string]> = [
    ['a new upload', () => useUploadStore.getState().startUpload(
      new File([new Uint8Array(SIZE)], 'clip.mp4', { type: 'video/mp4' }), 'project-1', 'clip',
    )!],
    ['a new version', () => useUploadStore.getState().startVersionUpload(
      new File([new Uint8Array(SIZE)], 'clip.mp4', { type: 'video/mp4' }), ASSET_ID, 'clip', 'project-1',
    )!],
    ['a resume', () => {
      useUploadStore.setState({
        files: [row({ status: 'interrupted', fileSize: SIZE, ownerTab: undefined, heartbeatAt: undefined })],
      })
      vi.mocked(api.get).mockResolvedValue({
        ...resumeInfo(null), chunk_size_bytes: PART, file_size_bytes: SIZE,
      } as never)
      useUploadStore.getState().resumeUpload(
        'row-1', new File([new Uint8Array(SIZE)], 'clip.mp4', { type: 'video/mp4' }),
      )
      return 'row-1'
    }],
  ]

  it.each(ways)('stamps the row with every finished part of %s, not only when the percent moves', async (_, start) => {
    let clock = 1_000_000
    const now = vi.spyOn(Date, 'now').mockImplementation(() => (clock += 1000))
    vi.mocked(api.post).mockImplementation((path: string) => {
      if (path === '/upload/initiate' || path.endsWith('/versions')) {
        return Promise.resolve({
          upload_id: 'u1', s3_key: 'raw/k', asset_id: ASSET_ID,
          version_id: VERSION_ID, chunk_size_bytes: PART,
        }) as never
      }
      if (path === '/upload/presign-part') {
        return Promise.resolve({ presigned_url: 'https://s3.example/p' }) as never
      }
      return new Promise(() => {}) as never // completion never answers
    })
    installXhrFake(() => ok('"e"'))

    const stamps = new Set<number>()
    const unsubscribe = useUploadStore.subscribe((state) => {
      for (const f of state.files) if (f.heartbeatAt !== undefined) stamps.add(f.heartbeatAt)
    })
    try {
      start()
      await vi.waitFor(() =>
        expect(api.post).toHaveBeenCalledWith('/upload/complete', expect.anything(), { pinSubject: 'u1' }),
      )

      expect(stamps.size).toBeGreaterThanOrEqual(PARTS)
    } finally {
      unsubscribe()
      now.mockRestore()
    }
  })

  it('stamps the row while the parts are going up, not only once they are done', async () => {
    // A stamp only counts while the upload is still running: another tab reads
    // it to decide whether to offer Discard now, and a pile of stamps written
    // after the last part would leave the whole transfer looking stopped. So
    // every PUT looks at the stamp as it leaves. A part only starts once one
    // before it has finished, so the PUT one pool width later must see a newer
    // stamp. With 2001 parts, the at most 96 stamps progress writes leave long
    // runs of PUTs seeing the same one.
    const PARTS = 2001
    const POOL = 5 // UPLOAD_CONCURRENCY when <html> carries none (jsdom's has no data attribute)
    let clock = 1_000_000
    const now = vi.spyOn(Date, 'now').mockImplementation(() => (clock += 1000))
    vi.mocked(api.post).mockImplementation((path: string) => {
      if (path === '/upload/initiate') {
        return Promise.resolve({
          upload_id: 'u1', s3_key: 'raw/k', asset_id: ASSET_ID,
          version_id: VERSION_ID, chunk_size_bytes: 1000,
        }) as never
      }
      if (path === '/upload/presign-part') {
        return Promise.resolve({ presigned_url: 'https://s3.example/p' }) as never
      }
      return new Promise(() => {}) as never // completion never answers
    })
    let id = ''
    const seenAtPut: number[] = []
    installXhrFake(() => {
      seenAtPut.push(rowOf(id).heartbeatAt!)
      return ok('"e"')
    })

    try {
      id = useUploadStore.getState().startUpload(
        new File([new Uint8Array(PARTS * 1000)], 'clip.mp4', { type: 'video/mp4' }), 'project-1', 'clip',
      )!
      await vi.waitFor(() => expect(seenAtPut).toHaveLength(PARTS), { timeout: 20_000 })

      const stale = seenAtPut.slice(POOL).filter((stamp, i) => stamp <= seenAtPut[i])
      expect(stale).toHaveLength(0)
    } finally {
      now.mockRestore()
    }
  }, 30_000)

  it('claims the row and stamps it at its turn, and not before', async () => {
    // A row waiting in the queue has nothing on the server for another tab to
    // be told about. The claim comes with the turn: here the first file is
    // still starting, and until its initiate answers it counts as the whole
    // part budget, so the second waits.
    let answerFirst!: (value: unknown) => void
    vi.mocked(api.post).mockImplementation(((path: string) => {
      if (path === '/upload/initiate' && !answerFirst) {
        return new Promise((resolve) => {
          answerFirst = resolve
        })
      }
      return new Promise(() => {})
    }) as never)
    const big = (name: string) => {
      const file = new File([new Uint8Array(10)], name, { type: 'video/mp4' })
      Object.defineProperty(file, 'size', { value: 50 * MB })
      return file
    }

    const first = useUploadStore.getState().startUpload(big('a.mp4'), 'project-1', 'a')!
    const second = useUploadStore.getState().startUpload(big('b.mp4'), 'project-1', 'b')!

    expect(rowOf(first).ownerTab).toBe(currentTabId())
    expect(rowOf(first).heartbeatAt).toBeGreaterThan(Date.now() - 1000)
    expect(rowOf(second).status).toBe('queued')
    expect(rowOf(second).ownerTab).toBeUndefined()
    expect(rowOf(second).heartbeatAt).toBeUndefined()

    // The initiate follows the readability probe (spec goal 5), so it leaves a
    // moment after the turn rather than in the same tick.
    await vi.waitFor(() => expect(answerFirst).toBeTypeOf('function'))

    // Five parts of 10 MB once the first answers: a part slot is still not
    // free, so the second keeps waiting, unclaimed.
    answerFirst({
      upload_id: 'u1', s3_key: 'raw/k', asset_id: ASSET_ID, version_id: VERSION_ID, chunk_size_bytes: 10 * MB,
    })
    await new Promise((r) => setTimeout(r, 0))
    expect(rowOf(second).ownerTab).toBeUndefined()
  })
})

// ---------------------------------------------------------- cancel

describe('cancelling an upload', () => {
  let put = vi.fn<PartHandler>()

  beforeEach(() => {
    vi.clearAllMocks()
    useUploadStore.setState({ files: [], versionsRevision: 0 })
    vi.mocked(api.post).mockImplementation((path: string) => {
      if (path === '/upload/initiate') {
        return Promise.resolve({
          upload_id: 'u1', s3_key: 'raw/k', asset_id: ASSET_ID,
          version_id: VERSION_ID, chunk_size_bytes: 10 * MB,
        }) as never
      }
      if (path === '/upload/presign-part') {
        return Promise.resolve({ presigned_url: 'https://s3.example/p' }) as never
      }
      return Promise.resolve({}) as never
    })
    // A part that only ends when it is aborted.
    put = vi.fn<PartHandler>(() => new Promise(() => {}))
    installXhrFake(put)
  })

  it('throws the upload away rather than recording a failure, and tells the version list', async () => {
    // A plain abort left the version `failed`: a red badge in the switcher for
    // an upload somebody stopped on purpose. And nothing told the switcher,
    // which went on saying "Uploading" until a reload.
    const id = useUploadStore.getState().startUpload(
      new File([new Uint8Array(10)], 'clip.mp4', { type: 'video/mp4' }), 'project-1', 'clip',
    )!
    await vi.waitFor(() => expect(put).toHaveBeenCalled())

    useUploadStore.getState().cancelUpload(id)

    await vi.waitFor(() => expect(useUploadStore.getState().versionsRevision).toBe(1))
    expect(api.post).toHaveBeenCalledWith('/upload/abort', {
      s3_key: 'raw/k', upload_id: 'u1', version_id: VERSION_ID, discard: true,
    }, { pinSubject: 'u1' })
  })
})

// ------------------------------------------------- what this tab may overwrite

describe('writing to storage every tab shares', () => {
  const KEY = 'ff-uploads'

  /** The storage zustand actually writes through, merge and all. */
  function storage() {
    return (useUploadStore as unknown as {
      persist: { getOptions: () => { storage: {
        setItem: (name: string, value: unknown) => void
      } } }
    }).persist.getOptions().storage
  }

  function seedStorage(files: Partial<UploadFile>[]) {
    window.localStorage.setItem(KEY, JSON.stringify({
      state: { files: files.map((f) => row(f)) }, version: 0,
    }))
  }

  function storedFiles(): UploadFile[] {
    return JSON.parse(window.localStorage.getItem(KEY)!).state.files
  }

  function write(files: Partial<UploadFile>[]) {
    storage().setItem(KEY, { state: { files: files.map((f) => row(f)) }, version: 0 })
  }

  beforeEach(() => {
    window.localStorage.clear()
    signInAs('u1')
  })

  it('does not roll back a heartbeat another tab wrote more recently', () => {
    // The whole reason the sweep reads storage rather than the row it hydrated.
    // Persist rewrites the entire key from this tab's own files after every
    // `set`, so without the merge one `setPanelOpen(true)` republished this
    // tab's three-minute-old copy of a row another tab had stamped two seconds
    // ago -- and the next sweep called that live transfer interrupted.
    const fresh = Date.now()
    seedStorage([{ id: 'row-1', ownerTab: 'tab-A', heartbeatAt: fresh }])

    write([{ id: 'row-1', ownerTab: 'tab-A', heartbeatAt: fresh - 3 * 60 * 1000 }])

    expect(storedFiles()[0].heartbeatAt).toBe(fresh)
  })

  it('writes its own rows as it has them', () => {
    // Nobody else is in a position to know better about a row this tab sends.
    const old = Date.now() - 60_000
    seedStorage([{ id: 'row-1', ownerTab: currentTabId(), heartbeatAt: old }])

    const now = Date.now()
    write([{ id: 'row-1', ownerTab: currentTabId(), heartbeatAt: now, progress: 88 }])

    expect(storedFiles()[0].heartbeatAt).toBe(now)
    expect(storedFiles()[0].progress).toBe(88)
  })

  it('keeps its own update when the stamp has not moved since the last write', () => {
    // Most writes fall between two heartbeats and carry the same stamp as the
    // copy already in storage. Deciding those on the stamp alone would send
    // every one of them back to what was stored: progress, status and the
    // upload id all frozen at whatever the last beat happened to catch.
    const beat = Date.now()
    seedStorage([{ id: 'row-1', ownerTab: currentTabId(), heartbeatAt: beat, progress: 10 }])

    write([{ id: 'row-1', ownerTab: currentTabId(), heartbeatAt: beat, progress: 50 }])

    expect(storedFiles()[0].progress).toBe(50)
  })

  it('does not erase a row another tab is still sending', () => {
    // A tab that never had the row must not publish its absence. If the sending
    // tab then dies, history answers with the display version, which skips
    // `uploading`, so a second version's upload would have no row anywhere.
    seedStorage([{ id: 'row-1', ownerTab: 'tab-A', heartbeatAt: Date.now() }])

    write([])

    expect(storedFiles().map((f) => f.id)).toEqual(['row-1'])
  })

  it('lets a row that nobody is sending be removed', () => {
    // Otherwise Discard, Dismiss and "clear completed" could never take effect.
    // The row is one this tab held (it wrote it), and then let go of.
    const stale = { id: 'row-1', ownerTab: 'tab-A', heartbeatAt: Date.now() - LIVE_WINDOW_MS - 1 }
    seedStorage([stale])
    write([stale])

    write([])

    expect(storedFiles()).toEqual([])
  })

  it('does not erase a row it once held while another tab is still sending it', () => {
    // This tab loaded or wrote the row, and another tab has since taken the
    // upload up. That this tab no longer writes it says nothing about a
    // transfer the other tab is running.
    const live = { id: 'row-1', ownerTab: 'tab-A', heartbeatAt: Date.now() }
    seedStorage([live])
    write([live])

    write([])

    expect(storedFiles().map((f) => f.id)).toEqual(['row-1'])
  })

  it('writes its own change to a row nobody stamps', () => {
    // History rows carry no tab and no heartbeat. Judged on the stamp alone,
    // the two missing stamps tied and storage won, so a refused Discard's
    // `elsewhere`, or a Discard's error, never left this tab.
    const createdAt = Date.now() - 60_000
    const before = { id: 'history-asset-1', status: 'interrupted' as const, createdAt, uploadId: undefined }
    seedStorage([before])
    write([before])

    const until = Date.now() + 60_000
    write([{ ...before, status: 'elsewhere', elsewhereUntil: until }])

    expect(storedFiles()[0].status).toBe('elsewhere')
    expect(storedFiles()[0].elsewhereUntil).toBe(until)
  })

  it('does not write its unchanged copy of an unstamped row over another tab\'s change', () => {
    // The other half of the same tie: a tab that has not touched the row since
    // its last write has nothing newer to say than the tab that did.
    const createdAt = Date.now() - 60_000
    const before = { id: 'history-asset-1', status: 'interrupted' as const, createdAt, uploadId: undefined }
    write([before])
    const until = Date.now() + 60_000
    seedStorage([{ ...before, status: 'elsewhere', elsewhereUntil: until }])

    write([before])

    expect(storedFiles()[0].status).toBe('elsewhere')
    expect(storedFiles()[0].elsewhereUntil).toBe(until)
  })

  it('lets this tab remove its own row', () => {
    const own = { id: 'row-1', ownerTab: currentTabId(), heartbeatAt: Date.now() }
    seedStorage([own])
    write([own])

    write([])

    expect(storedFiles()).toEqual([])
  })
})

// ------------------------------------- the poll, for a transfer on another device

describe('polling a row whose upload is running on another device', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.localStorage.clear()
    signInAs('u1')
  })

  function assetStillUploading(lastActivity: Date) {
    return {
      id: ASSET_ID,
      latest_version: {
        id: VERSION_ID,
        processing_status: 'uploading',
        last_activity_at: lastActivity.toISOString(),
      },
    }
  }

  it('turns an interrupted row back into elsewhere while the other device sends', async () => {
    // The sweep can only see heartbeats from other tabs of this browser, so a
    // transfer on a phone falls out of `elsewhere` about a window after history
    // was fetched. The poll had the answer in its hand and threw it away: the
    // version reads `uploading`, which maps to `interrupted`, which is what the
    // row already said -- so the early return fired and the row kept offering
    // Resume and Discard for an upload that was still running.
    useUploadStore.setState({ files: [row({ status: 'interrupted', ownerTab: undefined })] })
    vi.mocked(api.get).mockImplementation(answerBatch([assetStillUploading(secondsAgo(5))]) as never)

    await useUploadStore.getState().refreshProcessingItems()

    expect(rowOf('row-1').status).toBe('elsewhere')
    expect(rowOf('row-1').elsewhereUntil).toBeGreaterThan(Date.now())
  })

  it('leaves it interrupted once the other device has stopped', async () => {
    useUploadStore.setState({ files: [row({ status: 'interrupted', ownerTab: undefined })] })
    vi.mocked(api.get).mockImplementation(
      answerBatch([assetStillUploading(new Date(Date.now() - LIVE_WINDOW_MS - 1000))]) as never,
    )

    await useUploadStore.getState().refreshProcessingItems()

    expect(rowOf('row-1').status).toBe('interrupted')
  })

  it('leaves this tab its own dropped upload alone instead of calling it elsewhere', async () => {
    // The stamp the server hands back for a row this tab owns is this tab's
    // own trailing part activity, so it says nothing about a second sender.
    // Reading it as one took the upload away from the user who owned it: the
    // transfer drops, the version is still `uploading` with a stamp seconds
    // old, and the first poll inside half a minute turned the row `elsewhere`,
    // which offers no Resume, no Discard and no Cancel. The row then left
    // `watched`, so nothing polled it again and nothing corrected it for the
    // rest of the live window.
    useUploadStore.setState({
      files: [
        row({ status: 'interrupted', ownerTab: currentTabId(), heartbeatAt: Date.now() - 5000 }),
      ],
    })
    vi.mocked(api.get).mockImplementation(answerBatch([assetStillUploading(secondsAgo(5))]) as never)

    await useUploadStore.getState().refreshProcessingItems()

    expect(rowOf('row-1').status).toBe('interrupted')
    expect(rowOf('row-1').elsewhereUntil).toBeUndefined()
  })

  it('still hands a row it does not own to the device that is sending it', async () => {
    // The other half of the same branch, so the fix above cannot be widened
    // into switching the poll off. A row this tab never owned, with the server
    // reporting movement, is exactly what `elsewhere` exists to say.
    useUploadStore.setState({ files: [row({ status: 'interrupted', ownerTab: OTHER_TAB })] })
    vi.mocked(api.get).mockImplementation(answerBatch([assetStillUploading(secondsAgo(5))]) as never)

    await useUploadStore.getState().refreshProcessingItems()

    expect(rowOf('row-1').status).toBe('elsewhere')
  })

  it('keeps the progress it had rather than jumping to 100', async () => {
    useUploadStore.setState({
      files: [row({ status: 'interrupted', ownerTab: undefined, progress: 41 })],
    })
    vi.mocked(api.get).mockImplementation(answerBatch([assetStillUploading(secondsAgo(5))]) as never)

    await useUploadStore.getState().refreshProcessingItems()

    expect(rowOf('row-1').progress).toBe(41)
  })
})

// ---------------------------------------------------------- two tabs, one Resume each

describe('two tabs resuming the same upload at the same moment', () => {
  // Each tab looks in shared storage for the other's heartbeat once the server
  // has said which parts it holds, and in a real browser the two answers can
  // land together. Storage is shared across processes and a write reaches the
  // other tab a moment later, so each looked before the other's stamp arrived:
  // both presigned, sent both parts and completed the same upload (found by the
  // Phase 4 browser scenario R2, in WebKit). Here the other tab's moves land
  // just after this tab has looked, which is what that moment is.
  let put = vi.fn<PartHandler>()
  const longAgo = () => new Date(Date.now() - LIVE_WINDOW_MS - 60_000)
  /** Nothing held yet and one part to send: the file picked again is the 10-byte file it was. */
  const answer = () => ({ ...resumeInfo(longAgo()), file_size_bytes: 10 })

  beforeEach(() => {
    vi.clearAllMocks()
    window.localStorage.clear()
    signInAs('u1')
    useUploadStore.setState({ files: [row({ status: 'interrupted', ownerTab: undefined, heartbeatAt: undefined })] })
    vi.mocked(api.post).mockImplementation(((path: string) =>
      Promise.resolve(path === '/upload/presign-part' ? { presigned_url: 'https://s3.example/p' } : {})) as never)
    put = vi.fn<PartHandler>(() => ok('"e"'))
    installXhrFake(put)
  })

  /** The other tab's claim on the upload, as it writes it. */
  function otherTabClaims(at = Date.now()) {
    window.localStorage.setItem(resumeClaimKey('version-1'), JSON.stringify({ tab: OTHER_TAB, nonce: 'theirs', at }))
  }

  /** Every resume claim in storage, by key. */
  function storedClaims(): Record<string, unknown> {
    const out: Record<string, unknown> = {}
    for (let i = 0; i < window.localStorage.length; i++) {
      const key = window.localStorage.key(i)!
      if (key.startsWith(RESUME_CLAIM_PREFIX)) out[key] = JSON.parse(window.localStorage.getItem(key)!)
    }
    return out
  }

  /** What the other tab writes as it takes the upload up: its claim, then its heartbeat on the row. */
  function otherTabTakesItUp(at = Date.now()) {
    otherTabClaims(at)
    window.localStorage.setItem('ff-uploads', JSON.stringify({
      state: { files: [row({ status: 'uploading', ownerTab: OTHER_TAB, heartbeatAt: at })] }, version: 1,
    }))
  }

  const pick = () => new File([new Uint8Array(10)], 'clip.mp4')

  it('sends nothing when the other tab took it up while this one was looking', async () => {
    vi.mocked(api.get).mockImplementation((async () => {
      setTimeout(() => otherTabTakesItUp(), 0)
      return answer()
    }) as never)

    useUploadStore.getState().resumeUpload('row-1', pick())
    await vi.waitFor(() => expect(rowOf('row-1').status).toBe('elsewhere'), { timeout: 3_000 })

    expect(api.post).not.toHaveBeenCalledWith('/upload/presign-part', expect.anything(), expect.anything())
    expect(put).not.toHaveBeenCalled()
  })

  it('stands aside at once when the other tab\'s claim is already there', async () => {
    vi.mocked(api.get).mockResolvedValue(answer() as never)
    const at = Date.now()
    otherTabClaims(at)

    useUploadStore.getState().resumeUpload('row-1', pick())
    await vi.waitFor(() => expect(rowOf('row-1').status).toBe('elsewhere'), { timeout: 3_000 })

    expect(put).not.toHaveBeenCalled()
    expect(storedClaims()).toEqual({ [resumeClaimKey('version-1')]: { tab: OTHER_TAB, nonce: 'theirs', at } })
  })

  it('goes back to plain interrupted, for its owner, when the account changed while its claim settled and the claim was lost', async () => {
    // Another account signing in during the settle is applied as at any start:
    // the resume is its owner's to make, later. That holds whether or not this
    // tab's claim stood; Elsewhere would tell the owner someone is sending it.
    vi.mocked(api.get).mockImplementation((async (path: string) => {
      if (path === '/upload/version-1/parts') {
        setTimeout(() => {
          otherTabClaims()
          signInAs('u2')
        }, 0)
        return answer()
      }
      return new Promise(() => {})
    }) as never)

    useUploadStore.getState().resumeUpload('row-1', pick())
    await vi.waitFor(() => expect(rowOf('row-1').status).toBe('starting'))
    await vi.waitFor(() => expect(rowOf('row-1').status).not.toBe('starting'), { timeout: 3_000 })

    expect(rowOf('row-1')).toMatchObject({ status: 'interrupted', ownerId: 'u1' })
    expect(rowOf('row-1').resuming).toBeUndefined()
    expect(api.post).not.toHaveBeenCalledWith('/upload/presign-part', expect.anything(), expect.anything())
    expect(put).not.toHaveBeenCalled()
  })

  it('removes other uploads\' claims that hold nobody off any more as it writes its own, and keeps the fresh ones', async () => {
    vi.mocked(api.get).mockResolvedValue(answer() as never)
    const fresh = { tab: OTHER_TAB, nonce: 'fresh', at: Date.now() }
    window.localStorage.setItem(resumeClaimKey('version-8'), JSON.stringify(fresh))
    window.localStorage.setItem(resumeClaimKey('version-9'), JSON.stringify({ tab: OTHER_TAB, nonce: 'old', at: Date.now() - 11_000 }))

    useUploadStore.getState().resumeUpload('row-1', pick())
    await vi.waitFor(() => expect(storedClaims()[resumeClaimKey('version-1')]).toBeDefined())

    expect(storedClaims()).toEqual({
      [resumeClaimKey('version-1')]: expect.objectContaining({ tab: currentTabId() }),
      [resumeClaimKey('version-8')]: fresh,
    })
    await vi.waitFor(() => expect(api.post).toHaveBeenCalledWith('/upload/complete', expect.anything(), { pinSubject: 'u1' }), { timeout: 3_000 })
    await vi.waitFor(() => expect(storedClaims()).toEqual({ [resumeClaimKey('version-8')]: fresh }))
  })

  it('resumes when it is alone, or the only claim there is long over, and clears its own claim after', async () => {
    vi.mocked(api.get).mockResolvedValue(answer() as never)
    otherTabClaims(Date.now() - 10 * 60_000)

    useUploadStore.getState().resumeUpload('row-1', pick())
    await vi.waitFor(() => expect(api.post).toHaveBeenCalledWith('/upload/complete', expect.anything(), { pinSubject: 'u1' }), { timeout: 3_000 })

    expect(put).toHaveBeenCalledTimes(1)
    await vi.waitFor(() => expect(storedClaims()).toEqual({}))
  })
})
