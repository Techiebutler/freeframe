"use client";

import { getAccessToken } from '@/lib/auth'
import * as React from "react";
import useSWR from "swr";
import {
  ArrowLeft,
  Copy,
  Check,
  ExternalLink,
  Lock,
  Calendar,
  Paintbrush,
  Eye,
  EyeOff,
  ChevronDown,
  ChevronRight,
  MessageSquare,
  Droplets,
  Globe,
  X,
} from "lucide-react";
import { cn, copyToClipboard, dateInputValue, endOfDayISO } from "@/lib/utils";
import { withBasePath } from "@/lib/base-path";
import { api } from "@/lib/api";
import { ShareLinkActivityPanel } from "@/components/projects/share-link-activity";
import {
  ShareAppearanceFields,
  DEFAULT_SHARE_APPEARANCE,
} from "@/components/projects/share-appearance-fields";
import { ToggleRow } from "@/components/ui/setting-controls";
import { SHARE_ASSETS_PAGE_SIZE } from "@/lib/share-page";
import {
  permissionForApprovals,
  permissionForComments,
  togglesFrom,
} from "@/lib/share-permission";
import { useBranding } from "@/components/shared/branding-provider";
import { resolveShareLogoUrl } from "@/lib/project-branding";
import { SharePagePreviewFrame } from "@/components/projects/share-page-preview";
import type { Project, ProjectBranding, ShareLink, ShareLinkAppearance } from "@/types";
import {
  SHARE_PASSWORD_MAX_BYTES,
  sharePasswordTooLong,
} from "@/lib/share-password";
import { useIntlLocale, useT } from "@/lib/i18n/use-t";

// ─── Shared hook for share link data + mutations ────────────────────────────

function useShareLinkData(token: string) {
  const { data: shareLink, mutate } = useSWR<ShareLink>(
    `/share/${token}/details`,
    (key: string) => api.get<ShareLink>(key),
  );

  const updateTimerRef = React.useRef<ReturnType<typeof setTimeout> | null>(
    null,
  );

  const debouncedUpdate = React.useCallback(
    (updates: Record<string, unknown>) => {
      if (updateTimerRef.current) clearTimeout(updateTimerRef.current);
      updateTimerRef.current = setTimeout(async () => {
        try {
          await api.patch(`/share/${token}`, updates);
          mutate();
        } catch {
          // Silent fail — could add toast
        }
      }, 300);
    },
    [token, mutate],
  );

  // Drop a change still waiting in the debounce, so it is never sent.
  const cancelPendingUpdate = React.useCallback(() => {
    if (updateTimerRef.current) clearTimeout(updateTimerRef.current);
    updateTimerRef.current = null;
  }, []);

  const immediateUpdate = React.useCallback(
    async (updates: Record<string, unknown>) => {
      try {
        await api.patch(`/share/${token}`, updates);
        mutate();
      } catch {
        // Silent fail
      }
    },
    [token, mutate],
  );

  // A link without a stored appearance renders on the API's defaults, so the
  // panel shows (and patches from) those same values.
  const appearance: ShareLinkAppearance =
    shareLink?.appearance || DEFAULT_SHARE_APPEARANCE;

  const updateAppearance = React.useCallback(
    (patch: Partial<ShareLinkAppearance>) => {
      const updated = { ...appearance, ...patch };
      immediateUpdate({ appearance: updated });
    },
    [appearance, immediateUpdate],
  );

  return {
    shareLink,
    mutate,
    debouncedUpdate,
    cancelPendingUpdate,
    immediateUpdate,
    appearance,
    updateAppearance,
  };
}

// ─── Collapsible Section ─────────────────────────────────────────────────────

function Section({
  title,
  icon,
  defaultOpen = true,
  children,
}: {
  title: string;
  icon: React.ReactNode;
  defaultOpen?: boolean;
  children: React.ReactNode;
}) {
  const [open, setOpen] = React.useState(defaultOpen);

  return (
    <div className="border-b border-border">
      <button
        onClick={() => setOpen(!open)}
        className="flex w-full items-center gap-2 px-4 py-3 text-xs font-semibold uppercase tracking-wider text-text-secondary hover:text-text-primary transition-colors"
      >
        {icon}
        <span className="flex-1 text-left">{title}</span>
        {open ? (
          <ChevronDown className="h-3.5 w-3.5" />
        ) : (
          <ChevronRight className="h-3.5 w-3.5" />
        )}
      </button>
      {open && <div className="px-4 pb-4 space-y-3">{children}</div>}
    </div>
  );
}

// ─── Share User Search (autocomplete) ───────────────────────────────────────

interface UserSuggestion {
  id: string;
  name: string;
  email: string;
  avatar_url?: string | null;
}

interface InvitedUser {
  id: string;
  name: string;
  email: string;
  permission: string;
}

function ShareUserSearch({ shareLink }: { shareLink: ShareLink }) {
  const t = useT();
  const [query, setQuery] = React.useState("");
  const [suggestions, setSuggestions] = React.useState<UserSuggestion[]>([]);
  const [showSuggestions, setShowSuggestions] = React.useState(false);
  const [sending, setSending] = React.useState(false);
  const [sent, setSent] = React.useState<string | null>(null);
  const [invitedUsers, setInvitedUsers] = React.useState<InvitedUser[]>([]);
  const debounceRef = React.useRef<ReturnType<typeof setTimeout> | null>(null);
  const containerRef = React.useRef<HTMLDivElement>(null);

  // Fetch already-invited users from direct shares
  React.useEffect(() => {
    async function fetchInvited() {
      try {
        const targetId = shareLink.folder_id || shareLink.asset_id;
        if (!targetId) return;
        const type = shareLink.folder_id ? "folders" : "assets";
        const shares = await api.get<
          Array<{
            id: string;
            shared_with_user_id: string | null;
            permission: string;
          }>
        >(`/${type}/${targetId}/direct-shares`);
        if (shares && shares.length > 0) {
          const userIds = shares
            .filter((s) => s.shared_with_user_id)
            .map((s) => s.shared_with_user_id)
            .join(",");
          if (userIds) {
            const users = await api.get<
              Array<{ id: string; name: string; email: string }>
            >(`/users?ids=${userIds}`);
            setInvitedUsers(
              users.map((u) => ({
                id: u.id,
                name: u.name,
                email: u.email,
                permission:
                  shares.find((s) => s.shared_with_user_id === u.id)
                    ?.permission || "view",
              })),
            );
          }
        }
      } catch {
        // Endpoint may not exist yet — silently fail
      }
    }
    fetchInvited();
  }, [shareLink.asset_id, shareLink.folder_id]);

  function searchUsers(q: string) {
    if (debounceRef.current) clearTimeout(debounceRef.current);
    if (!q.trim()) {
      setSuggestions([]);
      setShowSuggestions(false);
      return;
    }
    debounceRef.current = setTimeout(async () => {
      try {
        const results = await api.get<UserSuggestion[]>(
          `/users/search?q=${encodeURIComponent(q.trim())}`,
        );
        setSuggestions(results);
        setShowSuggestions(results.length > 0);
      } catch {
        setSuggestions([]);
      }
    }, 250);
  }

  async function inviteUser(user: UserSuggestion) {
    setSending(true);
    try {
      const body = {
        permission: shareLink.permission || "view",
        user_id: user.id,
        share_token: shareLink.token,
      };
      if (shareLink.folder_id) {
        await api.post(`/folders/${shareLink.folder_id}/share/user`, body);
      } else if (shareLink.asset_id) {
        await api.post(`/assets/${shareLink.asset_id}/share/user`, body);
      } else if ((shareLink as any).project_id) {
        await api.post(
          `/projects/${(shareLink as any).project_id}/share/user`,
          body,
        );
      }
      setSent(user.name || user.email);
      setQuery("");
      setSuggestions([]);
      setShowSuggestions(false);
      setInvitedUsers((prev) => [
        ...prev.filter((u) => u.id !== user.id),
        {
          id: user.id,
          name: user.name,
          email: user.email,
          permission: shareLink.permission || "view",
        },
      ]);
      setTimeout(() => setSent(null), 3000);
    } catch {
      // Could show error
    } finally {
      setSending(false);
    }
  }

  async function inviteByEmail(email: string) {
    setSending(true);
    try {
      const body = {
        permission: shareLink.permission || "view",
        email,
        share_token: shareLink.token,
      };
      if (shareLink.folder_id) {
        await api.post(`/folders/${shareLink.folder_id}/share/user`, body);
      } else if (shareLink.asset_id) {
        await api.post(`/assets/${shareLink.asset_id}/share/user`, body);
      } else if ((shareLink as any).project_id) {
        await api.post(
          `/projects/${(shareLink as any).project_id}/share/user`,
          body,
        );
      }
      setSent(email);
      setQuery("");
      setSuggestions([]);
      setShowSuggestions(false);
      setTimeout(() => setSent(null), 3000);
    } catch {
      // Could show error
    } finally {
      setSending(false);
    }
  }

  // Close suggestions on outside click
  React.useEffect(() => {
    function handleClick(e: MouseEvent) {
      if (
        containerRef.current &&
        !containerRef.current.contains(e.target as Node)
      ) {
        setShowSuggestions(false);
      }
    }
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, []);

  return (
    <div className="mt-2 relative" ref={containerRef}>
      <input
        type="text"
        value={query}
        onChange={(e) => {
          setQuery(e.target.value);
          searchUsers(e.target.value);
        }}
        onFocus={() => {
          if (suggestions.length > 0) setShowSuggestions(true);
        }}
        onKeyDown={(e) => {
          if (e.key === "Enter" && query.includes("@") && !showSuggestions) {
            inviteByEmail(query.trim());
          }
        }}
        placeholder={t("share.sendToNameOrEmail")}
        disabled={sending}
        className="w-full rounded-md border border-border bg-bg-tertiary px-3 py-2 text-sm text-text-primary placeholder:text-text-tertiary outline-none focus:border-accent/50"
      />

      {/* Suggestions dropdown — rendered inline to avoid overflow clipping */}
      {showSuggestions && suggestions.length > 0 && (
        <div className="mt-1 rounded-lg border border-border bg-bg-tertiary shadow-xl">
          {suggestions.map((user) => (
            <button
              key={user.id}
              onClick={() => inviteUser(user)}
              className="w-full flex items-center gap-3 px-3 py-2.5 text-left hover:bg-bg-hover transition-colors first:rounded-t-lg last:rounded-b-lg"
            >
              <div className="h-7 w-7 rounded-full bg-accent/20 flex items-center justify-center shrink-0">
                <span className="text-xs font-medium text-accent">
                  {(user.name || user.email).charAt(0).toUpperCase()}
                </span>
              </div>
              <div className="min-w-0 flex-1">
                <p className="text-sm text-text-primary truncate">
                  {user.name}
                </p>
                <p className="text-2xs text-text-tertiary truncate">
                  {user.email}
                </p>
              </div>
            </button>
          ))}
        </div>
      )}

      {/* Success message */}
      {sent && <p className="text-2xs text-green-400 mt-1">{t("share.invited", { name: sent })}</p>}
      {!sent && !invitedUsers.length && (
        <p className="text-2xs text-text-tertiary mt-1">
          {t("share.typeToSearchUsersOrEmail")}
        </p>
      )}

      {/* Invited users list */}
      {invitedUsers.length > 0 && (
        <div className="mt-2 space-y-1">
          {invitedUsers.map((user) => (
            <div
              key={user.id}
              className="flex items-center gap-2 rounded-md bg-bg-tertiary px-2.5 py-1.5"
            >
              <div className="h-6 w-6 rounded-full bg-accent/20 flex items-center justify-center shrink-0">
                <span className="text-2xs font-medium text-accent">
                  {(user.name || user.email).charAt(0).toUpperCase()}
                </span>
              </div>
              <div className="min-w-0 flex-1">
                <p className="text-xs text-text-primary truncate">
                  {user.name}
                </p>
              </div>
              <span className="text-2xs text-text-tertiary capitalize shrink-0">
                {user.permission}
              </span>
              <button
                onClick={async () => {
                  try {
                    const targetId = shareLink.folder_id || shareLink.asset_id;
                    const type = shareLink.folder_id ? "folders" : "assets";
                    // Find the share ID for this user
                    const shares = await api.get<
                      Array<{ id: string; shared_with_user_id: string }>
                    >(`/${type}/${targetId}/direct-shares`);
                    const share = shares.find(
                      (s) => s.shared_with_user_id === user.id,
                    );
                    if (share && shareLink.folder_id) {
                      await api.delete(
                        `/folders/${shareLink.folder_id}/shares/${share.id}`,
                      );
                    }
                    // For assets, we'd need a similar delete endpoint — for now just remove from UI
                    setInvitedUsers((prev) =>
                      prev.filter((u) => u.id !== user.id),
                    );
                  } catch {
                    setInvitedUsers((prev) =>
                      prev.filter((u) => u.id !== user.id),
                    );
                  }
                }}
                className="text-text-tertiary hover:text-red-400 transition-colors shrink-0"
                title={t("share.removeAccess")}
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

// ─── Copy Button (small, inline) ────────────────────────────────────────────

function CopyButton({ text, className }: { text: string; className?: string }) {
  const t = useT();
  const [copied, setCopied] = React.useState(false);

  async function handleCopy() {
    if (!(await copyToClipboard(text))) return;
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }

  return (
    <button
      onClick={handleCopy}
      className={cn(
        "inline-flex items-center gap-1.5 rounded px-2 py-1 text-xs text-text-secondary hover:bg-bg-hover hover:text-text-primary transition-colors",
        className,
      )}
      title={t("share.copyToClipboard")}
    >
      {copied ? (
        <>
          <Check className="h-3.5 w-3.5 text-green-400" />
          <span>{t("share.copiedBang")}</span>
        </>
      ) : (
        <>
          <Copy className="h-3.5 w-3.5" />
          <span>{t("common.copy")}</span>
        </>
      )}
    </button>
  );
}

// ─── Copy Link Button (larger, for main content area) ────────────────────────

function CopyLinkButton({ text }: { text: string }) {
  const t = useT();
  const [copied, setCopied] = React.useState(false);

  async function handleCopy() {
    if (!(await copyToClipboard(text))) return;
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }

  return (
    <button
      onClick={handleCopy}
      className={cn(
        "inline-flex items-center gap-2 rounded-lg border px-4 py-2 text-sm font-medium transition-colors",
        copied
          ? "border-green-500/30 text-green-400"
          : "border-border text-text-primary hover:bg-bg-tertiary hover:text-text-primary",
      )}
    >
      {copied ? (
        <>
          <Check className="h-4 w-4" />
          {t("share.copiedBang")}
        </>
      ) : (
        <>
          <Copy className="h-4 w-4" />
          {t("share.copyLinkMenu")}
        </>
      )}
    </button>
  );
}

// ─── Props ───────────────────────────────────────────────────────────────────

interface ShareLinkContentProps {
  token: string;
  projectId: string;
  onBack: () => void;
  frontendUrl: string;
  onUpdate?: () => void;
}

interface ShareLinkSettingsPanelProps {
  token: string;
}

// ─── ShareLinkContent (LEFT/MAIN panel) ─────────────────────────────────────

export function ShareLinkContent({
  token,
  projectId,
  onBack,
  frontendUrl,
  onUpdate,
}: ShareLinkContentProps) {
  const t = useT();
  const { shareLink, immediateUpdate, appearance } = useShareLinkData(token);

  const [localTitle, setLocalTitle] = React.useState("");
  const [localDescription, setLocalDescription] = React.useState("");
  const [previewThumbnails, setPreviewThumbnails] = React.useState<
    {
      id: string;
      name: string;
      thumbnail_url: string | null;
      asset_type: string;
      file_size: number | null;
      created_at: string;
    }[]
  >([]);
  // The page takes the project's branding (logo, colour, footer) for every
  // link type, so the preview reads it from the same place the API does.
  const [projectBranding, setProjectBranding] = React.useState<ProjectBranding | null>(null);
  const { data: project } = useSWR<Project>(`/projects/${projectId}`, (key: string) =>
    api.get<Project>(key),
  );
  const { primaryColor: instanceAccent } = useBranding();
  // The link's whole asset count, for the label: the preview shows six.
  const [previewTotal, setPreviewTotal] = React.useState(0);
  const [previewFolders, setPreviewFolders] = React.useState<
    { id: string; name: string; item_count: number }[]
  >([]);

  React.useEffect(() => {
    if (shareLink) {
      setLocalTitle(shareLink.title || "");
      setLocalDescription(shareLink.description || "");
    }
  }, [shareLink]);

  // Fetch preview data for shares
  React.useEffect(() => {
    if (!shareLink) return;
    const folderId = shareLink.folder_id;
    const isProjectShare = !folderId && !shareLink.asset_id;

    if (shareLink.asset_id) {
      // Asset share: fetch the single asset
      api
        .get<{
          id: string;
          name: string;
          asset_type: string;
          thumbnail_url: string | null;
          file_size?: number | null;
          created_at?: string;
        }>(`/assets/${shareLink.asset_id}`)
        .then((asset) => {
          setPreviewTotal(1);
          setPreviewThumbnails([
            {
              ...asset,
              file_size: asset.file_size ?? null,
              created_at: asset.created_at ?? "",
            },
          ]);
        })
        .catch(() => setPreviewThumbnails([]));
      setPreviewFolders([]);
    } else if (folderId || isProjectShare) {
      // Folder, project root, or multi-share: use the share endpoint
      // to get only the items actually included in this share link
      const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';
      const headers: Record<string, string> = {};
      try {
        const accessToken = getAccessToken();
        if (accessToken) headers['Authorization'] = `Bearer ${accessToken}`;
      } catch {}
      fetch(`${API_URL}/share/${token}/assets?page=1&per_page=${SHARE_ASSETS_PAGE_SIZE}`, { headers })
        .then((r) => r.ok ? r.json() : Promise.reject())
        .then((data) => {
          setPreviewTotal(data.total ?? (data.assets || []).length);
          setPreviewThumbnails(
            // The share page's first page, kept whole: the appearance sort is
            // applied at render, before the slice to six, as the page sorts
            // what it has loaded.
            (data.assets || []).map((a: any) => ({
              id: a.id,
              name: a.name,
              asset_type: a.asset_type,
              thumbnail_url: a.thumbnail_url,
              file_size: a.file_size ?? null,
              created_at: a.created_at ?? "",
            }))
          );
          setPreviewFolders(
            (data.subfolders || []).map((f: any) => ({
              id: f.id,
              name: f.name,
              item_count: f.item_count ?? 0,
            }))
          );
        })
        .catch(() => {
          setPreviewThumbnails([]);
          setPreviewFolders([]);
        });
    }
  }, [shareLink, projectId]);

  const isAssetLink = !!shareLink?.asset_id;
  React.useEffect(() => {
    let cancelled = false;
    api
      .get<ProjectBranding>(`/projects/${projectId}/branding`)
      .then((b) => !cancelled && setProjectBranding(b ?? null))
      .catch(() => !cancelled && setProjectBranding(null));
    return () => {
      cancelled = true;
    };
  }, [projectId]);

  const shareUrl = `${frontendUrl}${withBasePath(
    shareLink?.short_code ? `/s/${shareLink.short_code}` : `/share/${token}`,
  )}`;

  // Mirror how the share page itself renders this link (folder-share-viewer):
  // card size picks the grid columns, aspect ratio and fit/fill the thumbnail
  // box and image, card info the name strip, layout the grid-vs-list switch,
  // and the same client-side sort orders assets. The settings panel mutates
  // the same SWR key, so a save re-renders this preview immediately.
  // Theme and accent apply to the preview frame alone: `data-theme` swaps the
  // palette for that subtree, and the accent goes on it as inline variables,
  // so the app around it keeps its own. The accent resolves as the share page
  // does (useShareAppearance): the link's own, then the project's, then the
  // instance branding, else the theme's built-in one. The logo is the one the
  // share API sends, and the footer shows where the page has one: every link
  // type but a single asset, whose review screen has no footer.
  const previewTheme = appearance.theme === "light" ? "light" : "dark";
  const previewAccent =
    appearance.accent_color ?? projectBranding?.primary_color ?? instanceAccent;
  const previewLogo = resolveShareLogoUrl({
    useCoverAsLogo: projectBranding?.use_cover_as_logo ?? false,
    coverUrl: project?.poster_url,
    logoUrl: projectBranding?.logo_url,
  });
  const previewFooter = isAssetLink ? undefined : (projectBranding?.custom_footer ?? null);
  const isGridLayout = appearance.layout !== "list";
  const cardSize = appearance.card_size ?? "m";
  // The page scales its grid against the viewport; this preview lives in a
  // fixed-width pane, so keep the same relative steps at panel scale.
  const gridCols =
    cardSize === "s" ? "grid-cols-4" : cardSize === "l" ? "grid-cols-2" : "grid-cols-3";
  const aspectClass =
    appearance.aspect_ratio === "square"
      ? "aspect-square"
      : appearance.aspect_ratio === "portrait"
        ? "aspect-[3/4]"
        : "aspect-[16/10]";
  const thumbnailScale = appearance.thumbnail_scale ?? "fill";
  const showCardInfo = appearance.show_card_info !== false;

  const sortedPreviewAssets = React.useMemo(() => {
    const list = [...previewThumbnails];
    const sortBy = appearance.sort_by ?? "created_at";
    list.sort((a, b) => {
      if (sortBy === "name") return a.name.localeCompare(b.name);
      if (sortBy === "file_size") return (b.file_size ?? 0) - (a.file_size ?? 0);
      return new Date(b.created_at).getTime() - new Date(a.created_at).getTime();
    });
    return list;
  }, [previewThumbnails, appearance.sort_by]);
  const shownAssets = sortedPreviewAssets.slice(0, 6);

  if (!shareLink) {
    return (
      <div className="flex h-full items-center justify-center">
        <div className="flex items-center gap-2 text-text-tertiary">
          <div className="h-4 w-4 animate-spin rounded-full border-2 border-zinc-500 border-t-transparent" />
          <span className="text-sm">{t('share.loadingDots')}</span>
        </div>
      </div>
    );
  }

  return (
    <div className="flex-1 flex flex-col min-w-0 overflow-y-auto">
      <div className="p-6 space-y-6">
        {/* Back button */}
        <button
          onClick={onBack}
          className="flex items-center gap-1.5 text-sm text-text-secondary hover:text-text-primary transition-colors"
        >
          <ArrowLeft className="h-4 w-4" />
          {t("share.allShareLinks")}
        </button>

        {/* Editable title */}
        <input
          type="text"
          value={localTitle}
          onChange={(e) => setLocalTitle(e.target.value)}
          onBlur={() => {
            if (localTitle !== shareLink.title) {
              immediateUpdate({ title: localTitle }).then(() => onUpdate?.());
            }
          }}
          placeholder={t("share.untitledShareLink")}
          className="w-full bg-transparent text-2xl font-semibold text-text-primary placeholder:text-text-tertiary outline-none border-none focus:ring-0"
        />

        {/* Editable description */}
        <textarea
          value={localDescription}
          onChange={(e) => setLocalDescription(e.target.value)}
          onBlur={() => {
            if (localDescription !== (shareLink.description || "")) {
              immediateUpdate({ description: localDescription || null });
            }
          }}
          placeholder={t("share.addDescription")}
          rows={2}
          className="w-full bg-transparent text-sm text-text-secondary placeholder:text-text-tertiary outline-none border-none resize-none focus:ring-0"
        />

        {/* Content preview — the link as its page renders it, in the link's
            own theme and accent */}
        <SharePagePreviewFrame
          theme={previewTheme}
          accent={previewAccent}
          projectLogoUrl={previewLogo}
          title={shareLink.title || t("share.untitledShareLink")}
          allowDownload={!!shareLink.allow_download}
          footer={previewFooter}
        >
          {previewFolders.length > 0 || previewThumbnails.length > 0 ? (
            <div className="space-y-4">
              {/* Folders */}
              {previewFolders.length > 0 && (
                <>
                  <span className="text-xs text-text-tertiary font-medium uppercase tracking-wider">
                    {t("share.folderCount", { count: previewFolders.length })}
                  </span>
                  <div className={cn("grid gap-3", gridCols)}>
                    {previewFolders.map((folder) => (
                      <div
                        key={folder.id}
                        className="rounded-lg border border-border bg-bg-tertiary/50 overflow-hidden"
                      >
                        <div className="aspect-[4/3] flex items-center justify-center bg-bg-tertiary">
                          <svg
                            className="h-10 w-10 text-text-tertiary/50"
                            xmlns="http://www.w3.org/2000/svg"
                            width="24"
                            height="24"
                            viewBox="0 0 24 24"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="1.5"
                            strokeLinecap="round"
                            strokeLinejoin="round"
                          >
                            <path d="m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2" />
                          </svg>
                        </div>
                        <div className="px-3 py-2">
                          <p className="text-sm font-medium text-text-primary truncate">
                            {folder.name}
                          </p>
                          <p className="text-xs text-text-tertiary mt-0.5">
                            {t("share.subfolderItemCount", { count: folder.item_count })}
                          </p>
                        </div>
                      </div>
                    ))}
                  </div>
                </>
              )}
              {/* Assets — rendered the way the link's appearance says */}
              {shownAssets.length > 0 && (
                <>
                  <span className="text-xs text-text-tertiary font-medium uppercase tracking-wider">
                    {t("share.assetCount", { count: Math.max(previewTotal, shownAssets.length) })}
                  </span>
                  {isGridLayout ? (
                    <div className={cn("grid gap-3", gridCols)}>
                      {shownAssets.map((asset) => (
                        <div
                          key={asset.id}
                          className="rounded-lg border border-border bg-bg-tertiary/50 overflow-hidden"
                        >
                          <div
                            className={cn(
                              "bg-bg-tertiary flex items-center justify-center overflow-hidden",
                              aspectClass,
                            )}
                          >
                            {asset.thumbnail_url ? (
                              // eslint-disable-next-line @next/next/no-img-element
                              <img
                                src={asset.thumbnail_url}
                                alt={asset.name}
                                className={cn(
                                  "h-full w-full",
                                  thumbnailScale === "fill"
                                    ? "object-cover"
                                    : "object-contain",
                                )}
                              />
                            ) : (
                              <Eye className="h-8 w-8 text-text-tertiary/40" />
                            )}
                          </div>
                          {showCardInfo && (
                            <div className="px-3 py-2">
                              <p className="text-sm font-medium text-text-primary truncate">
                                {asset.name}
                              </p>
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  ) : (
                    // Same list layout the share page switches to.
                    <div className="rounded-lg border border-border overflow-hidden divide-y divide-border">
                      {shownAssets.map((asset) => (
                        <div
                          key={asset.id}
                          className="flex items-center gap-3 px-3 py-2"
                        >
                          <div className="relative h-10 w-10 shrink-0 overflow-hidden rounded-md bg-bg-tertiary">
                            {asset.thumbnail_url ? (
                              // Always cropped, as the share page's list rows
                              // are (ListRowThumb): Fit/Fill is a grid setting.
                              // eslint-disable-next-line @next/next/no-img-element
                              <img
                                src={asset.thumbnail_url}
                                alt={asset.name}
                                className="h-full w-full object-cover"
                              />
                            ) : (
                              <Eye className="absolute inset-0 m-auto h-4 w-4 text-text-tertiary/40" />
                            )}
                          </div>
                          <p className="min-w-0 flex-1 truncate text-sm text-text-primary">
                            {asset.name}
                          </p>
                        </div>
                      ))}
                    </div>
                  )}
                </>
              )}
            </div>
          ) : (
            <div className="rounded-xl border border-border bg-bg-tertiary/50 p-8 flex flex-col items-center justify-center text-center space-y-3">
              <div className="h-12 w-12 rounded-full bg-bg-tertiary flex items-center justify-center">
                <Eye className="h-6 w-6 text-text-tertiary" />
              </div>
              <p className="text-sm font-medium text-text-primary">
                {t("share.noContentYet")}
              </p>
            </div>
          )}
        </SharePagePreviewFrame>

        {/* Action buttons */}
        <div className="flex items-center gap-3">
          <button
            onClick={() => window.open(shareUrl, "_blank")}
            className="inline-flex items-center gap-2 rounded-lg bg-accent px-4 py-2 text-sm font-medium text-text-inverse hover:bg-accent/90 transition-colors"
          >
            <ExternalLink className="h-4 w-4" />
            {t('share.openShareLink')}
          </button>
          <CopyLinkButton text={shareUrl} />
        </div>
      </div>
    </div>
  );
}

// ─── ShareLinkSettingsPanel (RIGHT panel) ───────────────────────────────────

export function ShareLinkSettingsPanel({ token }: ShareLinkSettingsPanelProps) {
  const {
    shareLink,
    debouncedUpdate,
    cancelPendingUpdate,
    immediateUpdate,
    appearance,
    updateAppearance,
  } = useShareLinkData(token);
  const t = useT();
  const intlLocale = useIntlLocale();

  const [rightTab, setRightTab] = React.useState<"settings" | "activity">(
    "settings",
  );
  const [localPassword, setLocalPassword] = React.useState("");
  const [passwordEnabled, setPasswordEnabled] = React.useState(false);
  const [showPassword, setShowPassword] = React.useState(false);
  // The typed password is over the API's limit, so it is not being saved.
  const [passwordTooLong, setPasswordTooLong] = React.useState(false);

  React.useEffect(() => {
    if (shareLink) {
      setPasswordEnabled(shareLink.has_password ?? false);
      setLocalPassword(shareLink.password_value || "");
    }
  }, [shareLink]);

  const shareUrl =
    typeof window !== "undefined"
      ? `${window.location.origin}${withBasePath(
          shareLink?.short_code ? `/s/${shareLink.short_code}` : `/share/${token}`,
        )}`
      : withBasePath(shareLink?.short_code ? `/s/${shareLink.short_code}` : `/share/${token}`);

  // The link has a password but the API did not send it back: it shows the
  // password only to the people who manage the link, and not at all once the
  // key it was stored under has changed. The box then starts empty, and typing
  // replaces the password.
  const passwordHidden =
    !!shareLink?.has_password && !shareLink?.password_value;

  if (!shareLink) {
    return (
      <div className="flex h-full items-center justify-center">
        <div className="flex items-center gap-2 text-text-tertiary">
          <div className="h-4 w-4 animate-spin rounded-full border-2 border-zinc-500 border-t-transparent" />
          <span className="text-sm">{t('share.loadingDots')}</span>
        </div>
      </div>
    );
  }

  return (
    <>
      {/* Tabs */}
      <div className="flex items-center border-b border-border">
        {(["settings", "activity"] as const).map((tab) => (
          <button
            key={tab}
            onClick={() => setRightTab(tab)}
            className={cn(
              "flex-1 flex items-center justify-center gap-1.5 py-2.5 text-sm font-medium capitalize transition-colors border-b-2",
              rightTab === tab
                ? "border-accent text-text-primary"
                : "border-transparent text-text-tertiary hover:text-text-secondary",
            )}
          >
            {tab === "settings" ? t("share.tabSettings") : t("share.tabActivity")}
          </button>
        ))}
      </div>

      {/* Tab content */}
      <div className="flex-1 overflow-y-auto">
        {rightTab === "settings" ? (
          <div>
            {/* Link Visibility */}
            <Section
              title={t("share.linkVisibility")}
              icon={<Globe className="h-3.5 w-3.5" />}
            >
              <ToggleRow
                label={t("share.enabled")}
                description={
                  shareLink.visibility === "secure"
                    ? t("share.onlyInvitedCanAccess")
                    : t("share.anyoneCanAccess")
                }
                checked={shareLink.is_enabled}
                onCheckedChange={(checked) =>
                  immediateUpdate({ is_enabled: checked })
                }
              />
              {/* URL + Visibility dropdown */}
              <div className="flex items-center gap-2 rounded-md bg-bg-tertiary px-3 py-2 mt-2">
                <span className="flex-1 truncate font-mono text-xs text-text-secondary">
                  {shareUrl}
                </span>
                <CopyButton text={shareUrl} />
                <select
                  value={shareLink.visibility || "public"}
                  onChange={(e) =>
                    immediateUpdate({ visibility: e.target.value })
                  }
                  className="rounded-full border border-border bg-bg-tertiary px-2.5 py-1 text-2xs font-medium text-text-primary outline-none cursor-pointer [color-scheme:auto]"
                >
                  <option value="public">🌐 {t("share.accessPublic")}</option>
                  <option value="secure">🔒 {t("share.accessSecure")}</option>
                </select>
              </div>
              {shareLink.visibility === "secure" && (
                <p className="text-2xs text-text-tertiary mt-1">
                  {t("share.secureHint")}
                </p>
              )}
              {/* Send to name or email */}
              <ShareUserSearch shareLink={shareLink} />
            </Section>

            {/* Permissions */}
            <Section
              title={t("share.permissions")}
              icon={<MessageSquare className="h-3.5 w-3.5" />}
            >
              <ToggleRow
                label={t("share.comments")}
                description={t("share.commentsHint")}
                checked={togglesFrom(shareLink.permission).comments}
                onCheckedChange={(checked) =>
                  immediateUpdate({ permission: permissionForComments(checked) })
                }
              />
              <ToggleRow
                label={t("share.allowApprovals")}
                description={t("share.allowApprovalsHint")}
                checked={togglesFrom(shareLink.permission).approvals}
                onCheckedChange={(checked) =>
                  immediateUpdate({ permission: permissionForApprovals(checked) })
                }
              />
              <ToggleRow
                label={t("share.downloads")}
                description={t("share.downloadsHint")}
                checked={shareLink.allow_download}
                onCheckedChange={(checked) =>
                  immediateUpdate({ allow_download: checked })
                }
              />
              <ToggleRow
                label={t("share.showAllVersions")}
                description={t("share.showAllVersionsHint")}
                checked={shareLink.show_versions}
                onCheckedChange={(checked) =>
                  immediateUpdate({ show_versions: checked })
                }
              />
            </Section>

            {/* Security */}
            <Section title={t("share.security")} icon={<Lock className="h-3.5 w-3.5" />}>
              <ToggleRow
                label={t("share.passphrase")}
                description={
                  passwordEnabled
                    ? t("share.passwordRequiredToAccess")
                    : t("share.requirePasswordToAccess")
                }
                checked={passwordEnabled}
                onCheckedChange={(checked) => {
                  setPasswordEnabled(checked);
                  if (!checked) {
                    cancelPendingUpdate();
                    setLocalPassword("");
                    setShowPassword(false);
                    setPasswordTooLong(false);
                    immediateUpdate({ password: null });
                  }
                }}
              />
              {passwordEnabled && passwordHidden && (
                <p className="text-xs text-text-tertiary">{t("share.passwordSet")}</p>
              )}
              {passwordEnabled && (
                <div className="relative">
                  <input
                    type={showPassword ? "text" : "password"}
                    value={localPassword}
                    // Keeps the browser from filling in a saved password,
                    // which would save it over the link's.
                    autoComplete="new-password"
                    onChange={(e) => {
                      setLocalPassword(e.target.value);
                      const next = e.target.value.trim();
                      // Over the limit the API refuses the save, and this
                      // panel would not show that, so it is never sent and
                      // the message below says why.
                      const tooLong = sharePasswordTooLong(next);
                      setPasswordTooLong(tooLong);
                      // An empty box is not "remove the password": the
                      // toggle above does that. Typing is only ever a new one.
                      if (next && !tooLong) debouncedUpdate({ password: next });
                      else cancelPendingUpdate();
                    }}
                    aria-invalid={passwordTooLong || undefined}
                    placeholder={
                      passwordHidden
                        ? t("share.typeNewPassphrase")
                        : t("share.enterPassphrase")
                    }
                    className="w-full rounded-md border border-border bg-bg-tertiary px-3 py-2 pr-12 text-sm text-text-primary placeholder:text-text-tertiary outline-none focus:border-accent/50"
                  />
                  <button
                    onClick={() => setShowPassword(!showPassword)}
                    className="absolute right-2 top-1/2 -translate-y-1/2 text-text-tertiary hover:text-text-primary transition-colors"
                    title={showPassword ? t("share.hidePassword") : t("share.showPassword")}
                  >
                    {showPassword ? (
                      <EyeOff className="h-4 w-4" />
                    ) : (
                      <Eye className="h-4 w-4" />
                    )}
                  </button>
                </div>
              )}
              {passwordEnabled && passwordTooLong && (
                <p role="alert" className="text-xs text-status-error">
                  {t("share.passphraseTooLong", { max: SHARE_PASSWORD_MAX_BYTES })}
                </p>
              )}

              <div className="flex items-center justify-between gap-3">
                <div>
                  <p className="text-sm text-text-primary">{t("share.expiration")}</p>
                  <p className="text-xs text-text-tertiary mt-0.5">
                    {shareLink.expires_at
                      ? t("share.expiresOn", { date: new Date(shareLink.expires_at).toLocaleDateString(intlLocale) })
                      : t("share.notSet")}
                  </p>
                </div>
                <div className="flex items-center gap-1.5">
                  <Calendar className="h-3.5 w-3.5 text-text-tertiary" />
                  <input
                    type="date"
                    value={dateInputValue(shareLink.expires_at)}
                    onChange={(e) => {
                      const val = e.target.value;
                      immediateUpdate({
                        expires_at: val ? endOfDayISO(val) : null,
                      });
                    }}
                    className="w-[130px] rounded border border-border bg-bg-tertiary px-2 py-1 text-xs text-text-primary outline-none focus:border-accent/50 [color-scheme:auto]"
                  />
                </div>
              </div>

              <ToggleRow
                label={t("share.watermark")}
                description={t("share.watermarkHint")}
                checked={shareLink.show_watermark}
                onCheckedChange={(checked) =>
                  immediateUpdate({ show_watermark: checked })
                }
              />
            </Section>

            {/* Appearance — the same block the create dialog shows, minus the
                current-view copy: editing a saved link, there is no folder view
                on screen to copy from. An asset link gets only theme and accent. */}
            <Section
              title={t("share.appearance")}
              icon={<Paintbrush className="h-3.5 w-3.5" />}
              defaultOpen={false}
            >
              <ShareAppearanceFields
                appearance={appearance}
                kind={shareLink.asset_id ? "asset" : "collection"}
                onChange={updateAppearance}
              />
            </Section>
          </div>
        ) : (
          <ShareLinkActivityPanel token={token} />
        )}
      </div>

      {/* Bottom action buttons */}
      <div className="border-t border-border p-3 shrink-0 flex items-center gap-2">
        <button
          onClick={() => window.open(shareUrl, "_blank")}
          className="flex-1 inline-flex items-center justify-center gap-2 rounded-lg bg-accent px-3 py-2 text-sm font-medium text-text-inverse hover:bg-accent/90 transition-colors"
        >
          <ExternalLink className="h-4 w-4" />
          {t('share.openShareLink')}
        </button>
        <CopyLinkButton text={shareUrl} />
      </div>
    </>
  );
}

// ─── Legacy default export (kept for backward compat, now delegates) ────────

export function ShareLinkDetail({
  token,
  projectId,
  onBack,
  frontendUrl,
}: ShareLinkContentProps) {
  return (
    <ShareLinkContent
      token={token}
      projectId={projectId}
      onBack={onBack}
      frontendUrl={frontendUrl}
    />
  );
}
