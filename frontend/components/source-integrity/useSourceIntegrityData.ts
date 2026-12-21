"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, useApi } from "@/lib/api";
import { useActor } from "@/lib/actor";
import {
  NO_RUNS, RELEASES_PATH, createVerifier, parseReleases, verifyPath, type Release, type Verifier, type VerifierState,
} from "@/lib/sourceIntegrity";

/* The one place the Source Integrity screen gets its data (T20), through the only two reads it makes
   (lib/sourceIntegrity.ts):

   - The release list, GET /catalog/releases. It is read when the page opens and again on each explicit refresh. The
     read goes through useApi, so only the newest read counts, and a refresh that fails for now keeps the list already
     shown, beside its error. Listing verifies nothing.
   - Verification of one release, GET /catalog/releases/{id}/verify. It is sent only by verify(), which the screen calls
     only from a person's click on Verify. It is never sent when the page opens, on a timer, on a refresh or while
     rendering. A release already being verified is not requested again until its answer arrives. Results are kept for
     this page and this account only: another sign-in starts with none, and answers for the previous one are dropped. */

/** The verification read. Sent only through a Verifier, whose verify() only a click calls; `fresh`, so every click
 *  reaches the server itself (lib/api.ts never shares a fresh read with one already in flight). */
const requestVerification = (releaseId: string) => api<unknown>(verifyPath(releaseId), { fresh: true });

export type SourceIntegrityData = {
  /** The releases from the last successful read, or null before one. */
  releases: Release[] | null;
  error: unknown;
  loading: boolean;
  /** When the list on screen was read (ISO 8601, this browser's clock). */
  loadedAt: string | null;
  /** Reads the list again. Verifies nothing. */
  reload: () => void;
  verification: VerifierState;
  /** Verifies one release unless it is already being verified, and says whether a request was sent. Clicks only. */
  verify: (releaseId: string, label: string) => boolean;
};

export function useSourceIntegrityData(): SourceIntegrityData {
  const list = useApi<unknown>(RELEASES_PATH);
  const answered = !list.loading && !list.error;  // the newest read has answered
  const parsed = useMemo(() => {
    if (list.data === null && !answered) return { releases: null, problem: null };
    try {
      return { releases: parseReleases(list.data), problem: null };
    } catch (problem) {
      return { releases: null, problem };  // an answer that is not a list of releases: "couldn't be read"
    }
  }, [list.data, answered]);
  const [loadedAt, setLoadedAt] = useState<string | null>(null);
  useEffect(() => { setLoadedAt(list.data !== null ? new Date().toISOString() : null); }, [list.data]);

  const { actorId } = useActor();
  const [verification, setVerification] = useState<VerifierState>(NO_RUNS);
  const verifier = useRef<Verifier | null>(null);
  useEffect(() => {
    // One verifier per page and account. Creating it sends nothing.
    const current = createVerifier(requestVerification, setVerification);
    verifier.current = current;
    setVerification(NO_RUNS);
    return () => {
      current.close();
      if (verifier.current === current) verifier.current = null;
    };
  }, [actorId]);
  const verify = useCallback((releaseId: string, label: string) => verifier.current?.verify(releaseId, label) ?? false, []);
  const { reload } = list;

  return {
    releases: parsed.releases,
    error: list.error ?? parsed.problem,
    loading: list.loading,
    loadedAt,
    reload: useCallback(() => { void reload(); }, [reload]),
    verification,
    verify,
  };
}
