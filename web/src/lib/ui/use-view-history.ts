"use client";

import { useLayoutEffect, useRef, type RefObject } from "react";
import { usePlayerStore, type LibraryView } from "@/store/player-store";

interface SavedViewState {
  view: LibraryView;
  scrollTop: number;
  search: string;
}

interface ViewHistoryOptions {
  contentRef: RefObject<HTMLDivElement | null>;
  ready: boolean;
}

export function validView(value: unknown): value is LibraryView {
  if (typeof value !== "string" || value.length > 1000) return false;
  if (["library", "offline", "favorites", "playlists", "recap", "artists", "account"].includes(value)) return true;
  if (/^playlist:[a-zA-Z0-9_-]{1,200}$/.test(value)) return true;
  if (value.startsWith("artist:")) {
    try { return decodeURIComponent(value.slice(7)).trim().length > 0; }
    catch { return false; }
  }
  return false;
}

function isDetailView(view: LibraryView): boolean {
  return view.startsWith("artist:") || view.startsWith("playlist:");
}

function createEntryId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `entry-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function readHistoryScrollTop(state: unknown): number | undefined {
  if (!state || typeof state !== "object") return undefined;
  const value = (state as { vervfyScrollTop?: unknown }).vervfyScrollTop;
  return typeof value === "number" && Number.isFinite(value) ? Math.max(0, value) : undefined;
}

function readHistorySearch(state: unknown): string | undefined {
  if (!state || typeof state !== "object") return undefined;
  const value = (state as { vervfySearch?: unknown }).vervfySearch;
  return typeof value === "string" ? value : undefined;
}

function readHistoryEntryId(state: unknown): string | null {
  if (!state || typeof state !== "object") return null;
  const value = (state as { vervfyEntryId?: unknown }).vervfyEntryId;
  return typeof value === "string" && value.length > 0 ? value : null;
}

function readHistoryView(state: unknown): unknown {
  if (!state || typeof state !== "object") return undefined;
  return (state as { vervfyView?: unknown }).vervfyView;
}

function buildHistoryState(
  baseState: unknown,
  view: LibraryView,
  entryId: string,
  scrollTop: number,
  search: string,
) {
  const base = baseState && typeof baseState === "object" ? (baseState as Record<string, unknown>) : {};
  return {
    ...base,
    vervfyView: view,
    vervfyEntryId: entryId,
    vervfyScrollTop: Math.max(0, scrollTop),
    vervfySearch: search,
  };
}

/** Real browser entries let native back/forward and supported edge gestures work, preserving scroll and search state. */
export function useViewHistory({ contentRef, ready }: ViewHistoryOptions) {
  const view = usePlayerStore((state) => state.view);
  const entryStatesRef = useRef(new Map<string, SavedViewState>());
  const viewStatesRef = useRef(new Map<LibraryView, { scrollTop: number; search: string }>());
  const currentEntryIdRef = useRef<string>("");
  const pendingScrollRef = useRef<{ view: LibraryView; scrollTop: number } | null>(null);
  const readyRef = useRef(ready);

  useLayoutEffect(() => {
    readyRef.current = ready;
  }, [ready]);

  useLayoutEffect(() => {
    let restoring = false;
    const previousScrollRestoration = window.history.scrollRestoration;
    window.history.scrollRestoration = "manual";

    const readCurrentScrollTop = (activeView: LibraryView): number => {
      if (pendingScrollRef.current?.view === activeView) {
        return Math.max(0, pendingScrollRef.current.scrollTop);
      }
      if (readyRef.current && contentRef.current) {
        return Math.max(0, contentRef.current.scrollTop);
      }
      return entryStatesRef.current.get(currentEntryIdRef.current)?.scrollTop ?? 0;
    };

    const persistState = (activeView: LibraryView, scrollTop: number, search: string) => {
      const normalizedScroll = Math.max(0, scrollTop);
      if (currentEntryIdRef.current) {
        entryStatesRef.current.set(currentEntryIdRef.current, {
          view: activeView,
          scrollTop: normalizedScroll,
          search,
        });
      }
      if (!isDetailView(activeView)) {
        viewStatesRef.current.set(activeView, { scrollTop: normalizedScroll, search });
      }
    };

    const initialParam = new URL(window.location.href).searchParams.get("view");
    const initialView = validView(initialParam) ? initialParam : usePlayerStore.getState().view;
    const rawHistoryState = window.history.state;
    const matchesCurrentHistory = readHistoryView(rawHistoryState) === initialView;
    const existingEntryId = matchesCurrentHistory ? readHistoryEntryId(rawHistoryState) : null;
    const entryId = existingEntryId ?? createEntryId();
    const initialScrollTop = matchesCurrentHistory
      ? (entryStatesRef.current.get(entryId)?.scrollTop ?? readHistoryScrollTop(rawHistoryState) ?? 0)
      : 0;
    const initialSearch = matchesCurrentHistory
      ? (entryStatesRef.current.get(entryId)?.search ?? readHistorySearch(rawHistoryState) ?? usePlayerStore.getState().search)
      : usePlayerStore.getState().search;

    currentEntryIdRef.current = entryId;
    persistState(initialView, initialScrollTop, initialSearch);
    if (initialScrollTop > 0) {
      pendingScrollRef.current = { view: initialView, scrollTop: initialScrollTop };
    }

    const currentStore = usePlayerStore.getState();
    if (currentStore.view !== initialView || currentStore.search !== initialSearch) {
      restoring = true;
      usePlayerStore.setState({ view: initialView, search: initialSearch });
      restoring = false;
    }

    window.history.replaceState(
      buildHistoryState(rawHistoryState, initialView, entryId, initialScrollTop, initialSearch),
      "",
    );

    const unsubscribe = usePlayerStore.subscribe((state, previous) => {
      if (restoring) return;
      if (state.view === previous.view) {
        if (state.search !== previous.search) {
          persistState(state.view, readCurrentScrollTop(state.view), state.search);
        }
        return;
      }

      const outgoingScrollTop = readCurrentScrollTop(previous.view);
      persistState(previous.view, outgoingScrollTop, previous.search);
      window.history.replaceState(
        buildHistoryState(
          window.history.state,
          previous.view,
          currentEntryIdRef.current,
          outgoingScrollTop,
          previous.search,
        ),
        "",
      );

      const savedViewState = !isDetailView(state.view)
        ? viewStatesRef.current.get(state.view)
        : undefined;
      const nextScrollTop = savedViewState?.scrollTop ?? 0;
      const nextSearch = savedViewState?.search ?? "";

      const nextEntryId = createEntryId();
      currentEntryIdRef.current = nextEntryId;
      entryStatesRef.current.set(nextEntryId, {
        view: state.view,
        scrollTop: nextScrollTop,
        search: nextSearch,
      });
      pendingScrollRef.current = { view: state.view, scrollTop: nextScrollTop };

      const url = new URL(window.location.href);
      if (state.view === "library") url.searchParams.delete("view");
      else url.searchParams.set("view", state.view);
      window.history.pushState(
        buildHistoryState(window.history.state, state.view, nextEntryId, nextScrollTop, nextSearch),
        "",
        url,
      );

      if (state.search !== nextSearch) {
        restoring = true;
        usePlayerStore.setState({ search: nextSearch });
        restoring = false;
      }
    });

    const onBack = (event: PopStateEvent) => {
      const next =
        readHistoryView(event.state) ??
        new URL(window.location.href).searchParams.get("view") ??
        "library";
      if (!validView(next)) return;

      const outgoing = usePlayerStore.getState();
      const outgoingScrollTop = readCurrentScrollTop(outgoing.view);
      persistState(outgoing.view, outgoingScrollTop, outgoing.search);

      const incomingEntryId = readHistoryEntryId(event.state);
      const savedEntry = incomingEntryId ? entryStatesRef.current.get(incomingEntryId) : undefined;
      const historyScrollTop = readHistoryScrollTop(event.state);
      const historySearch = readHistorySearch(event.state);
      const fallbackView = !isDetailView(next) ? viewStatesRef.current.get(next) : undefined;

      const nextScrollTop = savedEntry?.scrollTop ?? historyScrollTop ?? fallbackView?.scrollTop ?? 0;
      const nextSearch = savedEntry?.search ?? historySearch ?? fallbackView?.search ?? "";

      const resolvedEntryId = incomingEntryId ?? createEntryId();
      currentEntryIdRef.current = resolvedEntryId;
      persistState(next, nextScrollTop, nextSearch);
      pendingScrollRef.current = { view: next, scrollTop: nextScrollTop };

      restoring = true;
      // Updating the store is synchronous; skip transitions when restoring to avoid a history loop.
      usePlayerStore.setState({ view: next, search: nextSearch });
      restoring = false;
    };

    const onPageHide = () => {
      const current = usePlayerStore.getState();
      const scrollTop = readCurrentScrollTop(current.view);
      persistState(current.view, scrollTop, current.search);
      window.history.replaceState(
        buildHistoryState(
          window.history.state,
          current.view,
          currentEntryIdRef.current,
          scrollTop,
          current.search,
        ),
        "",
      );
    };

    const content = contentRef.current;
    const onScroll = () => {
      if (!readyRef.current || pendingScrollRef.current || !content) return;
      const current = usePlayerStore.getState();
      persistState(current.view, content.scrollTop, current.search);
    };

    window.addEventListener("popstate", onBack);
    window.addEventListener("pagehide", onPageHide);
    content?.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      unsubscribe();
      window.removeEventListener("popstate", onBack);
      window.removeEventListener("pagehide", onPageHide);
      content?.removeEventListener("scroll", onScroll);
      if (window.history.scrollRestoration === "manual") {
        window.history.scrollRestoration = previousScrollRestoration;
      }
    };
  }, [contentRef]);

  useLayoutEffect(() => {
    if (!ready) return;
    const content = contentRef.current;
    const pending = pendingScrollRef.current;
    if (!content || !pending || pending.view !== view) return;
    pendingScrollRef.current = null;

    const target = Math.max(0, pending.scrollTop);
    content.scrollTop = target;
    if (target === 0) return;

    let cancelled = false;
    const cancel = () => { cancelled = true; };
    content.addEventListener("wheel", cancel, { passive: true, once: true });
    content.addEventListener("touchstart", cancel, { passive: true, once: true });
    content.addEventListener("pointerdown", cancel, { passive: true, once: true });
    window.addEventListener("keydown", cancel, { passive: true, once: true });

    const frame = window.requestAnimationFrame(() => {
      content.removeEventListener("wheel", cancel);
      content.removeEventListener("touchstart", cancel);
      content.removeEventListener("pointerdown", cancel);
      window.removeEventListener("keydown", cancel);
      if (cancelled || usePlayerStore.getState().view !== pending.view) {
        return;
      }
      const maxScroll = Math.max(0, content.scrollHeight - content.clientHeight);
      const clampedTarget = Math.min(target, maxScroll);
      content.scrollTop = clampedTarget;
    });

    return () => {
      cancelled = true;
      window.cancelAnimationFrame(frame);
      content.removeEventListener("wheel", cancel);
      content.removeEventListener("touchstart", cancel);
      content.removeEventListener("pointerdown", cancel);
      window.removeEventListener("keydown", cancel);
    };
  }, [contentRef, ready, view]);
}
