"use client";

import * as React from "react";
import useSWR, { useSWRConfig } from "swr";
import { ChevronRight, HardDrive, Trash2 } from "lucide-react";
import { cn, formatBytes } from "@/lib/utils";
import { api } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { StorageBar } from "@/components/shared/storage-usage";
import {
  ActionBar,
  Bytes,
  Checkbox,
  ListFrame,
  ListState,
  Name,
  TD,
  TypedConfirmDialog,
} from "./admin-list";
import { useT } from "@/lib/i18n/use-t";
import type { MessageKey } from "@/lib/i18n/translate";
import type {
  AdminDeleteResponse,
  AdminPurgeResponse,
  StorageOverview,
  StorageProjectFiles,
  TrashOverview,
} from "@/types";

/**
 * What takes up the instance's storage, and the two ways to get it back.
 *
 * One line, one list, one button. A project row expands to its files, a file to
 * its versions, and a checkbox at any level puts that thing in the trash, which
 * is a second list behind one link. A row's figure is everything that thing
 * costs, transcode output included, which is what gets freed when it goes.
 *
 * Both dangerous actions are gated here and again on the server, and each is
 * deliberate about which it is: delete puts things in the trash for the
 * retention window, purge destroys them now, and nothing here can do the
 * second to something that has not been through the first.
 */

/** A percentage of `max`, where a zero or missing maximum means an empty bar. */
function share(bytes: number, max: number): number {
  return max > 0 ? (bytes / max) * 100 : 0;
}

/** Everything currently ticked, across the three levels a selection can span. */
type Selection = {
  projects: Set<string>;
  assets: Set<string>;
  versions: Set<string>;
};

const EMPTY: Selection = { projects: new Set(), assets: new Set(), versions: new Set() };

function toggleIn(set: Set<string>, id: string): Set<string> {
  const next = new Set(set);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return next;
}

function selectionSize(s: Selection): number {
  return s.projects.size + s.assets.size + s.versions.size;
}

/** The message the server sent back, or a usable fallback. */
function reason(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

/**
 * The HTTP status of a failed request, where the client reported one.
 *
 * Read by duck typing rather than from `ApiError`, so the component keeps
 * working behind any client that reports a status, and a thrown `Error`
 * without one simply reads as undefined.
 */
function statusOf(err: unknown): number | undefined {
  return typeof err === "object" && err !== null && "status" in err
    ? (err as { status?: number }).status
    : undefined;
}

/** The figure above which the server asks for the typed phrase. */
const CONFIRM_ABOVE_BYTES = 10 * 1024 ** 3;

/** Days left of zero: the next cleanup pass takes the row, so it is past restoring. */
function expired(daysLeft: number | null): boolean {
  return daysLeft === 0;
}

/**
 * One line in the trash, whichever level it came from. `bytes` is null when a
 * parent is trashed too: those bytes are counted on the parent's row, and such
 * an entry has no restore and no permanent delete of its own either.
 *
 * `holder` is what has to come back first for a blocked entry, named per level:
 * "the project above it" is wrong for a version whose file is what is trashed.
 */
type TrashEntry = {
  key: string;
  what: string;
  where: string;
  daysLeft: number | null;
  blocked: boolean;
  holder: MessageKey | null;
  bytes: number | null;
  payload: Record<string, string[]>;
};

/**
 * What the one permanent-delete dialog is open for.
 *
 * "all" carries the count and the byte figure read when it opened, not live SWR
 * data. `revalidateOnFocus` is on, so switching window and back while a
 * colleague trashes a project moved both the text and the echo together, and
 * the server's check passed on figures nobody had read. The snapshot is what
 * makes that 409 happen.
 */
type PurgeTarget =
  | { kind: "one"; entry: TrashEntry }
  | { kind: "all"; count: number; bytes: number };


// ── the expanded levels ───────────────────────────────────────────────────────

function VersionRows({
  files,
  selection,
  onToggle,
}: {
  files: StorageProjectFiles;
  selection: Selection;
  onToggle: (level: keyof Selection, id: string) => void;
}) {
  const t = useT();
  const largest = files.assets[0]?.total_bytes ?? 0;
  const [open, setOpen] = React.useState<Set<string>>(new Set());

  if (files.assets.length === 0) {
    return (
      <p className="px-4 py-2 text-xs text-text-tertiary">
        {t("admin.storage.nothingInProject")}
      </p>
    );
  }

  return (
    <ul className="divide-y divide-border border-t border-border">
      {files.assets.map((asset) => {
        const expanded = open.has(asset.asset_id);
        const assetChosen = selection.assets.has(asset.asset_id);
        const biggestVersion = asset.versions[0]?.total_bytes ?? 0;
        return (
          <li key={asset.asset_id}>
            <div className="flex items-center gap-3 py-2 pl-10 pr-4">
              <Checkbox
                checked={assetChosen}
                onChange={() => onToggle("assets", asset.asset_id)}
                label={t("admin.storage.select", { name: asset.name })}
              />
              <button
                type="button"
                aria-expanded={expanded}
                onClick={() => setOpen((s) => toggleIn(s, asset.asset_id))}
                className="flex min-w-0 flex-1 items-center gap-1.5 rounded text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
              >
                <ChevronRight
                  className={cn(
                    "h-3.5 w-3.5 shrink-0 text-text-tertiary transition-transform",
                    expanded && "rotate-90",
                  )}
                />
                <span className="min-w-0 flex-1">
                  <Name title={asset.name}>{asset.name}</Name>
                </span>
              </button>
              <span className="w-[22%] shrink-0">
                <StorageBar
                  pct={share(asset.total_bytes, largest)}
                  label={`${asset.name}: ${formatBytes(asset.total_bytes)}`}
                />
              </span>
              <span className="w-24 shrink-0">
                <Bytes>{formatBytes(asset.total_bytes)}</Bytes>
              </span>
            </div>

            {expanded && (
              <ul className="bg-bg-tertiary/40">
                {asset.versions.map((v) => {
                  // The newest version only goes with the whole file. Ticking it
                  // on its own would quietly demote the file to an older cut, so
                  // the box is held shut until the file itself is ticked, and
                  // the row says why rather than failing at the server.
                  const locked = v.is_latest && !assetChosen;
                  return (
                    <li
                      key={v.version_id}
                      className="flex items-center gap-3 py-1.5 pl-[4.5rem] pr-4"
                    >
                      <Checkbox
                        checked={selection.versions.has(v.version_id) || assetChosen}
                        disabled={locked || assetChosen}
                        onChange={() => onToggle("versions", v.version_id)}
                        label={t("admin.storage.selectVersion", { number: v.version_number, name: asset.name })}
                      />
                      <span className="min-w-0 flex-1 truncate text-xs text-text-secondary">
                        {t("admin.storage.version", { number: v.version_number })}
                        {locked && (
                          <span className="text-text-tertiary">
                            {" "}
                            {t("admin.storage.newestLocked")}
                          </span>
                        )}
                      </span>
                      <span className="w-[22%] shrink-0">
                        <StorageBar
                          pct={share(v.total_bytes, biggestVersion)}
                          label={t("admin.storage.versionSize", { number: v.version_number, size: formatBytes(v.total_bytes) })}
                        />
                      </span>
                      <span className="w-24 shrink-0 text-right text-xs tabular-nums text-text-tertiary">
                        {formatBytes(v.total_bytes)}
                      </span>
                    </li>
                  );
                })}
              </ul>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function ProjectFiles({
  projectId,
  selection,
  onToggle,
}: {
  projectId: string;
  selection: Selection;
  onToggle: (level: keyof Selection, id: string) => void;
}) {
  const t = useT();
  const { data, isLoading, error } = useSWR<StorageProjectFiles>(
    `/admin/storage/projects/${projectId}`,
    (key: string) => api.get<StorageProjectFiles>(key),
  );

  if (isLoading) {
    return <div className="m-3 h-8 animate-pulse rounded bg-bg-tertiary" />;
  }
  if (error) {
    return (
      <p className="px-4 py-2 text-xs text-status-error">
        {reason(error, t("admin.storage.couldNotLoadProject"))}
      </p>
    );
  }
  if (!data) return null;
  return <VersionRows files={data} selection={selection} onToggle={onToggle} />;
}

// ── the trash ─────────────────────────────────────────────────────────────────

function TrashList({
  onChanged,
  onBack,
}: {
  onChanged: () => void;
  onBack: () => void;
}) {
  const t = useT();
  const { data, isLoading, error, mutate } = useSWR<TrashOverview>(
    "/admin/trash",
    (key: string) => api.get<TrashOverview>(key),
  );
  // One dialog for both permanent deletes: `null` closed, an entry for that one
  // row, a snapshot for the whole bin. Two dialogs meant two copies of the same
  // gate, which is how the two drift apart.
  const [purging, setPurging] = React.useState<PurgeTarget | null>(null);
  // Two places a refusal can belong: restore has no dialog, so its reason goes
  // above the list; a purge refusal belongs in the dialog that is still open,
  // and printing it in both put the same sentence on screen twice.
  const [failure, setFailure] = React.useState<string | null>(null);
  const [purgeFailure, setPurgeFailure] = React.useState<string | null>(null);

  const entries = React.useMemo<TrashEntry[]>(() => {
    if (!data) return [];
    return [
      ...data.projects.map((p) => ({
        key: `p-${p.project_id}`,
        what: p.name,
        where: t("admin.storage.whereProject"),
        daysLeft: p.days_left,
        blocked: false,
        holder: null,
        bytes: p.total_bytes,
        payload: { project_ids: [p.project_id] },
      })),
      ...data.assets.map((a) => ({
        key: `a-${a.asset_id}`,
        what: a.name,
        where: a.project_name,
        daysLeft: a.days_left,
        blocked: a.blocked_by_project,
        holder: "admin.storage.restoreProjectFirst" as const,
        bytes: a.total_bytes,
        payload: { asset_ids: [a.asset_id] },
      })),
      ...data.versions.map((v) => ({
        key: `v-${v.version_id}`,
        what: t("admin.storage.assetVersion", { name: v.asset_name, number: v.version_number }),
        where: v.project_name,
        daysLeft: v.days_left,
        blocked: v.blocked_by_parent,
        // Either the file or the project can be the one in the trash, and the
        // response does not say which, so the row names both rather than the
        // wrong one.
        holder: "admin.storage.restoreFileOrProjectFirst" as const,
        bytes: v.total_bytes,
        payload: { version_ids: [v.version_id] },
      })),
    ];
  }, [data, t]);

  const restore = async (payload: Record<string, string[]>) => {
    setFailure(null);
    try {
      const result = await api.post<{ skipped?: string[]; blocked_by_parent?: string[] }>("/admin/trash/restore", payload);
      const messages = [];
      if (result.skipped?.length) {
        messages.push(t("admin.storage.restoreSkipped", { count: result.skipped.length }));
      }
      if (result.blocked_by_parent?.length) {
        messages.push(t("admin.storage.restoreBlocked", { count: result.blocked_by_parent.length }));
      }
      setFailure(messages.join(" ") || null);
      await mutate();
      onChanged();
    } catch (err: unknown) {
      setFailure(reason(err, t("admin.storage.couldNotRestore")));
    }
  };

  /**
   * The one permanent delete, for a single row and for the whole bin alike.
   *
   * Both figures go back exactly as they were read, and the server refuses if
   * either has moved since. That is what makes the number in the dialog a
   * promise rather than a decoration, and it only works if a refusal is shown:
   * the 409s and "A cleanup pass is already running" used to look like a button
   * that did nothing. The list is refetched either way, so a page the server
   * called stale is a page that has caught up by the time it is read.
   */
  const purge = async (
    payload: Record<string, unknown>,
    itemCount: number,
    bytes: number,
    fallback: string,
  ) => {
    setPurgeFailure(null);
    setFailure(null);
    try {
      const result = await api.post<AdminPurgeResponse>("/admin/trash/purge", {
        ...payload,
        confirm_count: itemCount,
        confirm_bytes: bytes,
        confirm_text: "DELETE",
      });
      if (result.s3_failures > 0) {
        setFailure(t("admin.storage.s3Failures", { count: result.s3_failures }));
      }
    } catch (err: unknown) {
      const message = reason(err, fallback);
      const stale =
        (statusOf(err) === 409 && (/^Confirmation is for /.test(message) || message.includes("not in the trash"))) ||
        // Someone else emptied the bin while the dialog was open: nothing is left to confirm.
        (statusOf(err) === 400 && message === "The trash is empty.");
      if (stale) {
        setPurging(null);
        setFailure(message);
      } else {
        setPurgeFailure(message);
      }
      await mutate();
      // Retryable refusals stay in the dialog; stale figures close it above.
      throw err;
    }
    await mutate();
    onChanged();
  };


  return (
    <section className="space-y-3">
      <div className="flex items-center justify-between gap-3">
        <button
          type="button"
          onClick={onBack}
          className="text-sm text-text-secondary underline-offset-2 hover:text-text-primary hover:underline"
        >
          {t("admin.storage.backToStorage")}
        </button>
        {entries.length > 0 && (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setPurgeFailure(null);
              setPurging({
                kind: "all",
                count: entries.length,
                bytes: data?.total_bytes ?? 0,
              });
            }}
          >
            <Trash2 className="h-3.5 w-3.5" />
            {t("admin.storage.emptyTrash", { size: formatBytes(data?.total_bytes ?? 0) })}
          </Button>
        )}
      </div>

      {failure && <p className="text-sm text-status-error">{failure}</p>}

      {/* Said here because the delete dialog told the owner the share links
          stop working, which is true until the project comes back. */}
      {data && data.projects.length > 0 && (
        <p className="text-xs text-text-tertiary">
          {t("admin.storage.restoreNote")}
        </p>
      )}

      <ListState
        isLoading={isLoading}
        error={error}
        isEmpty={entries.length === 0}
        icon={Trash2}
        title={t("admin.storage.trashEmpty")}
        description={t("admin.storage.trashEmptyDescription")}
      >
        <ListFrame>
          <colgroup>
            <col />
            <col className="w-[22%]" />
            <col className="w-28" />
            <col className="w-24" />
            <col className="w-72" />
          </colgroup>
          <tbody>
            {entries.map((e) => (
              <tr key={e.key} className="border-b border-border last:border-0">
                <td className={cn(TD, "overflow-hidden")}>
                  <Name title={e.what}>{e.what}</Name>
                  {/* The reason used to live in the Restore button's tooltip,
                      which is nothing on a touch screen and nothing to a
                      glance. It belongs in the row. */}
                  {e.blocked && !expired(e.daysLeft) && e.holder && (
                    <span className="block text-2xs text-status-warning">
                      {t(e.holder)}
                    </span>
                  )}
                  {expired(e.daysLeft) && (
                    <span className="block text-2xs text-status-warning">
                      {t("admin.storage.pastWindow")}
                    </span>
                  )}
                </td>
                <td className={cn(TD, "truncate text-xs text-text-tertiary")}>{e.where}</td>
                <td className={cn(TD, "text-xs text-text-tertiary")}>
                  {e.daysLeft === null
                    ? t("admin.storage.keptUntilDeleted")
                    : t("admin.storage.daysLeft", { count: e.daysLeft })}
                </td>
                <td className={cn(TD, "text-right text-xs tabular-nums text-text-tertiary")}>
                  {/* A child of a trashed project prices nothing of its own:
                      those bytes are the project's figure. */}
                  {e.bytes === null ? "" : formatBytes(e.bytes)}
                </td>
                <td className={TD}>
                  {/* One row, right aligned: stacked buttons made every entry
                      twice as tall and the column ragged. Each button names its
                      own row, or a screen reader hears the same two words all
                      the way down the list. */}
                  <div className="flex items-center justify-end gap-1">
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label={t("admin.storage.restoreItem", { name: e.what })}
                      // Days left of zero answers 409: the window is over and
                      // the row is the collector's now.
                      disabled={e.blocked || expired(e.daysLeft)}
                      onClick={() => restore(e.payload)}
                    >
                      {t("admin.storage.restore")}
                    </Button>
                    {!e.blocked && (
                      <Button
                        variant="ghost"
                        size="sm"
                        aria-label={t("admin.storage.deletePermanentlyItem", { name: e.what })}
                        onClick={() => {
                          setPurgeFailure(null);
                          setPurging({ kind: "one", entry: e });
                        }}
                      >
                        {t("admin.storage.deletePermanently")}
                      </Button>
                    )}
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </ListFrame>
      </ListState>

      <TypedConfirmDialog
        // A stale refusal closes this from the parent. Remount so its typed
        // phrase cannot authorize the next snapshot when it is reopened.
        key={purging === null ? "closed" : "open"}
        open={purging !== null}
        onOpenChange={(open) => {
          if (!open) {
            setPurging(null);
            setPurgeFailure(null);
          }
        }}
        title={
          purging?.kind === "all"
            ? t("admin.storage.purgeAllTitle", { count: purging.count })
            : t("admin.storage.purgeOneTitle", { name: purging?.entry.what ?? "" })
        }
        description={
          // The figures the dialog opened with, not whatever has arrived since.
          t("admin.storage.purgeFrees", {
            size: formatBytes(
              (purging?.kind === "all" ? purging.bytes : purging?.entry.bytes) ?? 0,
            ),
          }) +
          (purging?.kind === "all"
            ? t("admin.storage.purgeAllDescription")
            : t("admin.storage.purgeOneDescription"))
        }
        // Typed at every size: the soft delete has a threshold because it comes
        // back, and nothing here does.
        requiredText="DELETE"
        prompt={t("admin.storage.typeDeleteColon")}
        confirmLabel={t("admin.storage.deletePermanently")}
        error={purgeFailure}
        onConfirm={async () => {
          if (purging?.kind === "all") {
            await purge(
              { everything: true },
              purging.count,
              purging.bytes,
              t("admin.storage.couldNotEmptyTrash"),
            );
          } else if (purging) {
            await purge(
              purging.entry.payload,
              1,
              purging.entry.bytes ?? 0,
              t("admin.storage.couldNotDeleteForGood"),
            );
          }
          setPurging(null);
        }}
      />
    </section>
  );
}

// ── the tab ───────────────────────────────────────────────────────────────────

export function StorageTab() {
  const t = useT();
  const { data, isLoading, error, mutate } = useSWR<StorageOverview>(
    "/admin/storage",
    (key: string) => api.get<StorageOverview>(key),
  );
  const { data: trash, mutate: mutateTrash } = useSWR<TrashOverview>(
    "/admin/trash",
    (key: string) => api.get<TrashOverview>(key),
  );
  const { mutate: revalidate, cache } = useSWRConfig();

  const [showTrash, setShowTrash] = React.useState(false);
  const [expanded, setExpanded] = React.useState<Set<string>>(new Set());
  const [selection, setSelection] = React.useState<Selection>(EMPTY);
  const [confirming, setConfirming] = React.useState(false);
  const [failure, setFailure] = React.useState<string | null>(null);
  // Set when the server answers 428. The thresholds below are a courtesy, and
  // this is what keeps the server the only authority: a selection the dialog
  // thought was small enough gets the field and stays open, rather than asking
  // for a word typed somewhere that does not exist.
  const [phraseRequired, setPhraseRequired] = React.useState(false);

  const projects = React.useMemo(() => data?.projects ?? [], [data]);
  const largest = projects[0]?.total_bytes ?? 0;
  const summary = data?.summary;
  const retentionDays = summary?.retention_days ?? 30;
  const chosen = selectionSize(selection);
  const trashCount =
    (trash?.projects.length ?? 0) + (trash?.assets.length ?? 0) + (trash?.versions.length ?? 0);

  // Only projects can be priced from this list; files and versions are inside
  // a response the summary does not carry. The dialog therefore names the
  // number of items always and the size only when it can stand behind it,
  // rather than quoting a figure that silently omits the rest.
  const projectBytes = projects
    .filter((p) => selection.projects.has(p.project_id))
    .reduce((sum, p) => sum + p.total_bytes, 0);
  const onlyProjects = selection.assets.size === 0 && selection.versions.size === 0;

  const toggle = (level: keyof Selection, id: string) =>
    setSelection((s) => ({ ...s, [level]: toggleIn(s[level], id) }));

  // The thresholds the server applies, mirrored so the dialog can ask first,
  // plus whatever the server has already refused for. Files and versions are
  // priced inside a response this list does not carry, so their size cannot be
  // mirrored at all: a 428 is what asks for the phrase there.
  const needsPhrase =
    phraseRequired ||
    selection.projects.size > 1 ||
    (onlyProjects && projectBytes > CONFIRM_ABOVE_BYTES);

  const refresh = async (prune = false) => {
    // Include previously opened lists even when collapsed: their checkboxes
    // can still be selected when another admin removes one of those rows.
    const fileKeys = new Set([
      ...[...expanded].map((id) => `/admin/storage/projects/${id}`),
      ...[...cache.keys()].filter((key) => key.startsWith("/admin/storage/projects/")),
    ]);
    const [fresh, , ...fileLists] = await Promise.all([
      mutate(),
      mutateTrash(),
      ...[...fileKeys].map(async (key) => {
        const previous = cache.get(key)?.data as StorageProjectFiles | undefined;
        try {
          return await revalidate<StorageProjectFiles>(key, api.get<StorageProjectFiles>(key), { revalidate: false });
        } catch (err: unknown) {
          // A missing project confirms its selected children are gone. Keep
          // cached rows only when the refresh failed without that evidence.
          if (statusOf(err) === 404) return undefined;
          return previous;
        }
      }),
    ]);
    if (prune) {
      const projectIds = new Set(fresh?.projects.map((p) => p.project_id));
      const assetIds = new Set(fileLists.flatMap((list) => list?.assets.map((a) => a.asset_id) ?? []));
      const versionIds = new Set(fileLists.flatMap((list) => list?.assets.flatMap((a) => a.versions.map((v) => v.version_id)) ?? []));
      setSelection((current) => ({
        projects: fresh ? new Set([...current.projects].filter((id) => projectIds.has(id))) : current.projects,
        assets: new Set([...current.assets].filter((id) => assetIds.has(id))),
        versions: new Set([...current.versions].filter((id) => versionIds.has(id))),
      }));
    }
  };

  const handleDelete = async () => {
    setFailure(null);
    try {
      await api.post<AdminDeleteResponse>("/admin/delete", {
        project_ids: [...selection.projects],
        asset_ids: [...selection.assets],
        version_ids: [...selection.versions],
        confirm_count: chosen,
        confirm_text: needsPhrase ? "DELETE" : null,
      });
    } catch (err: unknown) {
      // A threshold refusal stays in the dialog. A conflict closes it and
      // refreshes the selection, with the reason above the list.
      if (statusOf(err) === 428) setPhraseRequired(true);
      setFailure(reason(err, t("admin.storage.couldNotDeleteSelection")));
      if (statusOf(err) === 409) {
        setConfirming(false);
        await refresh(true);
      }
      throw err;
    }
    setSelection(EMPTY);
    setPhraseRequired(false);
    void refresh();
  };

  if (showTrash) {
    return (
      <TrashList
        onChanged={refresh}
        onBack={() => {
          setShowTrash(false);
          void refresh();
        }}
      />
    );
  }

  return (
    <section className="space-y-4">
      {summary && (
        <div className="space-y-2">
          <p className="text-sm text-text-primary tabular-nums">
            {summary.capacity_bytes === null ? (
              // No limit configured means no capacity this app can learn, so
              // it says what is used and stops rather than inventing one.
              <>{t("admin.storage.used", { used: formatBytes(summary.used_bytes) })}</>
            ) : (
              <>
                {t("admin.storage.usedOf", { used: formatBytes(summary.used_bytes), capacity: formatBytes(summary.capacity_bytes) })}{" "}
                <span className="text-text-tertiary">
                  {t("admin.storage.free", { size: formatBytes(summary.free_bytes ?? 0) })}
                </span>
              </>
            )}
          </p>
          {summary.capacity_bytes !== null && (
            <StorageBar
              pct={share(summary.used_bytes, summary.capacity_bytes)}
              level={
                summary.used_bytes / summary.capacity_bytes >= 0.9
                  ? "critical"
                  : summary.used_bytes / summary.capacity_bytes >= 0.8
                    ? "warn"
                    : "ok"
              }
              label={t("admin.storage.usedOfLabel", { used: formatBytes(summary.used_bytes), capacity: formatBytes(summary.capacity_bytes) })}
            />
          )}
          {/* "Of which", not "plus": used is every committed byte the bucket
              still holds, the trash included, because that is what the upload
              limit blocks on. So the live rows plus this figure add up to the
              number above, and free is space the next upload really has. A
              trash holding rows but no bytes still needs its link. */}
          {(summary.trash_bytes > 0 || trashCount > 0) && (
            <p className="text-xs text-text-tertiary">
              {summary.trash_bytes > 0 ? (
                t.rich(
                  retentionDays > 0
                    ? "admin.storage.trashSummaryRetention"
                    : "admin.storage.trashSummaryKept",
                  {
                    size: formatBytes(summary.trash_bytes),
                    days: retentionDays,
                    trash: (
                      <button
                        key="trash"
                        type="button"
                        onClick={() => setShowTrash(true)}
                        className="underline underline-offset-2 hover:text-text-secondary"
                      >
                        {t("admin.storage.trashLink")}
                      </button>
                    ),
                  },
                )
              ) : (
                <button
                  type="button"
                  onClick={() => setShowTrash(true)}
                  className="underline underline-offset-2 hover:text-text-secondary"
                >
                  {t("admin.storage.trash")}
                </button>
              )}
            </p>
          )}
          {/* The figure is a floor until the backfill has run, and saying so is
              the difference between an incomplete number and a wrong one. */}
          {summary.unmeasured_files > 0 && (
            <p className="text-xs text-text-tertiary">
              {t("admin.storage.unmeasured", { count: summary.unmeasured_files })}
            </p>
          )}
        </div>
      )}

      {failure && !confirming && <p className="text-sm text-status-error">{failure}</p>}

      <ListState
        isLoading={isLoading}
        error={error}
        isEmpty={projects.length === 0}
        icon={HardDrive}
        title={t("admin.storage.nothingStored")}
        description={t("admin.storage.nothingStoredDescription")}
      >
        <ListFrame>
          <colgroup>
            <col className="w-10" />
            <col />
            <col className="w-[26%]" />
            <col className="w-28" />
          </colgroup>
          <tbody>
            {projects.map((p) => {
              const open = expanded.has(p.project_id);
              return (
                <React.Fragment key={p.project_id}>
                  <tr className="border-b border-border last:border-0 hover:bg-bg-tertiary/50 transition-colors">
                    <td className={TD}>
                      <Checkbox
                        checked={selection.projects.has(p.project_id)}
                        onChange={() => toggle("projects", p.project_id)}
                        label={t("admin.storage.select", { name: p.name })}
                      />
                    </td>
                    <td className={cn(TD, "overflow-hidden")}>
                      <button
                        type="button"
                        aria-expanded={open}
                        onClick={() => setExpanded((s) => toggleIn(s, p.project_id))}
                        className="flex w-full min-w-0 items-center gap-1.5 rounded text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      >
                        <ChevronRight
                          className={cn(
                            "h-3.5 w-3.5 shrink-0 text-text-tertiary transition-transform",
                            open && "rotate-90",
                          )}
                        />
                        {/* min-w-0 on the flex child, or a long name widens the
                            cell instead of being truncated inside it. */}
                        <span className="min-w-0 flex-1">
                          <Name title={p.name}>{p.name}</Name>
                        </span>
                      </button>
                    </td>
                    <td className={TD}>
                      <StorageBar
                        pct={share(p.total_bytes, largest)}
                        label={t("admin.storage.projectBarLabel", { name: p.name, size: formatBytes(p.total_bytes), largest: formatBytes(largest) })}
                      />
                    </td>
                    <td className={TD}>
                      <Bytes>{formatBytes(p.total_bytes)}</Bytes>
                    </td>
                  </tr>
                  {open && (
                    <tr className="border-b border-border last:border-0">
                      <td colSpan={4} className="p-0">
                        <ProjectFiles
                          projectId={p.project_id}
                          selection={selection}
                          onToggle={toggle}
                        />
                      </td>
                    </tr>
                  )}
                </React.Fragment>
              );
            })}
          </tbody>
        </ListFrame>
      </ListState>

      {data && data.project_count > projects.length && (
        <p className="text-xs text-text-tertiary">
          {t("admin.storage.showingLargest", { shown: projects.length, total: data.project_count })}
        </p>
      )}

      <ActionBar
        show={chosen > 0}
        label={
          onlyProjects && projectBytes > 0
            ? t("admin.storage.deleteCountSize", { count: chosen, size: formatBytes(projectBytes) })
            : t("admin.storage.deleteCount", { count: chosen })
        }
        onClick={() => {
          setFailure(null);
          setConfirming(true);
        }}
      />

      <TypedConfirmDialog
        key={confirming ? "open" : "closed"}
        open={confirming}
        onOpenChange={(open) => {
          setConfirming(open);
          if (!open) {
            setFailure(null);
            setPhraseRequired(false);
          }
        }}
        title={t("admin.storage.deleteItemsTitle", { count: chosen })}
        description={
          (onlyProjects && projectBytes > 0
            ? t("admin.storage.thatIs", { size: formatBytes(projectBytes) })
            : "") +
          // With the window switched off there is no number of days to name,
          // and "for 0 days" read as if the trash were pointless.
          (retentionDays > 0
            ? t("admin.storage.goToTrashFor", { days: retentionDays })
            : t("admin.storage.goToTrashKept")) +
          t("admin.storage.losesAccess")
        }
        requiredText={needsPhrase ? "DELETE" : null}
        // Names the threshold that actually tripped. One sentence for both read
        // "More than one project" at a single 200 GB project, which is the kind
        // of small lie that teaches people to stop reading dialogs.
        prompt={
          selection.projects.size > 1
            ? t("admin.storage.promptMultipleProjects")
            : onlyProjects && projectBytes > CONFIRM_ABOVE_BYTES
              ? t("admin.storage.promptOver10gb")
              : t("admin.storage.typeDelete")
        }
        confirmLabel={t("common.delete")}
        error={failure}
        onConfirm={handleDelete}
      />
    </section>
  );
}
