"use client";

import { getAccessToken } from "@/lib/auth"
import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { api } from "@/lib/api";
import { readGuestIdentity, shareRequest } from "@/lib/share-request";
import { useReviewStore } from "@/stores/review-store";
import type { AssetResponse, AssetVersion, Comment } from "@/types";

// ─── Types ────────────────────────────────────────────────────────────────────

export interface CreateCommentPayload {
  body: string;
  version_id?: string;
  parent_id?: string;
  timecode_start?: number;
  timecode_end?: number;
  annotation?: { drawing_data: Record<string, unknown> };
}

interface ReviewContextValue {
  assetId: string;
  asset: AssetResponse | null;
  shareToken?: string;
  shareSession?: string | null;
  versions: AssetVersion[];
  comments: Comment[];
  isLoading: boolean;
  error: string | null;
  addComment: (payload: CreateCommentPayload) => Promise<Comment>;
  resolveComment: (commentId: string) => Promise<void>;
  seekTo: (time: number) => void;
  refetchComments: () => Promise<void>;
  refetchVersions: () => Promise<void>;
  pauseVideo: () => void;
  registerPauseHandler: (handler: () => void) => void;
  /** The video player's own play/pause toggle, retry and all. No-op without a video player. */
  togglePlayback: () => void;
  /** Returns the unregister, which clears the handler only if it is still this one. */
  registerTogglePlayHandler: (handler: () => void) => () => void;
}

// ─── Context ──────────────────────────────────────────────────────────────────

const ReviewContext = createContext<ReviewContextValue | null>(null);

// ─── Provider ─────────────────────────────────────────────────────────────────

interface ReviewProviderProps {
  assetId: string;
  shareToken?: string; // If set, uses share token API instead of authenticated API
  shareSession?: string | null;
  /** Version to open on instead of the newest, if it is ready. Read on mount only. */
  initialVersionId?: string | null;
  children: React.ReactNode;
}

export function ReviewProvider({
  assetId,
  shareToken,
  shareSession,
  initialVersionId,
  children,
}: ReviewProviderProps) {
  const [asset, setAsset] = useState<AssetResponse | null>(null);
  const [versions, setVersions] = useState<AssetVersion[]>([]);
  const [comments, setComments] = useState<Comment[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const pauseHandlerRef = useRef<(() => void) | null>(null);
  const togglePlayHandlerRef = useRef<(() => void) | null>(null);

  const { setCurrentAsset, setCurrentVersion, setPlayheadTime, currentVersion } =
    useReviewStore();

  // Track whether component is still mounted to avoid state updates after unmount
  const mountedRef = useRef(true);
  // In share mode, remembers which version the current stream_url corresponds to,
  // so switching versions refetches the stream but the initial load does not double-fetch.
  const streamedVersionRef = useRef<string | null>(null);
  // Guards against a stale comments fetch (e.g. an in-flight all-versions request)
  // overwriting a newer version-scoped one — only the latest request applies its result.
  const commentsReqRef = useRef(0);
  // The same for refetched versions: progress events overlap their fetches, and a
  // late "processing" must not take a version that is ready off the screen again.
  const versionsReqRef = useRef(0);
  // The version list as last set, to tell when another version became current.
  const versionsRef = useRef<AssetVersion[]>([]);
  useEffect(() => {
    versionsRef.current = versions;
  }, [versions]);
  // A compare link names its right pane, which is the current version (#299).
  // Held from mount so a later URL change does not refetch the asset.
  const initialVersionRef = useRef(initialVersionId ?? null);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const shareSessionParam = shareSession ? `&share_session=${encodeURIComponent(shareSession)}` : '';

  const fetchAsset = useCallback(async () => {
    try {
      let data: AssetResponse;

      if (shareToken) {
        // Share mode: fetch stream info to build a pseudo asset
        const API_URL =
          process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
        const headers: Record<string, string> = {};
        try {
          const t = getAccessToken();
          if (t) headers["Authorization"] = `Bearer ${t}`;
        } catch {}
        const streamRes = await fetch(
          `${API_URL}/share/${shareToken}/stream/${assetId}?_=1${shareSessionParam}`,
          { headers },
        );
        const streamData = streamRes.ok ? await streamRes.json() : null;
        // Build pseudo asset from available data
        data = {
          id: assetId,
          name: streamData?.name || "Asset",
          description: null,
          asset_type: streamData?.asset_type || "image",
          status: "in_review",
          rating: null,
          assignee_id: null,
          folder_id: null,
          due_date: null,
          keywords: [],
          project_id: "",
          created_by: "",
          created_at: "",
          updated_at: "",
          deleted_at: null,
          stream_url: streamData?.url,
          thumbnail_url: streamData?.thumbnail_url,
          // Only for a file that is not media: what its icon and size line read.
          file_extension: streamData?.file_extension ?? null,
          file_size: streamData?.file_size ?? null,
          latest_version: streamData?.version_id
            ? {
                id: streamData.version_id,
                asset_id: assetId,
                version_number: 1,
                processing_status: "ready",
                created_by: "",
                created_at: "",
                deleted_at: null,
                files: [],
              }
            : null,
        } as AssetResponse;
      } else {
        // Normal mode: authenticated API
        data = await api.get<AssetResponse>(`/assets/${assetId}`);
      }

      if (!mountedRef.current) return;
      setAsset(data);
      setCurrentAsset(data);

      if (!shareToken) {
        // Fetch all versions for the version switcher (not available in share mode)
        const allVersions = await api.get<AssetVersion[]>(
          `/assets/${assetId}/versions`,
        );
        if (!mountedRef.current) return;
        setVersions(allVersions ?? []);

        const ready = (allVersions ?? [])
          .sort((a, b) => b.version_number - a.version_number)
          .filter((v) => v.processing_status === "ready");
        // The version asked for in the URL, else the one the server marks as
        // current (set as current by an editor, else the newest ready).
        const readyVersion =
          ready.find((v) => v.id === initialVersionRef.current) ??
          ready.find((v) => v.is_current) ??
          ready[0];
        if (readyVersion) {
          setCurrentVersion(readyVersion);
        } else if (data.latest_version) {
          setCurrentVersion(data.latest_version);
        }
      } else {
        // Share mode: fetch the versions the guest may see (the server exposes all ready
        // versions only when the link enables "Show all versions", else just the latest).
        // The initial stream_url above already corresponds to the latest version.
        streamedVersionRef.current = data.latest_version?.id ?? null;
        const API_URL =
          process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
        const headers: Record<string, string> = {};
        try {
          const t = getAccessToken();
          if (t) headers["Authorization"] = `Bearer ${t}`;
        } catch {}
        try {
          const vres = await fetch(
            `${API_URL}/share/${shareToken}/assets/${assetId}/versions?_=1${shareSessionParam}`,
            { headers },
          );
          const vlist = vres.ok ? await vres.json() : [];
          if (!mountedRef.current) return;
          const mapped = ((vlist as any[]) ?? []).map((v) => ({
            id: v.id,
            asset_id: assetId,
            version_number: v.version_number,
            processing_status: v.processing_status,
            // Which one the link opens with, so the switcher can say so.
            is_current: v.is_current,
            created_by: "",
            created_at: v.created_at,
            deleted_at: null,
            files: v.fps ? [{ fps: v.fps }] : [],
          })) as AssetVersion[];
          setVersions(mapped);
          // Open on the version the link streamed first: the current one, which
          // is not the newest when an editor set an older one as current.
          const first = mapped.find((v) => v.id === data.latest_version?.id) ?? mapped[0];
          if (first) setCurrentVersion(first);
          else if (data.latest_version) setCurrentVersion(data.latest_version);
        } catch {
          if (data.latest_version) setCurrentVersion(data.latest_version);
        }
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : "Failed to load asset");
    }
  }, [assetId, shareToken, shareSessionParam, setCurrentAsset, setCurrentVersion]);

  const fetchComments = useCallback(async () => {
    const reqId = ++commentsReqRef.current;
    try {
      let data: Comment[];
      if (shareToken) {
        const API_URL =
          process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
        // Scope comments to the version currently being viewed (read non-reactively so
        // this callback stays stable; a dedicated effect re-runs it when the version changes).
        const versionId = useReviewStore.getState().currentVersion?.id;
        const vParam = versionId ? `&version_id=${versionId}` : "";
        const res = await fetch(
          `${API_URL}/share/${shareToken}/comments?asset_id=${assetId}${vParam}${shareSessionParam}`,
        );
        if (res.ok) {
          const json = await res.json();
          // Handle both formats: array directly or {comments: [...]}
          data = Array.isArray(json) ? json : (json.comments ?? []);
        } else {
          data = [];
        }
      } else {
        data = await api.get<Comment[]>(`/assets/${assetId}/comments`);
      }
      if (!mountedRef.current || reqId !== commentsReqRef.current) return;
      setComments(data ?? []);
    } catch {
      // Comments failing silently — asset is still viewable
    }
  }, [assetId, shareToken]);

  const refetchComments = useCallback(async () => {
    await fetchComments();
  }, [fetchComments]);

  const refetchVersions = useCallback(async () => {
    if (shareToken) return;
    const reqId = ++versionsReqRef.current;
    try {
      const allVersions = await api.get<AssetVersion[]>(`/assets/${assetId}/versions`);
      if (!mountedRef.current || reqId !== versionsReqRef.current) return;
      const prevCurrentId = versionsRef.current.find((v) => v.is_current)?.id;
      const newCurrentId = allVersions?.find((v) => v.is_current)?.id;
      setVersions(allVersions ?? []);
      // The page shows the store's version, not the list's (#635). Matched by id, so
      // v2 finishing does not move a viewer off v1 (#118), and only on a new status,
      // since the image and audio viewers reload for every new version object. Once
      // ready it stays: a second transcode run starts at "processing" again, and
      // what is being watched still plays.
      const shown = useReviewStore.getState().currentVersion;
      const fresh = allVersions?.find((v) => v.id === shown?.id);
      let reloadAsset = false;
      if (
        fresh &&
        shown?.processing_status !== "ready" &&
        fresh.processing_status !== shown?.processing_status
      ) {
        setCurrentVersion(fresh);
        if (fresh.processing_status === "ready") reloadAsset = true;
      }
      // The poster is the asset's thumbnail, and it is the current version's. When
      // another version becomes current (it finished, or Set as current), the asset
      // loaded earlier still carries the old one.
      if (newCurrentId && newCurrentId !== prevCurrentId) reloadAsset = true;
      if (reloadAsset) {
        // Only `setAsset`: `setCurrentAsset` would send the playhead back to the start.
        const data = await api.get<AssetResponse>(`/assets/${assetId}`);
        if (mountedRef.current) setAsset((prev) => (prev?.id === data.id ? data : prev));
      }
    } catch {
      // ignore
    }
  }, [assetId, shareToken, setCurrentVersion]);

  useEffect(() => {
    setIsLoading(true);
    setError(null);
    // In share mode, comments are version-scoped and fetched by the effect below once
    // the version is known — so the first (and only) comments request is already scoped
    // to the viewed version, avoiding an all-versions flash on open.
    const commentsPromise = shareToken ? Promise.resolve() : fetchComments();
    Promise.all([fetchAsset(), commentsPromise]).finally(() => {
      if (mountedRef.current) setIsLoading(false);
    });
  }, [fetchAsset, fetchComments, shareToken]);

  // Share mode: (re)scope comments to the selected version — but only once a version is
  // known, so we never fetch the unfiltered all-versions list.
  const currentVersionId = currentVersion?.id;
  useEffect(() => {
    if (!shareToken || !currentVersionId) return;
    fetchComments();
    // fetchComments reads the current version via getState, so it is intentionally
    // not a dependency here — currentVersionId is the trigger.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [shareToken, currentVersionId]);

  // Share mode: swap the video stream to the selected version's media when it changes.
  useEffect(() => {
    if (!shareToken || !currentVersionId) return;
    if (currentVersionId === streamedVersionRef.current) return; // already showing this version
    let cancelled = false;
    const API_URL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
    const headers: Record<string, string> = {};
    try {
      const t = getAccessToken();
      if (t) headers["Authorization"] = `Bearer ${t}`;
    } catch {}
    fetch(
      `${API_URL}/share/${shareToken}/stream/${assetId}?version_id=${currentVersionId}${shareSessionParam}`,
      { headers },
    )
      .then((r) => (r.ok ? r.json() : null))
      .then((streamData) => {
        if (cancelled || !mountedRef.current || !streamData) return;
        if (streamData.asset_type === "file") {
          // No stream to switch: only what the file view reads changes.
          streamedVersionRef.current = currentVersionId;
          setAsset((prev) =>
            prev
              ? ({
                  ...prev,
                  file_extension: streamData.file_extension ?? null,
                  file_size: streamData.file_size ?? null,
                } as AssetResponse)
              : prev,
          );
          return;
        }
        if (!streamData.url) return;
        streamedVersionRef.current = currentVersionId;
        setAsset((prev) =>
          prev ? ({ ...prev, stream_url: streamData.url } as AssetResponse) : prev,
        );
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [shareToken, assetId, currentVersionId, shareSessionParam]);

  const addComment = useCallback(
    async (payload: CreateCommentPayload): Promise<Comment> => {
      let comment: Comment;
      if (shareToken) {
        try {
          comment = await shareRequest<Comment>(shareToken, "/comment", {
            method: "POST",
            body: { ...payload, asset_id: assetId },
            shareSession,
            guest: readGuestIdentity(),
          });
        } catch (err) {
          const failure = err as { status?: unknown; detail?: unknown } | null;
          if (typeof failure?.status === "number" && typeof failure.detail !== "string") {
            throw Object.assign(new Error("Failed to post comment"), { status: failure.status });
          }
          throw err;
        }
      } else {
        comment = await api.post<Comment>(
          `/assets/${assetId}/comments`,
          payload,
        );
      }
      if (mountedRef.current) {
        setComments((prev) => [...prev, comment]);
      }
      return comment;
    },
    [assetId, shareToken, shareSession],
  );

  const resolveComment = useCallback(
    async (commentId: string): Promise<void> => {
      await api.post(`/comments/${commentId}/resolve`);
      if (mountedRef.current) {
        setComments((prev) =>
          prev.map((c) => (c.id === commentId ? { ...c, resolved: true } : c)),
        );
      }
    },
    [],
  );

  const seekTo = useCallback(
    (time: number) => {
      setPlayheadTime(time);
    },
    [setPlayheadTime],
  );

  const pauseVideo = useCallback(() => {
    if (pauseHandlerRef.current) {
      pauseHandlerRef.current();
    }
  }, []);

  const registerPauseHandler = useCallback((handler: () => void) => {
    pauseHandlerRef.current = handler;
  }, []);

  const togglePlayback = useCallback(() => {
    togglePlayHandlerRef.current?.();
  }, []);

  // Cleared on unregister, unlike the pause handler: the mobile sheet's
  // transport calls this for whatever player is mounted, and a video player
  // replaced by an audio one must not leave its toggle behind. Only its own,
  // though, so a late unregister never clears a newer player's toggle.
  const registerTogglePlayHandler = useCallback((handler: () => void) => {
    togglePlayHandlerRef.current = handler;
    return () => {
      if (togglePlayHandlerRef.current === handler) togglePlayHandlerRef.current = null;
    };
  }, []);

  const value = useMemo<ReviewContextValue>(
    () => ({
      assetId,
      asset,
      shareToken,
      shareSession,
      versions,
      comments,
      isLoading,
      error,
      addComment,
      resolveComment,
      seekTo,
      refetchComments,
      refetchVersions,
      pauseVideo,
      registerPauseHandler,
      togglePlayback,
      registerTogglePlayHandler,
    }),
    [
      assetId,
      asset,
      versions,
      comments,
      isLoading,
      error,
      addComment,
      resolveComment,
      seekTo,
      refetchComments,
      refetchVersions,
      pauseVideo,
      registerPauseHandler,
      togglePlayback,
      registerTogglePlayHandler,
    ],
  );

  return (
    <ReviewContext.Provider value={value}>{children}</ReviewContext.Provider>
  );
}

// ─── Hook ─────────────────────────────────────────────────────────────────────

export function useReview(): ReviewContextValue {
  const ctx = useContext(ReviewContext);
  if (!ctx) {
    throw new Error("useReview must be used inside <ReviewProvider>");
  }
  return ctx;
}
