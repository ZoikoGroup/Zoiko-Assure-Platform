// Server-side pagination of the organisation lists (T3): lib/pagedList.ts (imported as the screens import it), and in
// source the hook (lib/usePagedList.ts), the pager (components/ui.tsx ListPager) and the screens that read a page at a
// time. Node's built-in runner (Node 22.18 or later strips the TypeScript types). From frontend/:
//     node --test lib/pagedList.test.mjs
// The contract is read from the backend's own source (backend/app/pagination.py and the list routes), so a change there
// fails here instead of on screen. Components (.tsx) and React hooks cannot run here, so their wiring is checked in their
// source. Nothing is written and no request is made.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  FIRST_PAGE, PAGE_SIZE, RESTARTED_NOTICE, asPage, cursorRefusal, hasPages, nextPage, pageCursor, pageIndex, pagePath,
  pageSummary, previousPage, summaryText,
} from "./pagedList.ts";

const FRONTEND = fileURLToPath(new URL("..", import.meta.url));
const read = (p) => readFileSync(path.join(FRONTEND, p), "utf8").replace(/\r\n/g, "\n");  // CRLF working copies
const PAGINATION = read("../backend/app/pagination.py");
const HOOK = read("lib/usePagedList.ts");
const UI = read("components/ui.tsx");

/** A route's source: its decorator, signature and body, up to the next route, function or class. */
function route(file, decorator) {
  const src = read(`../backend/app/routers/${file}`);
  const start = src.indexOf(decorator);
  assert.ok(start >= 0, `${decorator} not found in ${file}`);
  const def = src.indexOf("\ndef ", start);
  const end = src.slice(def + 1).search(/\n(?:@router\.|def |class )/);
  return src.slice(start, end < 0 ? undefined : def + 1 + end);
}

/* ------------------------------------------------------------------ addresses */
test("a page's address keeps the list's filters and adds the page size, the total and the cursor", () => {
  assert.equal(pagePath("/exceptions", null), `/exceptions?limit=${PAGE_SIZE}&include_total=true`);
  assert.equal(pagePath("/exceptions", "c1"), `/exceptions?limit=${PAGE_SIZE}&include_total=true&cursor=c1`);
  assert.equal(pagePath("/actors?q=a+b&role=CCO&status=ACTIVE", "c2", 10), "/actors?q=a+b&role=CCO&status=ACTIVE&limit=10&include_total=true&cursor=c2");
  // A repeated filter stays repeated (the cursor is bound to it), and a cursor is sent as given.
  assert.equal(pagePath("/fact-requests?status=OPEN&status=IN_PROGRESS", "a/b+c="),
    `/fact-requests?status=OPEN&status=IN_PROGRESS&limit=${PAGE_SIZE}&include_total=true&cursor=a%2Fb%2Bc%3D`);
  // Page parameters already in the path are replaced, never sent twice.
  assert.equal(pagePath("/packages?limit=3&cursor=old&include_total=false", null), `/packages?limit=${PAGE_SIZE}&include_total=true`);
});

test("the page size is one the server serves (1 to LIST_PAGE_MAX)", () => {
  const [, def, max] = PAGINATION.match(/^LIST_PAGE_DEFAULT, LIST_PAGE_MAX = (\d+), (\d+)$/m).map(Number);
  assert.ok(PAGE_SIZE >= 1 && PAGE_SIZE <= max, `${PAGE_SIZE} within 1..${max}`);
  assert.ok(def >= 1 && def <= max);
  assert.match(PAGINATION, /^PageLimit = Annotated\[int \| None, Query\(ge=1, le=LIST_PAGE_MAX\)\]$/m);
});

/* ------------------------------------------------------------------ the walk */
test("pages are walked in order: next with the page's next_cursor, previous with the cursor it was read with", () => {
  assert.equal(pageIndex(FIRST_PAGE), 0);
  assert.equal(pageCursor(FIRST_PAGE), null);
  const two = nextPage(FIRST_PAGE, "c2");
  const three = nextPage(two, "c3");
  assert.deepEqual([pageIndex(two), pageCursor(two)], [1, "c2"]);
  assert.deepEqual([pageIndex(three), pageCursor(three)], [2, "c3"]);
  assert.deepEqual(previousPage(three), two);
  assert.deepEqual(previousPage(two), FIRST_PAGE);
  assert.equal(previousPage(FIRST_PAGE), FIRST_PAGE, "nothing before the first page");
  assert.equal(nextPage(three, null), three, "no next_cursor: no next page");
  assert.equal(nextPage(three, ""), three);
  assert.deepEqual(FIRST_PAGE.cursors, [null], "the walk is never changed in place");
  assert.deepEqual(two.cursors, [null, "c2"]);
});

/* ------------------------------------------------------------------ the summary */
test("the summary says which rows of the whole list are shown, and how many pages it has", () => {
  assert.deepEqual(pageSummary(0, 25, 25, 112), { page: 1, pages: 5, from: 1, to: 25, total: 112 });
  assert.deepEqual(pageSummary(1, 25, 25, 112), { page: 2, pages: 5, from: 26, to: 50, total: 112 });
  assert.deepEqual(pageSummary(4, 12, 25, 112), { page: 5, pages: 5, from: 101, to: 112, total: 112 });
  assert.deepEqual(pageSummary(0, 0, 25, 0), { page: 1, pages: 1, from: 0, to: 0, total: 0 }, "an empty list");
  assert.deepEqual(pageSummary(0, 25, 25, 25), { page: 1, pages: 1, from: 1, to: 25, total: 25 }, "exactly one page");
  // A total counted when the page was read is never shown as fewer rows than those already walked past.
  assert.deepEqual(pageSummary(2, 25, 25, 40), { page: 3, pages: 3, from: 51, to: 75, total: 75 });
  // No total (a server that did not count): the page and its rows only.
  assert.deepEqual(pageSummary(2, 10, 25, undefined), { page: 3, pages: null, from: 51, to: 60, total: null });
  assert.deepEqual(pageSummary(2, 10, 25, Number.NaN), { page: 3, pages: null, from: 51, to: 60, total: null });
});

test("the summary in words", () => {
  assert.equal(summaryText(pageSummary(1, 25, 25, 112)), "Page 2 of 5 · Showing 26–50 of 112");
  assert.equal(summaryText(pageSummary(0, 0, 25, 0)), "Page 1 of 1");
  assert.equal(summaryText(pageSummary(2, 10, 25, null)), "Page 3 · Showing 51–60");
});

test("the pager is shown only for a list of more than one page", () => {
  assert.equal(hasPages(0, pageSummary(0, 7, 25, 7), null), false, "one short page: no pager");
  assert.equal(hasPages(0, pageSummary(0, 25, 25, 25), null), false);
  assert.equal(hasPages(0, pageSummary(0, 25, 25, 26), "c"), true);
  assert.equal(hasPages(0, pageSummary(0, 25, 25, null), "c"), true, "a next page, total unknown");
  assert.equal(hasPages(1, pageSummary(1, 0, 25, 25), null), true, "a later page, even emptied, keeps Previous");
});

/* ------------------------------------------------------------------ answers */
test("a page is the server's envelope; a bare list (a server without pages) is one page of every row", () => {
  const envelope = { items: [{ id: 1 }], page: { next_cursor: "n", has_more: true, limit: 1, total: 3 } };
  assert.equal(asPage(envelope), envelope);
  assert.deepEqual(asPage([{ id: 1 }, { id: 2 }]), { items: [{ id: 1 }, { id: 2 }], page: { next_cursor: null, has_more: false, limit: 2, total: 2 } });
  for (const v of [null, undefined, "x", 3, {}, { items: [] }, { items: "x", page: {} }, { detail: "x" }]) assert.equal(asPage(v), null, JSON.stringify(v));
});

test("a refused cursor is recognised by the server's own codes, and the walk starts again with a reason", () => {
  // backend/app/pagination.py: HTTPException(400, {"error": code, ...}), code invalid_cursor or cursor_expired; lib/api.ts
  // keeps the body's detail on the ApiError.
  assert.match(PAGINATION, /^def _invalid\(message: str, code: str = "invalid_cursor"\) -> HTTPException:\n\s+return HTTPException\(400, \{"error": code, "message": message\}\)$/m);
  assert.match(PAGINATION, /raise _invalid\("The cursor has expired\. Start again from the first page\.", "cursor_expired"\)/);
  assert.equal(cursorRefusal({ status: 400, detail: { error: "invalid_cursor", message: "x" } }), "invalid_cursor");
  assert.equal(cursorRefusal({ status: 400, detail: { error: "cursor_expired" } }), "cursor_expired");
  for (const e of [{ status: 400, detail: { error: "other" } }, { status: 422, detail: { error: "invalid_cursor" } }, { status: 400, detail: "invalid_cursor" },
    { status: 0 }, new Error("invalid_cursor"), null, undefined, "x"]) assert.equal(cursorRefusal(e), null, JSON.stringify(e));
  assert.match(RESTARTED_NOTICE.cursor_expired, /first page/);
  assert.match(RESTARTED_NOTICE.invalid_cursor, /first page/);
});

/* ------------------------------------------------------------------ the hook (source) */
test("the hook: other filters start again at page 1; rows are never shown as another page's; refusals restart", () => {
  // A new path (another list, other filters) starts again at the first page, with no notice.
  assert.match(HOOK, /const current: State = state\.path === path \? state : \{ path, at: FIRST_PAGE, notice: null \};\n\s+if \(state\.path !== path\) setState\(current\);/);
  assert.match(HOOK, /const address = path \? pagePath\(path, pageCursor\(current\.at\), size\) : null;\n\s+const read = useApi<unknown>\(address\);/);
  // An answer is marked with the page it was read for only once settled (then it is the current address's).
  assert.match(HOOK, /if \(read\.data && typeof read\.data === "object" && !read\.loading && address && !marks\.has\(read\.data\)\) \{\n\s+marks\.set\(read\.data, \{ address, index \}\);/);
  assert.match(HOOK, /const onPage = !!shown && mark!\.address === address;/);
  // Next uses the next_cursor of the page on screen, only once it is the page asked for and nothing is loading.
  assert.match(HOOK, /const canNext = onPage && !busy && !!nextCursor;/);
  assert.match(HOOK, /const canPrevious = index > 0 && !busy;/);
  // A move applies to the page it was asked from, so a double press moves one page.
  assert.match(HOOK, /setState\(\(s\) => \(s\.path === path && pageIndex\(s\.at\) === from \? \{ path, at: to\(s\.at\), notice: null \} : s\)\);/);
  // A refused cursor restarts at the first page with a reason, and its error is not shown meanwhile.
  assert.match(HOOK, /const refusal = index > 0 \? cursorRefusal\(read\.error\) : null;/);
  assert.match(HOOK, /if \(refusal\) setState\(\(s\) => \(s\.path === path \? \{ path, at: FIRST_PAGE, notice: RESTARTED_NOTICE\[refusal\] \} : s\)\);/);
  assert.match(HOOK, /error: refusal \? null : read\.error,/);
  // A later page emptied by a change steps back; a local update applies only to the page on screen.
  assert.match(HOOK, /const emptied = onPage && !busy && !read\.error && index > 0 && shown!\.items\.length === 0;/);
  assert.match(HOOK, /if \(!onPage\) \{ void read\.reload\(\); return; \}/);
  // restart(): the first page read again from the server (a fresh read when it is already the page shown).
  assert.match(HOOK, /if \(index === 0\) \{ setState\(\(s\) => \(s\.notice \? \{ \.\.\.s, notice: null \} : s\)\); void read\.reload\(\); \}\n\s+else setState\(\{ path, at: FIRST_PAGE, notice: null \}\);/);
  // The total is the server's count with the page on screen; no list is downloaded to count it.
  assert.match(HOOK, /total: summary\?\.total \?\? undefined,/);
});

/* ------------------------------------------------------------------ the pager (source) */
test("the pager: a labelled navigation, an announced position, and buttons that keep focus", () => {
  const pager = UI.slice(UI.indexOf("export function ListPager("), UI.indexOf("export function pagerFooter("));
  assert.match(pager, /<nav aria-label=\{`\$\{label\} pages`\}/);
  assert.match(pager, /<p role="status"/, "the page reached is announced");
  // While a page loads it says so; a page that failed is named (its error is shown above, and Previous leads back).
  assert.match(pager, /\{pager\.busy \? `Loading page \$\{pager\.loadingPage\}…` : pager\.summary \? summaryText\(pager\.summary\) : `Page \$\{pager\.loadingPage\} could not be read`\}/);
  // Never `disabled` (which drops keyboard focus when the last page arrives): aria-disabled, and a press does nothing.
  assert.doesNotMatch(pager, /\sdisabled=/);
  assert.match(pager, /aria-disabled=\{!pager\.canPrevious \|\| undefined\} onClick=\{go\(pager\.previous, pager\.canPrevious\)\}/);
  assert.match(pager, /aria-disabled=\{!pager\.canNext \|\| undefined\} onClick=\{go\(pager\.next, pager\.canNext\)\}/);
  assert.match(pager, /const go = \(step: \(\) => void, allowed: boolean\) => \(\) => \{ if \(allowed\) \{ moved\.current = true; step\(\); \} \};/);
  assert.match(pager, /Previous<span className="sr-only"> page<\/span>/);
  assert.match(pager, /Next<span className="sr-only"> page<\/span>/);
  assert.match(pager, /prefers-reduced-motion: reduce/, "the list is brought into view without motion when motion is reduced");
  // A short list keeps its card as it was: no footer unless there is a page to move to or a notice.
  assert.match(UI, /return list\.pager\.visible \|\| list\.notice \? <ListPager pager=\{list\.pager\} label=\{label\} notice=\{list\.notice\} \/> : undefined;/);
  // Rows of a page being replaced stay, dimmed and marked busy.
  assert.match(UI, /<div data-za-table aria-busy=\{busy \|\| undefined\}/);
});

/* ------------------------------------------------------------------ the screens (source) */
// Each screen that lists one of these reads it a page at a time, never whole: [file, list path, pager label].
const SCREENS = [
  ["app/governance/page.tsx", "/exceptions", "Exceptions"],
  ["app/governance/page.tsx", "/compensations", "Compensations"],
  ["app/governance/page.tsx", "/issues", "Issues"],
  ["app/governance/page.tsx", "/risk-acceptances", "Risk acceptances"],
  ["components/evidence/IpeChecks.tsx", "/ipe/anomalies", "IPE anomalies"],
  ["components/evidence/SourceRuns.tsx", "/ipe/source-runs", "Source runs"],
  ["app/entities/page.tsx", "/org/subjects", "Subjects"],
  ["components/audit-reporting/AuditPackages.tsx", "/packages", "Packages"],
  ["app/fact-requests/page.tsx", "/fact-requests", "Fact requests"],
];

test("each converted screen reads its list a page at a time, with a pager, and never downloads it whole", () => {
  for (const [file, list, label] of SCREENS) {
    const src = read(file);
    const esc = list.replace(/[/-]/g, (c) => `\\${c}`);
    assert.match(src, new RegExp(`usePagedList<\\w+>\\("${esc}"\\)`), `${file} pages ${list}`);
    assert.doesNotMatch(src, new RegExp(`useApi<[^>]*>\\(\\s*"${esc}"`), `${file} no longer reads ${list} whole`);
    assert.match(src, new RegExp(`footer=\\{pagerFooter\\((list|runs), "${label}"\\)\\}|pagerFooter\\(list, "${label}"\\)`), `${file} shows the pager for ${list}`);
  }
  const directory = read("app/admin/users/page.tsx");
  assert.match(directory, /usePagedList<DirectoryRow>\(`\/actors\$\{query \? `\?\$\{query\}` : ""\}`\)/);
  assert.match(directory, /footer=\{pagerFooter\(list, "Directory"\)\}/);
});

test("loading, empty and error states: a skeleton until the first page, the empty state, the error, busy rows between pages", () => {
  for (const file of ["app/governance/page.tsx", "components/evidence/IpeChecks.tsx", "components/audit-reporting/AuditPackages.tsx", "app/fact-requests/page.tsx"]) {
    const src = read(file);
    assert.match(src, /empty=\{data\?\.length === 0\} loading=\{!data && !error\} busy=\{!!data && !list\.onPage\}/, file);
    assert.match(src, /<ErrorBox error=\{error/, file);
  }
  assert.equal(read("app/governance/page.tsx").match(/busy=\{!!data && !list\.onPage\}/g)?.length, 4, "all four governance lists");
  const runs = read("components/evidence/SourceRuns.tsx");
  assert.match(runs, /empty=\{runs\.items\?\.length === 0\} loading=\{!runs\.items && !runs\.error\} busy=\{!!runs\.items && !runs\.onPage\}/);
  assert.match(runs, /<ErrorBox error=\{runs\.error\} \/>/);
  const entities = read("app/entities/page.tsx");
  assert.match(entities, /\{!data && !error && <Card><LoadingSkeleton rows=\{4\} \/><\/Card>\}/);
  assert.match(entities, /\{data\?\.length === 0 && \(/);
  assert.match(entities, /<ErrorBox error=\{error\} \/>/);
  assert.match(entities, /aria-busy=\{\(!!data && !list\.onPage\) \|\| undefined\}/);
  const directory = read("app/admin/users/page.tsx");
  assert.match(directory, /empty=\{rows\?\.length === 0\} loading=\{loading && !rows\}\n\s+busy=\{!!rows && !list\.onPage\}/);
  // Titles count the whole list, as the server counted it, never the rows of one page.
  for (const file of ["app/governance/page.tsx", "app/fact-requests/page.tsx"]) assert.doesNotMatch(read(file), /total=\{data(\?\.length| \? data\.length)/, file);
  assert.equal(read("app/governance/page.tsx").match(/total=\{list\.total\}/g)?.length, 4);
});

test("a change that adds a row reads the first page again; a decision re-reads the page on screen", () => {
  const gov = read("app/governance/page.tsx");
  assert.match(gov, /const restart = \(\) => \{ list\.restart\(\); tabCountsChanged\(\); \};/);
  assert.equal(gov.match(/(?<![.\w])restart\(\);/g)?.length, 2, "recorded, or perhaps recorded");
  assert.match(gov, /list\.setItems\(\(rows\) => rows\.map\(\(r\) => \(r\.issue_id === result\.issue_id \? result : r\)\)\);/);
  const pkgs = read("components/audit-reporting/AuditPackages.tsx");
  assert.equal(pkgs.match(/\brestart\(\);/g)?.length, 2);
  const entities = read("app/entities/page.tsx");
  assert.match(entities, /onRefresh=\{list\.restart\}/);
  assert.match(entities, /onDone=\{\(message\) => \{ setOpen\(false\); setSaved\(message\); list\.restart\(\); \}\}/);
  assert.match(read("components/evidence/IpeChecks.tsx"), /toast\(`Disposition \$\{code\} recorded\.`, "good"\); reload\(\); tabCountsChanged\(\);/);
});

test("My Work counts the open fact requests on the server, with the list's own status filter", () => {
  const src = read("app/fact-requests/page.tsx");
  assert.match(src, /^const OPEN_FACT_REQUESTS = "\/fact-requests\?status=OPEN&status=IN_PROGRESS&limit=1&include_total=true";$/m);
  assert.match(src, /const open = useApi<unknown>\(OPEN_FACT_REQUESTS, \[\], \{ keepOnFailure: false \}\);/);
  assert.match(src, /const refresh = \(\) => \{ reload\(\); counts\.reload\(\); open\.reload\(\); \};/);
  assert.doesNotMatch(src, /\.filter\(\(r\) => \["OPEN", "IN_PROGRESS"\]/);
  // The statuses are the route's own.
  const statuses = read("../backend/app/routers/applicability.py").match(/^FactRequestStatus = Literal\[([^\]]*)\]$/m)[1];
  assert.deepEqual([...statuses.matchAll(/"(\w+)"/g)].map((m) => m[1]), ["OPEN", "IN_PROGRESS", "RESOLVED"]);
});

/* ------------------------------------------------------------------ the backend contract */
test("each list the screens page takes limit, cursor and include_total, and answers the envelope with page.total", () => {
  const routes = [
    ["assurance.py", '@router.get("/exceptions")'], ["assurance.py", '@router.get("/compensations")'],
    ["assurance.py", '@router.get("/issues")'], ["assurance.py", '@router.get("/risk-acceptances")'],
    ["integration.py", '@router.get("/ipe/anomalies")'], ["integration.py", '@router.get("/ipe/source-runs")'],
    ["core.py", '@router.get("/org/subjects")'], ["evidence.py", '@router.get("/packages")'],
    ["applicability.py", '@router.get("/fact-requests")'], ["core.py", '@router.get("/actors")'],
  ];
  for (const [file, decorator] of routes) {
    const src = route(file, decorator);
    assert.match(src, /limit: (pagination\.)?PageLimit = None/, decorator);
    assert.match(src, /cursor: (pagination\.)?PageCursor = None/, decorator);
    assert.match(src, /include_total: (pagination\.)?IncludeTotal = False/, decorator);
    assert.match(src, /total=pg\.count\(base\) if include_total else None/, decorator);
  }
  // page.total is added only when asked, so the envelope is otherwise unchanged.
  assert.match(PAGINATION, /\*\*\(\{"total": total\} if total is not None else \{\}\)\}\}/);
});
