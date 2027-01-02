/* What each Super Admin demonstration screen waits for from the backend (SA4 · FE-11): the backend capabilities, by
   their SA1 audit numbers (BE-…), without which the screen can only show demonstration data. Each states what is
   needed and what the backend offers today, checked against the backend source named beside it. Pure data:
   lib/backendDependencies.test.mjs checks it, and components/platformDemo.tsx BackendRequired shows it.

   This describes gaps, never values. When a capability is built, its screen's data hook (use…Data.ts) is the seam
   where the live read replaces the demonstration data, and its entry here is removed. Source Integrity is live since
   T20 (its hook reads and verifies the content releases); its entry is what it still waits for, a trust anchor, which
   components/source-integrity/SourceIntegrity.tsx shows. */

export type BackendDependency = {
  /** The SA1 backend item. */
  id: string;
  title: string;
  /** What the screen needs the backend to provide. */
  needs: string;
  /** What the backend offers today instead. */
  today: string;
};

export type DemoScreen = "/source-integrity" | "/jit-access" | "/administrative-audit";

export const BACKEND_DEPENDENCIES: Record<DemoScreen, readonly BackendDependency[]> = {
  "/source-integrity": [
    {
      id: "BE-18",
      title: "Trust anchor for content-release signatures",
      needs: "A trust anchor for content-release signatures (RUL-ADR-06, C-07), so that an intact release can verify as VALID.",
      // backend/app/routers/catalog.py RELEASE_READER (T14) on releases and verify_release; verify_release's docstring.
      today: "The Super Admin may list the published content releases (/catalog/releases) and verify them "
        + "(/catalog/releases/{id}/verify); the backend records a result the first time this account sees it and whenever "
        + "it changes. No trust anchor exists, so an intact release verifies as UNVERIFIABLE, never VALID.",
    },
  ],
  "/jit-access": [
    {
      id: "BE-19",
      title: "Just-in-time and governed platform-role grants (WF-IAM-03, WF-IAM-04, WF-IAM-08)",
      needs: "Requests for temporary platform access that are justified, approved by someone else, expire on their own and "
        + "are recorded, replacing platform roles that exist only from bootstrap.",
      // No JIT, break-glass or support-access model, table or route exists in backend/app.
      today: "The backend has no just-in-time, break-glass or support-access model or endpoint. Platform roles come from "
        + "bootstrap only, with no request, approval or expiry.",
    },
  ],
  "/administrative-audit": [
    {
      id: "BE-09",
      title: "Platform audit read",
      needs: "A paged read of administrative audit records across the platform (proposed: GET /platform/audit-events): platform "
        + "records and every organisation's organisation.* and platform.* records, administrative metadata only, never "
        + "customer business events, with the read itself recorded.",
      // backend/app/routers/core.py audit_events: authorize(*READ), tenant from the principal, platform rows never included.
      today: "The audit read (/audit-events) serves organisation users only, each within their own organisation, and never "
        + "includes platform records. The Super Admin sees an organisation's 50 most recent platform changes on that "
        + "organisation's record in Tenants & Entities.",
    },
    {
      id: "BE-10",
      title: "Request context and reasons on audit records",
      needs: "Audit records with the context of the request, and a reason recorded for organisation renames and Organisation "
        + "Admin appointments, so every change can be explained.",
      // backend/app/platform.py audit() records the request's ID (app/logs.py) as correlation_id and nothing else about the
      // request; routers/platform.py OrganisationEdit and AdminSpec take no reason.
      today: "Audit records made during a request carry its ID, so related records can be followed, but no other request "
        + "context. Status changes record a reason; renames and appointments do not.",
    },
  ],
};
