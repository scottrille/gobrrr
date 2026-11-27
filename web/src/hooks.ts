import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, get } from "./api";

export interface Loaded<T> {
  data: T | null;
  error: string | null;
  /** Fetch again now, for example after a change. */
  refresh: () => void;
}

/**
 * Load a path and keep it fresh. Polls every `seconds`, pauses while the tab is hidden,
 * and keeps showing the last good data if a refresh fails.
 */
export function useLoad<T>(path: string | null, seconds = 15): Loaded<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  const current = useRef(path);

  useEffect(() => {
    current.current = path;
    if (path === null) return;
    let cancelled = false;
    const load = () => {
      if (document.hidden) return;
      get<T>(path)
        .then((result) => {
          if (cancelled || current.current !== path) return;
          setData(result);
          setError(null);
        })
        .catch((reason: unknown) => {
          if (cancelled) return;
          setError(
            reason instanceof ApiError
              ? reason.message
              : "Cannot reach gobrrr. Is `brrr serve` still running?",
          );
        });
    };
    load();
    const timer = window.setInterval(load, seconds * 1000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [path, seconds, tick]);

  // A new path must not briefly show the previous path's data.
  useEffect(() => setData(null), [path]);

  const refresh = useCallback(() => setTick((value) => value + 1), []);
  return { data, error, refresh };
}

/** The part of the address after '#', as path segments: "#/hypotheses/3" -> ["hypotheses", "3"]. */
export function useRoute(): string[] {
  const read = () => window.location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  const [route, setRoute] = useState(read);
  useEffect(() => {
    const onChange = () => setRoute(read());
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return route;
}

/** Runs an action that changes something, tracking whether it is in flight and how it failed. */
export function useAction(): {
  busy: boolean;
  failure: string | null;
  run: (action: () => Promise<unknown>, then?: () => void) => void;
  clear: () => void;
} {
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const run = useCallback((action: () => Promise<unknown>, then?: () => void) => {
    setBusy(true);
    setFailure(null);
    action()
      .then(() => then?.())
      .catch((reason: unknown) =>
        setFailure(reason instanceof Error ? reason.message : "That did not work."),
      )
      .finally(() => setBusy(false));
  }, []);
  return { busy, failure, run, clear: () => setFailure(null) };
}
