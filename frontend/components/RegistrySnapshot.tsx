"use client";

import { createContext, useCallback, useContext, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { RefreshCw } from "lucide-react";
import { WRITE_TIMEOUT_MS, api } from "@/lib/api";
import { fmtUtcSeconds } from "@/lib/format";
import { registryRow, upsertRegistry } from "@/lib/platformAdmin";
import { registryCurrency } from "@/lib/registryCurrency";
import { Button } from "./ds";
import type { RegistryOrg } from "./PlatformAdmin";

/* The shared organisation-registry snapshot (SA4 · FE-04). Every read of GET /platform/organisations is recorded by
   the server (platform.organisation_registry_read), and five Super Admin screens need the registry: the Command
   Center, the Action Queue, Tenants & Entities, Tenant Metadata and Users & Roles (Organisation Admins). They now share
   one read, held for the signed-in account while it works in the Super Admin chrome (components/PlatformShell.tsx
   renders this provider, keyed to the account): a visit through all five makes one read until someone asks for a
   Refresh. Every screen says when the registry was read (RegistryReadStamp) and offers Refresh, which reads it again
   for all of them.

   Kept current without extra reads: a change made here (create, rename, suspend, reactivate, appoint) puts the server's
   own returned record of that organisation into the snapshot (apply). A change whose outcome is unknown marks the
   snapshot out of date (invalidate), so the next screen that needs it reads it again. A change the server reports still
   being carried out (409 idempotency_in_progress) may land at any moment: invalidate({ inProgress: true }) also keeps
   every read for a while after it from being taken as current (lib/registryCurrency.ts), so closing its dialog, or a
   read made meanwhile, never passes the snapshot off as current before the change can have landed: each screen opened
   meanwhile reads it again. A failed read keeps the last
   good snapshot, with its error, and each screen shows that exactly as it did before (most show the failure). A read
   that failed is tried again by the next screen that opens, as each screen used to read on opening. Nothing is kept in
   browser storage: a full page reload starts a new snapshot. */

export type RegistrySnapshot = {
  /** The last good read, with the server's records of the changes made here since; null until a read succeeds. */
  data: RegistryOrg[] | null;
  /** The latest read failed (`data`, if any, is from an earlier read). */
  error: unknown;
  /** A read is in flight. */
  loading: boolean;
  /** When `data` was read (ISO). */
  readAt: string | null;
  /** When a change made here last updated `data` since that read (ISO), or null. */
  changedAt: string | null;
  /** Reads the registry unless a read has succeeded and is still current, or one is in flight; resolves to the rows in
   *  use (null when the read failed or was superseded). */
  ensure: () => Promise<RegistryOrg[] | null>;
  /** Reads the registry now; resolves to the rows read, or null when the read failed or was superseded. */
  refresh: () => Promise<RegistryOrg[] | null>;
  /** Puts an organisation's record, as a change returned it, into the snapshot (no request). */
  apply: (record: RegistryOrg) => void;
  /** The snapshot may be out of date (a change's outcome is unknown): the next ensure() reads it again. `inProgress`:
   *  the server said the change is still being carried out, so for WRITE_TIMEOUT_MS no read is taken as current either. */
  invalidate: (opts?: { inProgress?: boolean }) => void;
};

/** How long after the server last said a change is still being carried out no registry read is taken as current: as long
 *  as this app waits for any write to answer (lib/api.ts). Nothing tells the browser when such a change lands; a change
 *  still not landed after that is no longer waited for, and Refresh reads the registry again at any time. */
const SETTLE_MS = WRITE_TIMEOUT_MS;

const Ctx = createContext<RegistrySnapshot | null>(null);

export function RegistrySnapshotProvider({ children }: { children: ReactNode }) {
  const [data, setData] = useState<RegistryOrg[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(false);
  const [readAt, setReadAt] = useState<string | null>(null);
  const [changedAt, setChangedAt] = useState<string | null>(null);
  const seq = useRef(0);
  // Whether a read succeeded and nothing has marked it out of date since (lib/registryCurrency.ts): a change of unknown
  // outcome made during a read leaves the new snapshot out of date, and so does one still being carried out, for a while.
  const [currency] = useState(() => registryCurrency(SETTLE_MS));
  const inFlight = useRef<Promise<RegistryOrg[] | null> | null>(null);
  const rowsRef = useRef<RegistryOrg[] | null>(null);  // `data`, for ensure() between renders
  // Changes made while a read is in flight: the server may have answered that read before the change, so the change is
  // put into its rows again.
  const appliedDuringRead = useRef<RegistryOrg[]>([]);

  const refresh = useCallback(() => {
    const id = ++seq.current;
    // Everything applied before this read started is already in what it returns.
    appliedDuringRead.current = [];
    const started = currency.readStarted(Date.now());
    setLoading(true);
    const read = (async () => {
      try {
        // A literal path, so the backend's frontend-contract test (test_sidebar_integration.py) checks this call.
        const body = await api<unknown>("/platform/organisations");
        if (!Array.isArray(body)) throw new Error("The organisation registry answered in an unexpected format, so nothing can be shown.");
        if (id !== seq.current) return null;  // a newer read answers instead
        const later = appliedDuringRead.current;
        const rows = later.reduce((acc, row) => upsertRegistry(acc, row), body as RegistryOrg[]);
        currency.readSucceeded(started);
        appliedDuringRead.current = [];
        rowsRef.current = rows;
        setData(rows);
        const now = new Date().toISOString();
        setReadAt(now);
        setChangedAt(later.length ? now : null);
        setError(null);
        return rows;
      } catch (e) {
        if (id === seq.current) { currency.readFailed(started); setError(e); }
        return null;
      } finally {
        if (id === seq.current) { setLoading(false); inFlight.current = null; }
      }
    })();
    inFlight.current = read;
    return read;
  }, [currency]);

  const ensure = useCallback(() => {
    if (inFlight.current) return inFlight.current;
    if (currency.isCurrent()) return Promise.resolve(rowsRef.current);
    return refresh();
  }, [currency, refresh]);

  const apply = useCallback((record: RegistryOrg) => {
    const row = registryRow(record) as RegistryOrg;
    if (inFlight.current) appliedDuringRead.current.push(row);
    // Only into a snapshot that exists: one organisation's record is not the registry.
    if (!rowsRef.current) return;
    const rows = upsertRegistry(rowsRef.current, row);
    rowsRef.current = rows;
    setData(rows);
    setChangedAt(new Date().toISOString());
  }, []);

  const invalidate = useCallback((opts?: { inProgress?: boolean }) => {
    if (opts?.inProgress) currency.unsettle(Date.now());
    else currency.invalidate();
  }, [currency]);

  const value = useMemo<RegistrySnapshot>(() => ({ data, error, loading, readAt, changedAt, ensure, refresh, apply, invalidate }),
    [data, error, loading, readAt, changedAt, ensure, refresh, apply, invalidate]);
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

/** The shared registry snapshot; only the Super Admin chrome provides it. */
export function useRegistrySnapshot(): RegistrySnapshot {
  const snapshot = useContext(Ctx);
  if (!snapshot) throw new Error("useRegistrySnapshot needs RegistrySnapshotProvider (the Super Admin chrome)");
  return snapshot;
}

/** When the shared registry was read, with Refresh (which reads it again for every Super Admin screen). */
export function RegistryReadStamp({ snapshot, label = "Registry read", refresh = true, className = "" }:
  { snapshot: RegistrySnapshot; label?: string; refresh?: boolean; className?: string }) {
  const { readAt, changedAt, loading } = snapshot;
  return (
    <div className={`flex flex-wrap items-center gap-x-4 gap-y-2 ${className}`}>
      <p className="type-caption text-fg-muted">
        {label}:{" "}
        {readAt
          ? <time dateTime={readAt} className="font-semibold tabular-nums text-fg-secondary">{fmtUtcSeconds(readAt)}</time>
          : <span className="font-semibold text-fg-secondary">{loading ? "reading…" : "not yet"}</span>}
        {readAt && changedAt && <>, with your changes since</>}
      </p>
      {refresh && (
        <Button variant="secondary" size="sm" icon={RefreshCw} loading={loading} onClick={() => void snapshot.refresh()}>
          {loading ? "Reading…" : "Refresh"}
        </Button>
      )}
    </div>
  );
}
