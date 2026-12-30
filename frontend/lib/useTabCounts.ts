"use client";

import { useEffect } from "react";
import { useApi } from "./api";
import { useAuth } from "./actor";
import SCREEN_ACCESS from "./screen-access.json";
import { HUB_TAB_COUNTS, onTabCountsChanged, tabCount, tabCountsPath, type TabCount, type TabCountsResponse, type TabSection } from "./tabCounts";

/* The permissions GET /dashboard/tab-counts is served to (lib/screen-access.json `panels.tab_counts`, generated from the
   backend guard): the read is made only for someone holding one of them, so opening a page never records a refusal. */
const READERS: readonly string[] = SCREEN_ACCESS.panels.tab_counts.perms;

/** The tab counts of `sections` for this page: one read when the page opens (GET /dashboard/tab-counts), again after
 *  tabCountsChanged(), and none for someone the read would refuse or when no section is asked for. While the read loads,
 *  after it failed, and for a section the server left out (its list is not served to the caller) a count is undefined,
 *  so nothing is shown (lib/tabCounts.ts). */
export function useTabCounts(sections: readonly TabSection[]): (section: TabSection) => TabCount | undefined {
  const { me } = useAuth();
  const allowed = READERS.some((p) => me?.permissions?.includes(p));
  const path = allowed && sections.length ? tabCountsPath(sections) : null;
  const { data, error, loading, reload } = useApi<TabCountsResponse>(path, [], { keepOnFailure: false });
  useEffect(() => onTabCountsChanged(reload), [reload]);
  const known = loading || error ? null : data;
  return (section) => tabCount(known, section);
}

/** A consolidated page's tab counts (lib/tabCounts.ts HUB_TAB_COUNTS), by tab id, for the tabs it offers (`tabIds`). */
export function useHubTabCounts(href: string, tabIds: readonly string[]): Record<string, TabCount | undefined> {
  const counted = HUB_TAB_COUNTS[href] ?? {};
  const ids = tabIds.filter((id) => counted[id]);
  const count = useTabCounts(ids.map((id) => counted[id]));
  return Object.fromEntries(ids.map((id) => [id, count(counted[id])]));
}
