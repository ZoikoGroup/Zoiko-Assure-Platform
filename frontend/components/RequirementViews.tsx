"use client";

import { readListContext } from "@/lib/contentOps";
import { RequirementRecord, RequirementSummaryLink } from "@/components/content/RequirementRecord";

export { RequirementList } from "@/components/content/CatalogLists";

/** One requirement version in a drawer (the Regulatory Inbox, after an extraction): the same record as its own page
 *  (components/content/RequirementRecord.tsx), with the way to that page. */
export function RequirementReview({ id }: { id: string; onClose?: () => void }) {
  const ctx = readListContext(new URLSearchParams());
  return (
    <div className="space-y-3">
      <RequirementSummaryLink id={id} ctx={ctx} />
      <RequirementRecord id={id} ctx={ctx} compact />
    </div>
  );
}
