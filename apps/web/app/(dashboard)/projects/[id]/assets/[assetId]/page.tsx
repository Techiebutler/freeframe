'use client'

import { use, useState, useEffect, useRef, useCallback, useMemo } from 'react'
import { useRouter, usePathname, useSearchParams } from 'next/navigation'
import useSWR, { mutate as globalMutate } from 'swr'
import { ReviewProvider, useReview } from '@/components/review/review-provider'
import { VideoPlayer } from '@/components/review/video-player'
import { AudioPlayer } from '@/components/review/audio-player'
import { MobileCommentSheet, PEEK_PX, type SheetState } from '@/components/review/mobile-comment-sheet'
import { useMediaQuery } from '@/hooks/use-media-query'
import { useLandscapeLayout } from '@/hooks/use-landscape-layout'
import { useMediaTransport } from '@/hooks/use-media-transport'
import { ImageViewer } from '@/components/review/image-viewer'
import { AnnotationCanvas } from '@/components/review/annotation-canvas'
import { AnnotationOverlay } from '@/components/review/annotation-overlay'
import { CommentPanel } from '@/components/review/comment-panel'
import { CommentInput } from '@/components/review/comment-input'
import { VersionSwitcher } from '@/components/review/version-switcher'
import { VERDICT_ROW_CLASS, VerdictControls } from '@/components/review/verdict-controls'
import { ShareDialog } from '@/components/review/share-dialog'
import { ThumbnailMenu, withThumbnailChoice } from '@/components/review/thumbnail-menu'
import { videoPoster, type PosterAfterChange } from '@/lib/video-poster'
import { CompareOverlay } from '@/components/review/compare/compare-overlay'
import { useReviewStore } from '@/stores/review-store'
import { useAuthStore } from '@/stores/auth-store'
import { useComments } from '@/hooks/use-comments'
import { useSSE } from '@/hooks/use-sse'
import { api } from '@/lib/api'
import { isInDialogOrMenu } from '@/lib/key-target'
import { projectFolderHref } from '@/lib/project-links'
import { effectiveProjectRole } from '@/lib/project-role'
import { useUploadStore, visibleFiles } from '@/stores/upload-store'
import { useToast } from '@/components/shared/toast'
import { useBreadcrumbStore } from '@/stores/breadcrumb-store'
import { useViewStore } from '@/stores/view-store'
import { sortAssets } from '@/lib/sort-assets'
import { canCompare } from '@/lib/compare-time'
import { verdictsKey } from '@/lib/verdicts'
import {
  ArrowLeft,
  ChevronLeft,
  ChevronRight,
  Info,
  Loader2,
  Columns2,
  Upload,
  GitCompareArrows,
} from 'lucide-react'
import Link from 'next/link'
import { cn, formatTimecode } from '@/lib/utils'
import { PoweredByBadge } from '@/components/shared/powered-by-badge'
import { FileViewer } from '@/components/review/file-viewer'
import { downloadAsset } from '@/lib/asset-download'
import { assetTypeLabel, assetDisplayName, nameWithExtension } from '@/lib/file-kinds'
import { usePageTitle } from '@/hooks/use-page-title'
import type { Project, AssetResponse, ProjectMember, FolderTreeNode, ProjectRole } from '@/types'

const acceptByType: Record<string, string> = {
  video: 'video/*',
  audio: 'audio/*',
  image: 'image/*',
  image_carousel: 'image/*',
}

function ReviewScreenInner({ projectId }: { projectId: string }) {
  const router = useRouter()
  const pathname = usePathname()
  const searchParams = useSearchParams()
  const { asset, versions, isLoading, refetchComments, refetchVersions, togglePlayback } = useReview()
  const { currentVersion, isDrawingMode, focusedCommentId, playheadTime, seekTo, setFocusedCommentId, setActiveAnnotation, setCurrentVersion } = useReviewStore()
  // The thumbnail the menu last set or reset, by version: see videoPoster.
  const [posterAfterChange, setPosterAfterChange] = useState<PosterAfterChange | null>(null)
  const { user, isSuperAdmin } = useAuthStore()
  const startVersionUpload = useUploadStore((s) => s.startVersionUpload)
  const toast = useToast()
  const versionFileInputRef = useRef<HTMLInputElement>(null)
  const setExtraCrumbs = useBreadcrumbStore((s) => s.setExtraCrumbs)
  const setLabel = useBreadcrumbStore((s) => s.setLabel)
  usePageTitle(asset?.name ?? null)
  const [annotationData, setAnnotationData] = useState<Record<string, unknown> | null>(null)
  const [activeTab, setActiveTab] = useState<'comments' | 'fields'>('comments')
  // Open on a desktop-width viewport, closed on a phone. A 360px sidebar on a
  // 390px screen left roughly 30px for the video (#331). The share screen has
  // always done this; the project page never did.
  const [sidebarOpen, setSidebarOpen] = useState(
    () => typeof window === 'undefined' || window.matchMedia('(min-width: 768px)').matches,
  )

  // Below `md` the comment panel becomes a bottom sheet so the video stays in
  // view while reading or writing. A landscape phone keeps the side-by-side
  // column instead (#338): there the room is horizontal, and a sheet would eat
  // the little height there is.
  const isWide = useMediaQuery('(min-width: 768px)')
  const isLandscape = useLandscapeLayout()
  const useSheet = !isWide && !isLandscape
  // Where the verdict controls go. The top bar is the first thing to run out of
  // room (see the credit's comment below): at 744px it was already full, and
  // the indicator with three icon buttons is about 150px more. So from `lg` up
  // they join the version switcher there, and below it they get a bar of their
  // own under it, which takes its height from the review area.
  const verdictsInTopBar = useMediaQuery('(min-width: 1024px)')
  const showsVerdictRow = !verdictsInTopBar && Boolean(asset) && Boolean(currentVersion)
  const [sheetState, setSheetState] = useState<SheetState>('peek')
  const [sheetHeight, setSheetHeight] = useState(PEEK_PX)
  const { isPlaying, togglePlay, mediaRootRef } = useMediaTransport({ toggleVideo: togglePlayback })
  const reviewRootRef = useRef<HTMLDivElement>(null)

  // MUST be stable: MobileCommentSheet lists it as an effect dependency, so an
  // unstable reference would re-fire it on every render.
  const handleSheetHeight = useCallback((px: number) => setSheetHeight(px), [])

  // Drawing collapses the sheet to `compose`, which drops the comment list and
  // leaves only the composer and the drawing toolbar. Someone marking up a
  // frame is not reading older comments, and on a wide source the media is
  // short enough that the list was taking room the drawing surface needed.
  // Restored to `peek` on the way out rather than to whatever it was, so the
  // media is never left half covered by a sheet the user did not reopen.
  useEffect(() => {
    if (!useSheet) return
    setSheetState(isDrawingMode ? 'compose' : 'peek')
  }, [isDrawingMode, useSheet])

  // The sheet OVERLAYS the media, so the media has to fit in what is left above
  // it or the picture gets cropped: the stage is sized from the media's own
  // ratio (#344) and therefore has no slack to slide within, which is what made
  // the earlier translate-based version clip the top of the frame while the
  // sheet covered the bottom.
  //
  // Capping instead of shifting means the whole frame stays visible at every
  // sheet state and the picture scales rather than moves. 60px is the control
  // stack below it (12px progress wrapper + 48px transport row).
  useEffect(() => {
    const root = reviewRootRef.current
    if (!root) return
    if (!useSheet) {
      root.style.removeProperty('--ff-stage-max')
      return
    }
    const available = root.clientHeight - sheetHeight - 60
    root.style.setProperty('--ff-stage-max', `${Math.max(80, available)}px`)
    // The verdict row changes `root.clientHeight`, and it can arrive after the
    // layout (it waits on the current version), so it is measured again.
  }, [useSheet, sheetHeight, showsVerdictRow])


  const deepLinkApplied = useRef(false)

  // Fetch folder tree to build the folder path for the breadcrumb
  const { data: folderTree } = useSWR<FolderTreeNode[]>(
    asset ? `/projects/${projectId}/folder-tree` : null,
    () => api.get<FolderTreeNode[]>(`/projects/${projectId}/folder-tree`),
  )

  // Set extra crumbs = [folder path..., asset name]
  // Don't register asset UUID as a label — use extraCrumbs for correct ordering
  useEffect(() => {
    if (!asset?.name) return

    function findPath(
      nodes: FolderTreeNode[],
      targetId: string,
      trail: { id: string; name: string }[],
    ): { id: string; name: string }[] | null {
      for (const node of nodes) {
        const next = [...trail, { id: node.id, name: node.name }]
        if (node.id === targetId) return next
        const found = findPath(node.children, targetId, next)
        if (found) return found
      }
      return null
    }

    const folderPath = asset.folder_id && folderTree
      ? (findPath(folderTree, asset.folder_id, []) ?? [])
      : []

    setExtraCrumbs([
      ...folderPath.map((f) => ({ label: f.name, href: projectFolderHref(projectId, f.id) })),
      { label: assetDisplayName(asset) }, // asset name — no href (current page)
    ])
  }, [asset?.id, asset?.name, asset?.folder_id, folderTree, setExtraCrumbs])

  // Fetch project info for breadcrumb + register project name as label
  const { data: project } = useSWR<Project>(
    `/projects/${projectId}`,
    () => api.get<Project>(`/projects/${projectId}`),
  )
  useEffect(() => {
    if (project?.name) setLabel(projectId, project.name)
  }, [project?.name, projectId, setLabel])

  // Role-based permissions
  const { data: members } = useSWR<ProjectMember[]>(
    `/projects/${projectId}/members`,
    () => api.get<ProjectMember[]>(`/projects/${projectId}/members`),
  )
  const currentMember = members?.find((m) => m.user_id === user?.id)
  const currentRole = effectiveProjectRole(currentMember?.role, isSuperAdmin) ?? 'viewer'
  const canComment = currentRole !== 'viewer'
  // delete_comment lets a project owner remove anyone's comment.
  const canModerate = currentRole === 'owner'
  // Deleting a version needs the role deleting the asset does.
  const canDeleteVersion = currentRole === 'owner' || currentRole === 'editor'

  // Prev/next walks the asset's own folder in the order the project view shows
  // it, not the whole project. Same key as the project page, so the list is
  // usually already cached.
  const { data: folderAssets } = useSWR<AssetResponse[]>(
    asset ? `/projects/${projectId}/assets?folder_id=${asset.folder_id ?? 'root'}` : null,
    (key: string) => api.get<AssetResponse[]>(key),
  )
  const sortKey = useViewStore((s) => s.sortKey)
  const sortDirection = useViewStore((s) => s.sortDirection)
  const navAssets = useMemo(
    () => (folderAssets ? sortAssets(folderAssets, sortKey, sortDirection) : undefined),
    [folderAssets, sortKey, sortDirection],
  )

  const {
    comments,
    createComment,
    resolveComment,
    deleteComment,
    addReaction,
    removeReaction,
  } = useComments(asset?.id || '', currentVersion?.id || '')

  // Keep the version list live: when a new version transcodes, revalidate so it
  // appears/updates in the switcher without a hard refresh (#118). The review
  // provider's versions are plain state, not SWR, so nothing else refetches them.
  const refetchIfThisAsset = (eventAssetId: string) => {
    if (eventAssetId === asset?.id) refetchVersions()
  }
  const { isConnected } = useSSE(asset?.project_id, {
    onTranscodeProgress: (d) => refetchIfThisAsset(d.asset_id),
    onTranscodeComplete: (d) => refetchIfThisAsset(d.asset_id),
    onTranscodeFailed: (d) => refetchIfThisAsset(d.asset_id),
    // The event is project-wide, and only this asset's verdicts are on screen.
    onApprovalUpdated: (d) => {
      if (d.asset_id === asset?.id) void globalMutate(verdictsKey(d.asset_id, d.version_id))
    },
  })

  // Events sent while the stream was down are not sent again, so a transcode that
  // finished in between is only found by asking. The first connect asks too, for
  // what happened between loading the page and listening.
  useEffect(() => {
    if (isConnected) refetchVersions()
  }, [isConnected, refetchVersions])

  // Transcode events are not the only thing that changes this list. Discarding
  // an upload deletes its version and produces no event at all, so the switcher
  // went on offering a version that was gone -- still labelled "Uploading",
  // which was the one thing it certainly was not.
  //
  // The store says when it has changed versions behind the panel -- a discard,
  // or a cancel, which is sent as one -- and says it after the server has
  // answered, since refetching earlier would race the request that does the
  // deleting and fetch the version back.
  const versionsRevision = useUploadStore((s) => s.versionsRevision)
  const lastVersionsRevision = useRef(versionsRevision)
  // Not gated on `asset` having loaded. The ref moves either way, so a bump
  // arriving while `GET /assets/{id}` was in flight used to be dropped for good,
  // and `refetchVersions` needs only the route's `assetId`.
  useEffect(() => {
    if (lastVersionsRevision.current === versionsRevision) return
    lastVersionsRevision.current = versionsRevision
    refetchVersions()
  }, [versionsRevision, refetchVersions])

  // A New Version file waits for its turn behind the other uploads. Until its
  // initiate has answered there is no version to show, so the page says what
  // is going on instead of looking as if nothing was picked. The same counter
  // as above is bumped when the version exists, which is when the list is
  // refetched: no guess at how long the wait is.
  //
  // Only this asset's own version rows: a queued new asset has no `assetId`.
  //
  // The row the queue is holding on (the probe) says why instead, as it does in
  // the panel: "waiting for other uploads" is not true of it. A string, so the
  // selector is stable between renders.
  const assetIdForQueue = asset?.id
  const versionQueueLine = useUploadStore((s) => {
    if (assetIdForQueue === undefined) return ''
    const queued = visibleFiles(s).filter((f) => f.status === 'queued' && f.assetId === assetIdForQueue)
    if (queued.length === 0) return ''
    const reason = queued.find((f) => f.holdReason)?.holdReason
    if (reason === 'connection') return 'Waiting for connection'
    if (reason === 'storage') return 'Waiting for storage'
    return 'New version queued, waiting for other uploads'
  })

  // Deep-link to a specific comment from notification (?commentId=...)
  // Runs once after comments are loaded — seeks to timecode, focuses comment, shows annotation
  useEffect(() => {
    const commentId = searchParams.get('commentId')
    if (!commentId || deepLinkApplied.current || comments.length === 0) return
    const target = comments.find((c: any) => c.id === commentId)
    if (!target) return
    deepLinkApplied.current = true
    setFocusedCommentId(commentId)
    setActiveTab('comments')
    if ((target as any).timecode_start !== null && (target as any).timecode_start !== undefined) {
      seekTo((target as any).timecode_start, true)
    }
    if ((target as any).annotation?.drawing_data) {
      setActiveAnnotation((target as any).annotation.drawing_data)
    }
  }, [comments, searchParams, seekTo, setFocusedCommentId, setActiveAnnotation])

  // Version-compare overlay: driven entirely by the ?compare= URL param so it
  // survives refresh/deep-link (?right= names the right pane, see ReviewPage).
  // closeCompare strips all the compare params.
  const compareOpen = Boolean(searchParams.get('compare'))
  const closeCompare = useCallback(() => {
    const p = new URLSearchParams(searchParams.toString())
    p.delete('compare'); p.delete('right'); p.delete('mode'); p.delete('offA'); p.delete('offB'); p.delete('offFor')
    router.replace(`${pathname}?${p.toString()}`, { scroll: false })
  }, [router, pathname, searchParams])

  // Asset navigation
  const currentIndex = navAssets?.findIndex((a) => a.id === asset?.id) ?? -1
  const totalAssets = navAssets?.length ?? 0
  const prevAsset = currentIndex > 0 ? navAssets?.[currentIndex - 1] : null
  const nextAsset = currentIndex < totalAssets - 1 ? navAssets?.[currentIndex + 1] : null

  const navigateAsset = (assetId: string) => {
    router.push(`/projects/${projectId}/assets/${assetId}`)
  }

  // Keyboard navigation for prev/next asset
  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if (searchParams.get('compare')) return
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement) return
      // An open menu or dialog uses the arrows itself (the version switcher's
      // ⋯ opens and closes on Right and Left); leaving the asset under it
      // took the menu, and the keyboard focus, with it.
      if (isInDialogOrMenu(e.target)) return
      if (e.key === 'ArrowLeft' && prevAsset) {
        e.preventDefault()
        navigateAsset(prevAsset.id)
      }
      if (e.key === 'ArrowRight' && nextAsset) {
        e.preventDefault()
        navigateAsset(nextAsset.id)
      }
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [prevAsset, nextAsset, searchParams])

  if (isLoading || !asset) {
    return (
      <div className="flex h-full items-center justify-center">
        <div className="flex flex-col items-center gap-3">
          <div className="h-8 w-8 animate-spin rounded-full border-2 border-accent border-t-transparent" />
          <span className="text-xs text-text-tertiary">Loading asset...</span>
        </div>
      </div>
    )
  }

  // The team's verdicts on the version shown. The top bar already holds the
  // version switcher, Compare, New Version, Share and the sidebar toggle, and
  // is clipped by the root's `overflow-hidden` rather than scrolled, so where it
  // has no room the controls get a row of their own instead of one more thing
  // for it to push off the edge.
  const verdictControls = currentVersion ? (
    <VerdictControls
      assetId={asset.id}
      versionId={currentVersion.id}
      // effectiveProjectRole types its answer as a plain string; it is always
      // 'owner' or the member's own ProjectRole.
      role={currentRole as ProjectRole}
      variant={verdictsInTopBar ? 'toolbar' : 'row'}
    />
  ) : null

  const handleSubmitComment = async (
    body: string,
    timecodeStart?: number,
    timecodeEnd?: number,
    annotation?: Record<string, unknown>,
    parentId?: string,
    visibility?: string,
    mentionUserIds?: string[],
  ) => {
    await createComment(
      body,
      timecodeStart,
      timecodeEnd,
      annotation || annotationData || undefined,
      parentId,
      visibility,
      mentionUserIds,
    )
    setAnnotationData(null)
    refetchComments()
  }

  const handleSubmitReply = async (parentId: string, body: string) => {
    await createComment(body, undefined, undefined, undefined, parentId)
    refetchComments()
  }

  const versionReady = currentVersion?.processing_status === 'ready'
  const versionProcessing =
    currentVersion?.processing_status === 'processing' ||
    currentVersion?.processing_status === 'uploading'

  const renderMediaViewer = () => {
    if (!currentVersion || !versionReady) {
      return (
        <div className="flex-1 flex items-center justify-center">
          <div className="flex flex-col items-center gap-4 text-center px-6">
            {versionProcessing ? (
              <>
                <div className="h-12 w-12 rounded-full bg-accent/10 flex items-center justify-center">
                  <Loader2 className="h-6 w-6 animate-spin text-accent" />
                </div>
                <div>
                  <p className="text-sm font-medium text-text-primary">Processing asset</p>
                  <p className="text-xs text-text-tertiary mt-1">
                    This may take a few minutes depending on file size.
                  </p>
                </div>
              </>
            ) : currentVersion?.processing_status === 'failed' ? (
              <>
                <div className="h-12 w-12 rounded-full bg-status-error/10 flex items-center justify-center">
                  <Info className="h-6 w-6 text-status-error" />
                </div>
                <div>
                  <p className="text-sm font-medium text-text-primary">Processing failed</p>
                  <p className="text-xs text-text-tertiary mt-1">
                    Try uploading a new version of this asset.
                  </p>
                </div>
              </>
            ) : (
              <>
                <div className="h-12 w-12 rounded-full bg-bg-tertiary flex items-center justify-center">
                  <Info className="h-6 w-6 text-text-tertiary" />
                </div>
                <div>
                  <p className="text-sm font-medium text-text-primary">Version not ready</p>
                  <p className="text-xs text-text-tertiary mt-1">
                    This version is still being prepared.
                  </p>
                </div>
              </>
            )}
          </div>
        </div>
      )
    }

    switch (asset.asset_type) {
      case 'video':
        return (
          <VideoPlayer
            assetId={asset.id}
            comments={comments}
            className="flex-1 min-h-0"
            poster={videoPoster(currentVersion, asset.thumbnail_url, posterAfterChange)}
            transportExtra={
              // A chosen thumbnail (#703), in the transport bar beside the
              // playhead "Use current frame" reads. Editors and owners, the
              // people who can rename the asset, on a version that is ready.
              canDeleteVersion && currentVersion && versionReady
                ? ({ compact }) => (
                    <ThumbnailMenu
                      compact={compact}
                      assetId={asset.id}
                      versionId={currentVersion.id}
                      currentTime={playheadTime}
                      hasCustom={currentVersion.files?.[0]?.has_custom_thumbnail === true}
                      onChanged={(result) => {
                        // refetchVersions() refreshes the list but not the
                        // version on screen, which the reset entry reads.
                        const shown = useReviewStore.getState().currentVersion
                        if (shown?.id === currentVersion.id) {
                          setCurrentVersion(withThumbnailChoice(shown, result.custom))
                        }
                        setPosterAfterChange({ versionId: currentVersion.id, url: result.thumbnail_url })
                        refetchVersions()
                        // The grid's thumbnails come from the folder listing.
                        void globalMutate(
                          (key) => typeof key === 'string' && key.startsWith(`/projects/${projectId}/assets`),
                        )
                      }}
                    />
                  )
                : undefined
            }
            overlay={
              <>
                <AnnotationOverlay key={focusedCommentId ?? 'none'} />
                {isDrawingMode && (
                  <AnnotationCanvas
                    onSave={(data) => setAnnotationData(data)}
                  />
                )}
              </>
            }
          />
        )
      case 'audio':
        return (
          <AudioPlayer
            asset={asset}
            version={currentVersion}
            comments={comments}
            className="flex-1"
          />
        )
      case 'image':
      case 'image_carousel':
        return (
          <div className="relative flex-1 flex items-center justify-center p-4 overflow-hidden">
            <ImageViewer
              asset={asset}
              version={currentVersion as any}
              annotationCanvas={
                <>
                  <AnnotationOverlay key={focusedCommentId ?? 'none'} />
                  {isDrawingMode && (
                    <AnnotationCanvas
                      onSave={(data) => setAnnotationData(data)}
                    />
                  )}
                </>
              }
            />
          </div>
        )
      case 'file': {
        // Nothing to play or draw on: the file is shown by its kind and name,
        // and downloaded. The version on screen is the one downloaded.
        const file = (currentVersion as { files?: Array<{ original_filename?: string; mime_type?: string; file_size_bytes?: number }> }).files?.[0]
        return (
          <FileViewer
            name={nameWithExtension(asset.name, file?.original_filename)}
            fileName={file?.original_filename}
            mimeType={file?.mime_type}
            sizeBytes={file?.file_size_bytes}
            onDownload={() =>
              downloadAsset(asset.id, undefined, false, currentVersion.id).catch(() => {
                toast.error('Download failed')
              })
            }
          />
        )
      }
      default:
        return null
    }
  }

  // The comment panel's pieces are defined once and rendered by either the
  // desktop sidebar or the mobile sheet, so the two surfaces cannot drift.
  const panelTabs = (
    <>
      {/* Tabs (Frame.io pill style) */}
      <div className="px-4 pt-3 pb-2 shrink-0">
        <div className="flex items-center bg-bg-tertiary rounded-lg p-0.5">
          <button
            onClick={() => setActiveTab('comments')}
            className={cn(
              'flex-1 py-1.5 text-[13px] font-medium rounded-md transition-all',
              activeTab === 'comments'
                ? 'bg-bg-hover text-text-primary shadow-sm'
                : 'text-text-tertiary hover:text-text-secondary',
            )}
          >
            Comments
          </button>
          <button
            onClick={() => setActiveTab('fields')}
            className={cn(
              'flex-1 py-1.5 text-[13px] font-medium rounded-md transition-all',
              activeTab === 'fields'
                ? 'bg-bg-hover text-text-primary shadow-sm'
                : 'text-text-tertiary hover:text-text-secondary',
            )}
          >
            Fields
          </button>
        </div>
      </div>
    </>
  )

  const commentPanelNode = (
    <CommentPanel
      comments={comments as any}
      currentUserId={user?.id}
      canModerate={canModerate}
      onResolve={resolveComment}
      onDelete={deleteComment}
      onAddReaction={addReaction}
      onRemoveReaction={removeReaction}
      onReply={() => {}}
      onSubmitReply={handleSubmitReply}
    />
  )

  const commentInputNode = canComment ? (
    <CommentInput
      assetId={asset.id}
      projectId={asset.project_id}
      assetType={asset.asset_type}
      onSubmit={handleSubmitComment}
      annotationData={annotationData}
    />
  ) : null

  const fieldsBody = (
    <div className="flex-1 overflow-y-auto p-4 space-y-4">
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <span className="text-xs text-text-tertiary">Name</span>
          <span className="text-xs text-text-primary font-medium truncate ml-4">{assetDisplayName(asset)}</span>
        </div>
        <div className="flex items-center justify-between">
          <span className="text-xs text-text-tertiary">Type</span>
          <span className="text-xs text-text-primary">{assetTypeLabel(asset)}</span>
        </div>
        {currentVersion && (
          <div className="flex items-center justify-between">
            <span className="text-xs text-text-tertiary">Version</span>
            <span className="text-xs text-text-primary">v{currentVersion.version_number}</span>
          </div>
        )}
        {currentVersion && (
          <div className="flex items-center justify-between">
            <span className="text-xs text-text-tertiary">Processing</span>
            <span className={cn(
              'text-xs capitalize',
              currentVersion.processing_status === 'ready' && 'text-status-success',
              currentVersion.processing_status === 'processing' && 'text-status-warning',
              currentVersion.processing_status === 'failed' && 'text-status-error',
              currentVersion.processing_status === 'uploading' && 'text-text-tertiary',
            )}>
              {currentVersion.processing_status}
            </span>
          </div>
        )}
      </div>
    </div>
  )


  return (
    <div className="absolute inset-0 flex flex-col overflow-hidden">
      {/* ─── Top bar (Frame.io style) ──────────────────────────────────── */}
      <div className="flex items-center justify-between border-b border-border px-3 h-12 bg-bg-secondary shrink-0">
        {/* Left: back + breadcrumb. The name is the first thing the bar gives
            up; `min-w-7` keeps the back arrow, which at zero width spilled out
            into the centre group and had the navigator drawn over it. */}
        <div className="flex items-center gap-1 min-w-7 flex-1">
          {/* Back to the folder the asset is in, as a share link's back arrow
              does; it used to go to the project root from anywhere. */}
          <Link
            href={projectFolderHref(asset.project_id, asset.folder_id)}
            aria-label={asset.folder_id ? 'Back to folder' : 'Back to project'}
            title={asset.folder_id ? 'Back to folder' : 'Back to project'}
            className="flex items-center justify-center h-7 w-7 rounded-md text-text-secondary hover:text-text-primary hover:bg-bg-hover transition-colors shrink-0"
          >
            <ArrowLeft className="h-4 w-4" />
          </Link>

          {/* Asset name only. Truncated, so it needs a title: this is the only
              place the full name is shown, and it is the first thing the bar
              gives up when the window is narrow. */}
          <span
            className="text-[13px] text-text-primary font-medium truncate"
            title={assetDisplayName(asset)}
          >
            {assetDisplayName(asset)}
          </span>
        </div>

        {/* Center: asset navigation, then the credit.

            One group, not two things each centred on its own. The credit used
            to be absolutely positioned at the middle of the bar, and the
            navigator lands there too -- the blocks either side of it are both
            flex-1 -- so on any asset with a neighbour "Powered by FreeFrame"
            was drawn straight across "5 of 7", and won the hit test on the
            chevron. What is centred now is the group: with a neighbour the
            navigator therefore sits a little left of the bar's centre line,
            which is the cost of the two not overlapping. With no neighbour the
            navigator is not rendered and the credit is centred alone, exactly
            as before.

            The block on the right does not shrink, and anything that leaves
            the bar past its right edge is clipped by the page root's
            `overflow-hidden`, where no scroll reaches it -- the sidebar toggle
            first. So once the asset name is down to nothing, the credit is
            what gives way: this group can shrink (`min-w-0`, no `shrink-0`),
            the navigator inside it cannot, and the credit truncates its text.
            Gating the credit on viewport width alone did not cover it: the bar
            is also 168px narrower with the rail expanded, and a raised browser
            text size grows every rem while the `lg` media query stays put. At
            1024px, rail expanded, Compare and the navigator showing, 57px of
            name was all that was left, and at a 20px text size the toggle was
            off-screen.

            The credit is still `hidden` below `lg`, where the room it would
            take is room the controls need at every width. Out of flow there,
            the thresholds are the ones this page had before the credit joined
            the bar at all. */}
        <div className="flex items-center gap-3 min-w-0">
          {totalAssets > 1 && (
            <div className="flex items-center gap-1 shrink-0">
              <button
                onClick={() => prevAsset && navigateAsset(prevAsset.id)}
                disabled={!prevAsset}
                className="flex items-center justify-center h-7 w-7 rounded-md text-text-secondary hover:text-text-primary hover:bg-bg-hover transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
                title="Previous asset (←)"
              >
                <ChevronLeft className="h-4 w-4" />
              </button>
              <span className="text-xs text-text-secondary tabular-nums px-1">
                {currentIndex + 1} of {totalAssets}
              </span>
              <button
                onClick={() => nextAsset && navigateAsset(nextAsset.id)}
                disabled={!nextAsset}
                className="flex items-center justify-center h-7 w-7 rounded-md text-text-secondary hover:text-text-primary hover:bg-bg-hover transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
                title="Next asset (→)"
              >
                <ChevronRight className="h-4 w-4" />
              </button>
            </div>
          )}
          <PoweredByBadge showIcon className="hidden lg:inline-flex min-w-0 [&>span]:truncate" />
        </div>

        {/* Right: version, share, sidebar toggle */}
        <div className="flex items-center gap-2 shrink-0 flex-1 justify-end">
          {/* Hidden file input for new version upload */}
          <input
            ref={versionFileInputRef}
            type="file"
            className="hidden"
            accept={acceptByType[asset.asset_type] ?? '*/*'}
            onChange={async (e) => {
              const file = e.target.files?.[0]
              if (!file || !asset) return
              // No row without a session: the upload would belong to nobody.
              if (startVersionUpload(file, asset.id, asset.name, asset.project_id, project?.name) === null) {
                toast.error('Sign in to upload')
              }
              e.target.value = ''
              // The new version (it starts as "uploading") is fetched when the
              // upload store says it exists, through `versionsRevision`; SSE
              // transcode events then drive it through processing → ready (#118).
            }}
          />
          <VersionSwitcher
            versions={versions}
            canDelete={canDeleteVersion}
            // Every role, as Download on the project page: whoever can open the
            // asset may download it, and the server decides about originals.
            canDownload
            onVersionsChanged={() => {
              // Deleting, restoring or setting the current version produces no
              // event, so nothing else refetches.
              refetchVersions()
              refetchComments()
            }}
            onCurrentVersionSet={(version) => {
              toast.info(`v${version.version_number} is now the current version`)
            }}
            onShownVersionDeleted={(deleted, now) => {
              toast.info(now
                ? `v${deleted.version_number} deleted — now showing v${now.version_number}`
                : `v${deleted.version_number} deleted`)
            }}
          />
          {verdictsInTopBar && verdictControls}
          {asset && canCompare(asset.asset_type, versions) && (
            <button
              onClick={() => {
                const readyVersions = versions
                  .filter((v) => v.processing_status === 'ready')
                  .sort((a, b) => a.version_number - b.version_number)
                const cur = currentVersion ?? readyVersions[readyVersions.length - 1]
                const prev = [...readyVersions].reverse().find((v) => v.version_number < cur.version_number)
                  ?? readyVersions.find((v) => v.id !== cur.id)
                if (!prev) return
                const p = new URLSearchParams(searchParams.toString())
                p.set('compare', prev.id)
                p.set('right', cur.id)
                router.replace(`${pathname}?${p.toString()}`, { scroll: false })
              }}
              className="inline-flex items-center gap-1.5 rounded-md px-2.5 h-8 text-xs font-medium border border-border text-text-secondary hover:text-text-primary hover:bg-bg-hover transition-colors"
              title="Compare versions"
            >
              <GitCompareArrows className="h-3.5 w-3.5" />
              Compare
            </button>
          )}
          <button
            onClick={() => versionFileInputRef.current?.click()}
            className="inline-flex items-center gap-1.5 rounded-md px-2.5 h-8 text-xs font-medium border border-border text-text-secondary hover:text-text-primary hover:bg-bg-hover transition-colors"
            title="Upload new version"
          >
            <Upload className="h-3.5 w-3.5" />
            New Version
          </button>
          <ShareDialog assetId={asset.id} assetName={asset.name} projectId={projectId} asset={asset} />
          <button
            // When the sheet is the comment surface, this button drives the
            // sheet. Toggling `sidebarOpen` there would do nothing visible,
            // since the sidebar is suppressed and the sheet never reads it.
            onClick={() =>
              useSheet ? setSheetState((st) => (st === 'peek' ? 'half' : 'peek')) : setSidebarOpen((p) => !p)
            }
            className={cn(
              'flex items-center justify-center h-8 w-8 rounded-md transition-colors',
              sidebarOpen
                ? 'bg-bg-hover text-text-primary'
                : 'text-text-tertiary hover:text-text-primary hover:bg-bg-hover',
            )}
            title="Toggle sidebar"
          >
            <Columns2 className="h-4 w-4" />
          </button>
        </div>
      </div>

      {/* ─── Verdicts on a phone: a row of its own, a fixed height whatever the
          role or the data, so nothing in it can move the media. ──────────── */}
      {showsVerdictRow && (
        <div
          data-testid="verdict-row"
          className={VERDICT_ROW_CLASS}
        >
          {verdictControls}
        </div>
      )}

      {/* ─── Main content: viewer + sidebar ────────────────────────────── */}
      {compareOpen && asset && currentVersion && canCompare(asset.asset_type, versions) ? (
        <CompareOverlay asset={asset} versions={versions} rightVersion={currentVersion} onClose={closeCompare} canComment={canComment} canModerate={canModerate} />
      ) : (
      <>
      {/* pb-14 (3.5rem = PEEK_PX) reserves the sheet's peek band so the
          player's transport row stays on screen and tappable underneath it.
          Without it the media column runs to the bottom and the sheet, which
          is opaque and present in every state, sits on those controls. */}
      <div
        ref={reviewRootRef}
        className={cn("relative flex flex-1 overflow-hidden min-h-0", useSheet && "pb-14")}
      >
        {/* Left: viewer column */}
        <div
          ref={mediaRootRef}
          className="flex-1 flex flex-col bg-bg-primary overflow-hidden min-w-0"
        >
          {/* What a New Version is waiting for, over the media and not over the
              comments beside it. A zero-height anchor rather than a row or a
              `relative` column: a line that took room would change the stage's
              size cap (`--ff-stage-max`, measured once per layout, not when
              something appears), and positioning the column would move the
              containing block of everything absolute inside the viewer.

              The region is always mounted and only its text changes. One
              created together with its text is not reliably announced. */}
          <div className="relative z-10 h-0 shrink-0">
            <div
              role="status"
              className="pointer-events-none absolute inset-x-0 top-2 flex justify-center px-3"
            >
              {versionQueueLine ? (
                <span className="rounded-md border border-border bg-bg-secondary/95 px-3 py-1.5 text-xs text-text-secondary shadow-lg">
                  {versionQueueLine}
                </span>
              ) : null}
            </div>
          </div>
          {/* Media viewer */}
          {renderMediaViewer()}
        </div>

        {/* Right: comments sidebar. Above `md`, and on a landscape phone where
            the spare room is horizontal, this stays a column beside the media.
            Below that the same nodes go into MobileCommentSheet instead, so the
            panel keeps the video in view rather than covering it. */}
        {sidebarOpen && !useSheet && (
          <div className="w-full md:w-[360px] absolute inset-y-0 right-0 z-20 md:static md:inset-auto max-md:landscape:static max-md:landscape:inset-auto max-md:landscape:w-[45%] max-md:landscape:max-w-[360px] flex flex-col border-l-0 md:border-l max-md:landscape:border-l border-border bg-bg-secondary shrink-0 animate-in slide-in-from-right-2 duration-150">
            {panelTabs}
            <div className="flex-1 flex flex-col min-h-0 overflow-hidden">
              {activeTab === 'comments' ? (
                <>
                  {commentPanelNode}
                  {commentInputNode}
                </>
              ) : (
                fieldsBody
              )}
            </div>
          </div>
        )}
      </div>

      {useSheet && (
        <MobileCommentSheet
          state={sheetState}
          onStateChange={setSheetState}
          onHeightChange={handleSheetHeight}
          commentCount={comments.length}
          isPlaying={isPlaying}
          onTogglePlay={togglePlay}
          // Empty string for anything without a timeline: it suppresses the
          // sheet's mini transport rather than leaving a dead play button.
          currentTime={
            asset.asset_type === 'video' || asset.asset_type === 'audio'
              ? formatTimecode(playheadTime ?? 0)
              : ''
          }
          lockedToCompose={isDrawingMode}
          composer={activeTab === 'comments' ? commentInputNode : undefined}
        >
          {panelTabs}
          {activeTab === 'comments' ? commentPanelNode : fieldsBody}
        </MobileCommentSheet>
      )}
      </>
      )}
    </div>
  )
}

export default function ReviewPage({
  params,
}: {
  params: Promise<{ id: string; assetId: string }>
}) {
  const { id: projectId, assetId } = use(params)
  // The right compare pane is the store's current version, which a reload does
  // not keep, so a compare URL names it and the provider opens on it (#299).
  const searchParams = useSearchParams()
  const initialVersionId = searchParams.get('compare') ? searchParams.get('right') : null

  return (
    <ReviewProvider assetId={assetId} initialVersionId={initialVersionId}>
      <ReviewScreenInner projectId={projectId} />
    </ReviewProvider>
  )
}
