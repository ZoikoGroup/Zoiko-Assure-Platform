"use client";

import { useParams, useSearchParams } from "next/navigation";
import { personaOf, useAuth } from "@/lib/actor";
import { isAccessDenied, isNotFound, useApi } from "@/lib/api";
import { listHref, readListContext } from "@/lib/contentOps";
import { recordState } from "@/lib/controlRecords";
import { A, PageHeader } from "@/components/ui";
import { RecordBody, recordGate } from "@/components/ControlRecords";
import { RequirementRecord } from "@/components/content/RequirementRecord";

/* One requirement version of the regulatory catalog (GET /catalog/requirements/{id}), its provisions, traceability and
   version history. The list it was opened from (view and filters) comes with the address and is where Back leads. */
const isRequirement = (d: unknown) => !!d && typeof d === "object" && typeof (d as any).requirement_version_id === "string" && Array.isArray((d as any).provisions);

export default function RequirementPage() {
  const { id } = useParams<{ id: string }>();
  const ctx = readListContext(useSearchParams());
  const { me } = useAuth();
  const read = useApi<any>(`/catalog/requirements/${id}`);
  const state = recordState(read, { denied: isAccessDenied, notFound: isNotFound }, isRequirement);
  const gate = recordGate(state);
  if (gate) return gate;
  const d = state === "ready" ? read.data : null;
  return (
    <>
      <PageHeader kicker={<A href={listHref(personaOf(me), ctx)}>{ctx.view === "definitions" ? "← Back to obligation definitions" : ctx.view === "link-check" ? "← Back to the link check" : "← Back to requirements"}</A>}
        spec="WF-DOM-01 · ZA-DOM-001 §4" title={d?.title ?? "Requirement version"}
        subtitle={d ? `${d.requirement_key} · version ${d.version_number} of ${d.versions_total}` : undefined}
        help="A requirement version and its atomic provisions, grounded in one source snapshot. Traceability runs forward to the obligation definitions that link its provisions, and back to the snapshot." />
      <RecordBody state={state} error={read.error} loading={read.loading} reload={read.reload} what="requirement version">
        {() => <RequirementRecord id={id} ctx={ctx} read={read} />}
      </RecordBody>
    </>
  );
}
