"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { useApi } from "@/lib/api";
import { isStatusFilter, type ConflictEvidence, type EvidenceConflict } from "@/lib/evidenceConflicts";
import { Card, PageHeader, PermissionNote } from "@/components/ui";
import { ConflictRegister } from "@/components/EvidenceConflicts";

/* Evidence › Conflicts (components/nav.ts ORG_NAV): every evidence conflict of the organisation, to review, resolve and
   raise. It is the same `/evidence` screen as Evidence Records, with the same two reads (lib/screen-access.json), so it
   is offered to exactly the same people. `?evidence=<id>` shows only the conflicts that name that record (links from
   evidence and control pages); `?status=OPEN|RESOLVED` opens with that status filter. */
export function EvidenceConflictsPanel() {
  const params = useSearchParams();
  const router = useRouter();
  const evidenceFilter = params.get("evidence");
  const status = params.get("status");
  const conflicts = useApi<EvidenceConflict[]>("/evidence-conflicts");
  const evidence = useApi<ConflictEvidence[]>("/evidence");
  return (
    <>
      <PageHeader title="Evidence Conflicts" spec="ZA-EVD-001 §13"
        subtitle="Evidence from different sources that materially disagrees, and how each conflict was resolved."
        help={<>
          <p>A Control Owner raises a conflict when evidence records disagree. While it is OPEN, control evaluations treat its records as CONFLICTING, so a control that relies on them requires review. The records themselves are never changed.</p>
          <p>A Chief Compliance Officer or Risk Approver resolves it with a reason, which is recorded as its disposition. A conflict cannot be withdrawn, edited or reopened, and resolving it does not re-evaluate any control: a new evaluation does.</p>
        </>} />
      <PermissionNote perms={["submit_evidence", "assurance_review"]} actions={{ submit_evidence: "Raise evidence conflicts", assurance_review: "Resolve evidence conflicts" }} />
      <Card>
        {/* Keyed by the address's filters, so following a link to another filter starts from it. */}
        <ConflictRegister key={`${evidenceFilter ?? ""}|${status ?? ""}`} conflicts={conflicts} evidence={{ data: evidence.data, error: evidence.error }}
          initialStatus={isStatusFilter(status) ? status : "ALL"} evidenceFilter={evidenceFilter}
          onClearEvidenceFilter={evidenceFilter ? () => router.replace("/evidence?tab=conflicts", { scroll: false }) : undefined} />
      </Card>
    </>
  );
}
