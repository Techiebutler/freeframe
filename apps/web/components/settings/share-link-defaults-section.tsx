"use client";

import * as React from "react";
import useSWR, { mutate } from "swr";

import { api } from "@/lib/api";
import { Input } from "@/components/ui/input";
import { ToggleRow } from "@/components/ui/setting-controls";
import { ShareAppearanceFields } from "@/components/projects/share-appearance-fields";
import { SavedMark, useSavedFlash } from "@/components/settings/saved-flash";
import {
  appearanceFromDefaults,
  resolveShareLinkDefaults,
} from "@/lib/share-link-defaults";
import { permissionForApprovals, permissionForComments, togglesFrom } from "@/lib/share-permission";
import type { InstanceSettings, ShareLinkAppearance, ShareLinkDefaults } from "@/types";

// The bounds the API enforces on a default expiry (ShareLinkDefaults).
const MIN_EXPIRY_DAYS = 1;
const MAX_EXPIRY_DAYS = 3650;

/**
 * Settings → Instance → Share link defaults (#704).
 *
 * What the create dialog starts a new share link on: comments and approvals,
 * downloads, an expiry in days, and the link's appearance without the accent
 * colour (the instance and project branding colour covers that). Every change
 * saves at once, as the rest of this tab does. Defaults are copied into a link
 * when it is created, so a change here leaves existing links alone; the text
 * under the heading says so.
 *
 * Every save sends the whole set, so the stored value is always complete. Two
 * quick changes can be in flight together; only the answer to the latest one
 * is applied, so a slower earlier answer cannot put an old value back.
 */
export function ShareLinkDefaultsSection() {
  const { data } = useSWR<InstanceSettings>("/instance/settings", () =>
    api.get<InstanceSettings>("/instance/settings"),
  );
  const saved = resolveShareLinkDefaults(data);

  // What the controls show: the value being saved while a save is in flight,
  // otherwise what the server last answered.
  const [pending, setPending] = React.useState<ShareLinkDefaults | null>(null);
  const shown = pending ?? saved;
  const [error, setError] = React.useState("");
  const [savedFlag, flashSaved] = useSavedFlash();
  const latest = React.useRef(0);

  // The expiry field is typed into, so it keeps its own text and saves on
  // blur or Enter, not on every keystroke.
  // It follows the saved value whenever that changes (a load, a save, a
  // reset), adjusted during render rather than in an effect.
  const savedExpiry = saved.expires_in_days ?? null;
  const [expiryText, setExpiryText] = React.useState(savedExpiry ? String(savedExpiry) : "");
  const [expiryFor, setExpiryFor] = React.useState(savedExpiry);
  if (expiryFor !== savedExpiry) {
    setExpiryFor(savedExpiry);
    setExpiryText(savedExpiry ? String(savedExpiry) : "");
  }

  const save = async (next: ShareLinkDefaults | null) => {
    const request = ++latest.current;
    setPending(next ?? resolveShareLinkDefaults(undefined));
    setError("");
    try {
      const updated = await api.put<InstanceSettings>("/instance/settings", {
        share_link_defaults: next,
      });
      if (request !== latest.current) return;
      mutate("/instance/settings", updated, { revalidate: false });
      flashSaved();
    } catch (err: unknown) {
      if (request !== latest.current) return;
      setError(err instanceof Error ? err.message : "Failed to save");
    } finally {
      if (request === latest.current) setPending(null);
    }
  };

  const change = (patch: Partial<ShareLinkDefaults>) => void save({ ...shown, ...patch });

  const changeAppearance = (patch: Partial<ShareLinkAppearance>) => {
    // The fields component hands over a full appearance patch; the accent is
    // never part of the defaults, so it is dropped here.
    const { accent_color: _accent, ...rest } = patch;
    void _accent;
    change({ appearance: { ...shown.appearance, ...rest } });
  };

  const commitExpiry = () => {
    const text = expiryText.trim();
    if (text === "") {
      if (savedExpiry !== null) change({ expires_in_days: null });
      return;
    }
    const days = Number(text);
    if (!Number.isInteger(days) || days < MIN_EXPIRY_DAYS || days > MAX_EXPIRY_DAYS) {
      setError(`Expiry must be a whole number of days from ${MIN_EXPIRY_DAYS} to ${MAX_EXPIRY_DAYS}, or empty for none.`);
      return;
    }
    if (days !== savedExpiry) change({ expires_in_days: days });
  };

  const toggles = togglesFrom(shown.permission);
  const disabled = !data;

  return (
    <section className="space-y-4" aria-labelledby="share-link-defaults-heading">
      <div className="flex items-center justify-between">
        <h3 id="share-link-defaults-heading" className="text-sm font-semibold text-text-primary">
          Share link defaults
        </h3>
        {savedFlag && <SavedMark />}
      </div>
      <p className="text-xs text-text-tertiary">
        What a new share link starts on. Anyone creating a link can still change any of it for
        that link. Changes here apply to links created from now on; existing links keep their
        settings.
      </p>

      <fieldset disabled={disabled} className="space-y-3 disabled:opacity-50">
        <ToggleRow
          label="Comments"
          checked={toggles.comments}
          onCheckedChange={(on) => change({ permission: permissionForComments(on) })}
        />
        <ToggleRow
          label="Approvals"
          checked={toggles.approvals}
          onCheckedChange={(on) => change({ permission: permissionForApprovals(on) })}
        />
        <ToggleRow
          label="Downloads"
          checked={shown.allow_download}
          onCheckedChange={(on) => change({ allow_download: on })}
        />

        <div className="flex items-center justify-between gap-3">
          <label htmlFor="share-default-expiry" className="text-sm text-text-secondary">
            Expires after (days)
          </label>
          <Input
            id="share-default-expiry"
            type="number"
            inputMode="numeric"
            min={MIN_EXPIRY_DAYS}
            max={MAX_EXPIRY_DAYS}
            placeholder="Never"
            value={expiryText}
            onChange={(e) => setExpiryText(e.target.value)}
            onBlur={commitExpiry}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                commitExpiry();
              }
            }}
            className="h-8 w-24 text-right"
          />
        </div>

        <div className="pt-3 border-t border-border">
          <ShareAppearanceFields
            appearance={appearanceFromDefaults(shown)}
            onChange={changeAppearance}
            showAccent={false}
          />
        </div>
      </fieldset>

      {error && <p className="text-xs text-status-error">{error}</p>}

      <button
        type="button"
        disabled={disabled}
        onClick={() => void save(null)}
        className="self-start rounded text-xs font-medium text-text-secondary transition-colors hover:text-text-primary focus:outline-none focus-visible:ring-1 focus-visible:ring-border-focus disabled:cursor-not-allowed disabled:opacity-50"
      >
        Reset to built-in defaults
      </button>
    </section>
  );
}
