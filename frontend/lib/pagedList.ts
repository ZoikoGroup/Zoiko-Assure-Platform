/* Server-side pagination of the organisation lists (T3): the pure part, kept free of React and of "@/" imports so that
   node --test can load it (lib/pagedList.test.mjs). lib/usePagedList.ts reads the pages; components/ui.tsx ListPager
   shows where the rows on screen sit in the whole list.

   The lists answer one page at a time when asked with `limit` or `cursor` (backend app/pagination.py, ZA-API-001 §04 and
   §11): { items, page: { next_cursor, has_more, watermark, limit, total } }, `total` only when asked (include_total). A
   cursor is opaque, signed, and bound to the list, the organisation, the filters and the page size, and it expires after
   an hour; a refused one answers 400 { error: "invalid_cursor" | "cursor_expired" }. Pages are therefore walked in order:
   the next page with the next_cursor of the page on screen, the previous one with the cursor it was read with. There is
   no jumping to page N. */

/** Rows a list screen shows at a time. The server's own default is 50 and its maximum 200 (LIST_PAGE_MAX). */
export const PAGE_SIZE = 25;

export type PageInfo = { next_cursor: string | null; has_more: boolean; limit: number; total?: number; watermark?: unknown };
export type Paged<T> = { items: T[]; page: PageInfo };

/** A page as the screen uses it. A bare array (a server that answered the whole list, without pages) is one page holding
 *  every row; anything else is not a page. */
export function asPage<T>(d: unknown): Paged<T> | null {
  if (Array.isArray(d)) return { items: d as T[], page: { next_cursor: null, has_more: false, limit: d.length, total: d.length } };
  if (!d || typeof d !== "object") return null;
  const { items, page } = d as { items?: unknown; page?: unknown };
  return Array.isArray(items) && page && typeof page === "object" ? (d as Paged<T>) : null;
}

/** The address of one page of `path`, which may carry the list's own filters (kept, repeated ones included, since the
 *  cursor is bound to them): the page size, include_total, and the cursor of every page after the first. */
export function pagePath(path: string, cursor: string | null, size: number = PAGE_SIZE): string {
  const at = path.indexOf("?");
  const base = at < 0 ? path : path.slice(0, at);
  const q = new URLSearchParams(at < 0 ? "" : path.slice(at + 1));
  for (const k of ["limit", "cursor", "include_total"]) q.delete(k);
  q.set("limit", String(size));
  q.set("include_total", "true");
  if (cursor) q.set("cursor", cursor);
  return `${base}?${q.toString()}`;
}

/** Where a walk stands: the cursor each page read so far was read with, the first page's being null. The last one is
 *  the page asked for now. */
export type Walk = { readonly cursors: readonly (string | null)[] };
export const FIRST_PAGE: Walk = { cursors: [null] };

/** The page asked for now, counted from 0. */
export const pageIndex = (w: Walk): number => w.cursors.length - 1;
/** The cursor the page asked for now is read with (null: the first page). */
export const pageCursor = (w: Walk): string | null => w.cursors[w.cursors.length - 1] ?? null;
/** The next page: read with the next_cursor of the page on screen. Without one there is no next page. */
export const nextPage = (w: Walk, nextCursor: string | null | undefined): Walk =>
  nextCursor ? { cursors: [...w.cursors, nextCursor] } : w;
/** The previous page: read again with the cursor it was read with before. */
export const previousPage = (w: Walk): Walk => (w.cursors.length > 1 ? { cursors: w.cursors.slice(0, -1) } : w);

export type PageSummary = {
  /** The page shown, counted from 1. */
  page: number;
  /** How many pages the whole list has, when its total is known. */
  pages: number | null;
  /** The first and last row shown, counted from 1 across the whole list (0 and 0 on an empty page). */
  from: number;
  to: number;
  /** The whole list's rows, when known. Never fewer than the rows already walked past. */
  total: number | null;
};

/** Where the `shown` rows of the page at `index` (from 0) sit in a list of `total` rows read `size` at a time. The total
 *  is counted when the page is read, so a row recorded since an earlier page was read can make it larger than the pages
 *  walked; it is never reported as smaller than the rows already passed. */
export function pageSummary(index: number, shown: number, size: number, total?: number | null): PageSummary {
  const before = index * size;
  const known = typeof total === "number" && Number.isFinite(total) ? Math.max(total, before + shown) : null;
  return {
    page: index + 1,
    pages: known === null ? null : Math.max(1, Math.ceil(known / size), index + 1),
    from: shown > 0 ? before + 1 : 0,
    to: before + shown,
    total: known,
  };
}

/** "Page 2 of 5 · Showing 26–50 of 112", in words a screen reader reads as such. */
export function summaryText(s: PageSummary): string {
  const of = s.pages === null ? `Page ${s.page}` : `Page ${s.page} of ${s.pages}`;
  if (s.to === 0) return of;
  return `${of} · Showing ${s.from}–${s.to}${s.total === null ? "" : ` of ${s.total}`}`;
}

/** Whether a list needs its pager: more than one page, or a page after the first (even one now emptied). */
export const hasPages = (index: number, s: PageSummary, nextCursor: string | null | undefined): boolean =>
  index > 0 || !!nextCursor || (s.pages ?? 1) > 1;

/** Why the server refused a page's cursor, if it did: the walk then starts again from the first page. */
export function cursorRefusal(e: unknown): "invalid_cursor" | "cursor_expired" | null {
  if (!e || typeof e !== "object" || (e as { status?: unknown }).status !== 400) return null;
  const detail = (e as { detail?: unknown }).detail;
  const code = detail && typeof detail === "object" ? (detail as { error?: unknown }).error : null;
  return code === "invalid_cursor" || code === "cursor_expired" ? code : null;
}

/** What the screen says after starting the walk again because a cursor was refused. */
export const RESTARTED_NOTICE = {
  cursor_expired: "The place in this list expired after an hour, so it is shown again from the first page.",
  invalid_cursor: "That page could no longer be read, so the list is shown again from the first page.",
} as const;
