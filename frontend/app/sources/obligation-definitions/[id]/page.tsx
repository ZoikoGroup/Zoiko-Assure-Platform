"use client";

import { useParams, useSearchParams } from "next/navigation";
import { personaOf, useAuth } from "@/lib/actor";
import { isAccessDenied, isNotFound, useApi } from "@/lib/api";
import { listHref, readListContext } from "@/lib/contentOps";
import { recordState } from "@/lib/controlRecords";
import { A, PageHeader } from "@/components/ui";
import { RecordBody, recordGate } from "@/components/ControlRecords";
import { DefinitionRecord } from "@/components/content/DefinitionRecord";

/* One obligation definition of the regulatory catalog (GET /catalog/obligation-definitions/{id}): its provision links,
   traceability, control roles and rule. The list it was opened from comes with the address and is where Back leads. */
const isDefinition = (d: unknown) => !!d && typeof d === "object" && typeof (d as any).obligation_definition_id === "string" && Array.isArray((d as any).links);

export default function ObligationDefinitionPage() {
  const { id } = useParams<{ id: string }>();
  const ctx = readListContext(useSearchParams());
  const { me } = useAuth();
  const read = useApi<any>(`/catalog/obligation-definitions/${id}`);
  const state = recordState(read, { denied: isAccessDenied, notFound: isNotFound }, isDefinition);
  const gate = recordGate(state);
  if (gate) return gate;
  const d = state === "ready" ? read.data : null;
  return (
    <>
      <PageHeader kicker={<A href={listHref(personaOf(me), ctx)}>{ctx.view === "requirements" ? "← Back to requirements" : ctx.view === "link-check" ? "← Back to the link check" : "← Back to obligation definitions"}</A>}
        spec="ZA-DOM-001 §6.1 · §13" title={d?.title ?? "Obligation definition"} subtitle={d ? `${d.key} · ${d.instrument?.identifier ?? ""}` : undefined}
        help="Reusable obligation semantics derived from explicitly linked provisions. An organization's obligation is adopted from a definition once a rule for it is published in a signed release." />
      <RecordBody state={state} error={read.error} loading={read.loading} reload={read.reload} what="obligation definition">
        {() => <DefinitionRecord id={id} read={read} ctx={ctx} />}
      </RecordBody>
    </>
  );
}
