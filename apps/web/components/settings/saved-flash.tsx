"use client";

import * as React from "react";
import { Check } from "lucide-react";

/** A "Saved" flag that clears itself after 2s; a second save restarts the clock. */
export function useSavedFlash(): [boolean, () => void] {
  const [saved, setSaved] = React.useState(false);
  const timer = React.useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  React.useEffect(() => () => clearTimeout(timer.current), []);
  const flash = React.useCallback(() => {
    clearTimeout(timer.current);
    setSaved(true);
    timer.current = setTimeout(() => setSaved(false), 2000);
  }, []);
  return [saved, flash];
}

export function SavedMark() {
  return (
    <span className="inline-flex items-center gap-1 text-xs text-status-success">
      <Check className="h-3.5 w-3.5" />
      Saved
    </span>
  );
}
