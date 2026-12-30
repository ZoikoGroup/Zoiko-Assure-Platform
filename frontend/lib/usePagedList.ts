"use client";

/* One page of a server-paged organisation list at a time (T3), read through useApi: its previous and next pages, where the
   rows on screen sit in the whole list, and the list's total, counted by the server under the same filters as the rows
   (backend app/pagination.py ListPage). The pure part (addresses, the walk, the summary) is lib/pagedList.ts; the control
   is components/ui.tsx ListPager.

   - A new `path` (another list, other filters) starts again at the first page.
   - Rows are never shown as another page's: while the next page (or other filters) loads, the rows already on screen stay,
     marked busy, with the summary of the page they belong to, and every page control waits. A page that fails to load
     shows its error with no rows, and Previous leads back.
   - A cursor the server refuses (expired after an hour, or no longer valid) starts the walk again from the first page,
     and the screen says why (`notice`).
   - `reload()` reads the page on screen again (its own cursor); `restart()` reads the first page again, for after a
     change that adds a row, which may sort onto any page. A page emptied by a change steps back to the one before it.
   - `setItems` updates the rows of the page on screen locally (useApi setData), as a screen does with an answer it was
     given; while another page loads it reads instead. */

import { useEffect, useState } from "react";
import { useApi } from "@/lib/api";
import {
  FIRST_PAGE, PAGE_SIZE, RESTARTED_NOTICE, asPage, cursorRefusal, hasPages, nextPage, pageCursor, pageIndex, pagePath,
  pageSummary, previousPage, type PageSummary, type Walk,
} from "@/lib/pagedList";

/** What components/ui.tsx ListPager shows and does. */
export type PagerView = {
  /** Whether the list has more than one page (the control is left out otherwise). */
  visible: boolean;
  /** Where the rows on screen sit, once a page has loaded. */
  summary: PageSummary | null;
  /** A page is being read; `loadingPage` is the one asked for (from 1). */
  busy: boolean;
  loadingPage: number;
  canPrevious: boolean;
  canNext: boolean;
  previous: () => void;
  next: () => void;
};

type Mark = { address: string; index: number };
/** An answer as useApi holds it (each answer is a new object, so it can key a WeakMap). */
type Answer = object;
type State = { path: string | null; at: Walk; notice: string | null };

export function usePagedList<T>(path: string | null, size: number = PAGE_SIZE) {
  const [state, setState] = useState<State>({ path, at: FIRST_PAGE, notice: null });
  // The walk belongs to the list and filters it started on: another path starts again at the first page, with no notice.
  const current: State = state.path === path ? state : { path, at: FIRST_PAGE, notice: null };
  if (state.path !== path) setState(current);
  const index = pageIndex(current.at);
  const address = path ? pagePath(path, pageCursor(current.at), size) : null;
  const read = useApi<unknown>(address);

  // Which page each answer was read for. useApi keeps another view's answer (another page, other filters) on screen while
  // a new one loads, and a settled answer is always the current address's, so each answer is marked when it settles.
  const [marks] = useState(() => new WeakMap<Answer, Mark>());
  if (read.data && typeof read.data === "object" && !read.loading && address && !marks.has(read.data)) {
    marks.set(read.data, { address, index });
  }
  const mark = read.data && typeof read.data === "object" ? marks.get(read.data) : undefined;
  const shown = mark ? asPage<T>(read.data) : null;
  const onPage = !!shown && mark!.address === address;
  const shownIndex = mark?.index ?? index;
  const summary = shown ? pageSummary(shownIndex, shown.items.length, size, shown.page.total) : null;
  const nextCursor = shown?.page.next_cursor ?? null;
  const busy = read.loading;

  // A refused cursor: start again at the first page and say why. Its error is not shown meanwhile.
  const refusal = index > 0 ? cursorRefusal(read.error) : null;
  useEffect(() => {
    if (refusal) setState((s) => (s.path === path ? { path, at: FIRST_PAGE, notice: RESTARTED_NOTICE[refusal] } : s));
  }, [refusal, path]);
  // A page after the first that a change has emptied: step back to the page before it.
  const emptied = onPage && !busy && !read.error && index > 0 && shown!.items.length === 0;
  useEffect(() => {
    if (emptied) setState((s) => (s.path === path && pageIndex(s.at) === index ? { ...s, at: previousPage(s.at) } : s));
  }, [emptied, path, index]);

  // Each move applies to the page it was asked from, so a second press before the screen updates moves no further.
  const move = (from: number, to: (w: Walk) => Walk) =>
    setState((s) => (s.path === path && pageIndex(s.at) === from ? { path, at: to(s.at), notice: null } : s));
  const canNext = onPage && !busy && !!nextCursor;
  const canPrevious = index > 0 && !busy;
  const pager: PagerView = {
    visible: summary ? hasPages(shownIndex, summary, nextCursor) : index > 0,
    summary,
    busy,
    loadingPage: index + 1,
    canPrevious,
    canNext,
    previous: () => { if (canPrevious) move(index, previousPage); },
    next: () => { if (canNext) move(index, (w) => nextPage(w, nextCursor)); },
  };

  return {
    /** The rows on screen: this page's, or while another page or other filters load, those already shown. */
    items: shown ? shown.items : null,
    /** The whole list's rows under the same filters, as the server counted them with the page on screen. */
    total: summary?.total ?? undefined,
    error: refusal ? null : read.error,
    loading: busy,
    /** Whether the rows on screen are the page asked for now (not another page's, still on screen while it loads). */
    onPage,
    notice: current.notice,
    pager,
    reload: read.reload,
    restart: () => {
      if (index === 0) { setState((s) => (s.notice ? { ...s, notice: null } : s)); void read.reload(); }
      else setState({ path, at: FIRST_PAGE, notice: null });
    },
    setItems: (update: (rows: T[]) => T[]) => {
      if (!onPage) { void read.reload(); return; }
      read.setData((d: unknown) => { const p = asPage<T>(d); return p ? { ...p, items: update(p.items) } : d; });
    },
  };
}

export type PagedList<T> = ReturnType<typeof usePagedList<T>>;
