/**
 * Uploading a file that is not media (Instance Settings, "Allow non-media
 * file types").
 *
 * The server stores such a file and never transcodes it: its version is ready
 * when `/upload/complete` answers, and no transcode event ever comes for it.
 * So its row must end at `complete`. Left at `processing`, it would sit at
 * "Processing" until the next poll corrected it. Media must still wait for
 * its transcode, whatever the browser called the file.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'

vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  api: { post: vi.fn(), get: vi.fn() },
}))

import { api } from '@/lib/api'
import { useUploadStore, __uploadQueueTesting } from '../upload-store'
import { installXhrFake, ok } from '@/test/xhr-fake'
import { signInAs } from '@/test/upload-session'

beforeEach(() => __uploadQueueTesting.reset())
beforeEach(() => signInAs('u1'))
beforeEach(() => {
  vi.clearAllMocks()
  useUploadStore.setState({ files: [] })
  installXhrFake(() => ok('"etag-1"'))
  vi.mocked(api.get).mockImplementation(() => new Promise(() => {}) as never)
  vi.mocked(api.post).mockImplementation((path: string) => {
    if (path === '/upload/initiate' || /^\/assets\/[^/]+\/versions$/.test(path)) {
      return Promise.resolve({
        upload_id: 'u1', s3_key: 'raw/p/a/v/original', version_id: 'v1', asset_id: 'a1',
        chunk_size_bytes: 10 * 1024 * 1024,
      }) as never
    }
    if (path === '/upload/presign-part') {
      return Promise.resolve({ presigned_url: 'https://s3.example/part-1' }) as never
    }
    return Promise.resolve({}) as never
  })
})

const file = (name: string, type = '') => new File([new Uint8Array(1024)], name, { type })
const rowOf = (id: string) => useUploadStore.getState().files.find((f) => f.id === id)!
const bodyOf = (path: string | RegExp) => {
  const call = vi.mocked(api.post).mock.calls.find(([p]) =>
    typeof path === 'string' ? p === path : path.test(p as string))
  return call?.[1] as { mime_type: string; original_filename: string } | undefined
}
const completed = () =>
  expect(api.post).toHaveBeenCalledWith('/upload/complete', expect.anything(), { pinSubject: 'u1' })

describe('uploading a file that is not media', () => {
  it('is sent as the type the drop planned, and is complete when its upload completes', async () => {
    const [id] = useUploadStore.getState().startUploads(
      [{ file: file('rushes.zip', 'application/zip'), assetName: 'rushes', mimeType: 'application/zip', folderId: null }],
      'project-1',
    )

    await vi.waitFor(completed)
    await vi.waitFor(() => expect(rowOf(id).status).toBe('complete'))

    expect(bodyOf('/upload/initiate')).toMatchObject({
      mime_type: 'application/zip', original_filename: 'rushes.zip',
    })
    expect(rowOf(id).progress).toBe(100)
  })

  it('is complete, not processing, when the browser files it under a media family', async () => {
    // image/svg+xml and a PSD's type start with "image/", and are not transcoded.
    const [id] = useUploadStore.getState().startUploads(
      [{ file: file('logo.svg', 'image/svg+xml'), assetName: 'logo', mimeType: 'image/svg+xml', folderId: null }],
      'project-1',
    )

    await vi.waitFor(completed)
    await vi.waitFor(() => expect(rowOf(id).status).toBe('complete'))
  })

  it('leaves media waiting for its transcode, even when the browser gave it no type', async () => {
    // A .mov read out of a dropped folder has type "": the drop planned its type.
    const [id] = useUploadStore.getState().startUploads(
      [{ file: file('A001.mov'), assetName: 'A001', mimeType: 'video/quicktime', folderId: null }],
      'project-1',
    )

    await vi.waitFor(completed)
    await vi.waitFor(() => expect(rowOf(id).status).toBe('processing'))
    expect(bodyOf('/upload/initiate')?.mime_type).toBe('video/quicktime')
  })
})

describe('uploading a new version', () => {
  it('sends a file the browser has no type for as application/octet-stream', async () => {
    // An empty type is refused outright; the server decides from a real one
    // whether the asset takes the file.
    const id = useUploadStore.getState().startVersionUpload(file('grade.cube'), 'a1', 'grade', 'project-1')!

    await vi.waitFor(completed)
    await vi.waitFor(() => expect(rowOf(id).status).toBe('complete'))
    expect(bodyOf(/^\/assets\/a1\/versions$/)?.mime_type).toBe('application/octet-stream')
  })

  it('sends a file that is not media as the browser named it', async () => {
    useUploadStore.getState().startVersionUpload(file('brief.pdf', 'application/pdf'), 'a1', 'brief', 'project-1')

    await vi.waitFor(completed)
    expect(bodyOf(/^\/assets\/a1\/versions$/)?.mime_type).toBe('application/pdf')
  })

  it('sends media as the type its name stands for when the browser gave none', async () => {
    const id = useUploadStore.getState().startVersionUpload(file('A001.MOV'), 'a1', 'A001', 'project-1')!

    await vi.waitFor(completed)
    await vi.waitFor(() => expect(rowOf(id).status).toBe('processing'))
    expect(bodyOf(/^\/assets\/a1\/versions$/)?.mime_type).toBe('video/quicktime')
  })
})
