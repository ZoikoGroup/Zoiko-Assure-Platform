"use client";

import { useId, useState } from "react";
import { useApi } from "@/lib/api";
import { LINKABLE, requirementsPath } from "@/lib/contentOps";
import { shownText } from "@/lib/sourceRights";
import { LoadingSkeleton } from "@/components/ui";
import { SectionRead } from "@/components/ControlRecords";
import { SelectField } from "@/components/content/ContentShared";

/* Choose one provision to link to an obligation definition: a requirement version of the definition's instrument, then
   one of its provisions. Only human-controlled, release-eligible content is offered (engines/catalog.py _linkable:
   REVIEW_REQUIRED, VERIFIED or PUBLISHED, for the version and the provision); the backend checks again. */

export type PickedLink = { requirement_version_id: string; provision_id: string; requirementLabel: string; provisionLabel: string };
const LIMIT = 200;

export function LinkPicker({ instrument, exclude, onPick, pickLabel = "Add link", busy = false }: {
  instrument: string; exclude: readonly string[]; onPick: (l: PickedLink) => void; pickLabel?: string; busy?: boolean;
}) {
  const fid = useId();
  const versions = useApi<any>(instrument ? requirementsPath({ instrument, lifecycle: null, origin: null, jurisdiction: null }, null, LIMIT) : null);
  const [rv, setRv] = useState("");
  const [pid, setPid] = useState("");
  const detail = useApi<any>(rv ? `/catalog/requirements/${rv}` : null);
  if (!instrument) return <p className="text-xs text-slate-600">Choose the instrument first: a definition links provisions of its own instrument only.</p>;
  return (
    <SectionRead read={versions} what="the instrument's requirement versions">
      {() => {
        const items: any[] = Array.isArray(versions.data?.items) ? versions.data.items : [];
        const linkable = items.filter((v) => LINKABLE.includes(v.lifecycle));
        if (!linkable.length) return <p className="text-xs text-slate-600">This instrument has no reviewed requirement version to link (only REVIEW_REQUIRED, VERIFIED and PUBLISHED content can be linked).</p>;
        const provisions: any[] = Array.isArray(detail.data?.provisions) ? detail.data.provisions.filter((p: any) => LINKABLE.includes(p.lifecycle) && !exclude.includes(p.provision_id)) : [];
        const v = linkable.find((x) => x.requirement_version_id === rv);
        const p = provisions.find((x) => x.provision_id === pid);
        return (
          <div className="grid gap-3 sm:grid-cols-[1fr_1fr_auto] sm:items-end">
            <SelectField id={`${fid}-rv`} label="Requirement version" value={rv} onChange={(x) => { setRv(x); setPid(""); }}
              options={linkable.map((x) => ({ value: x.requirement_version_id, label: `${x.requirement_key} v${x.version_number} · ${x.lifecycle} · ${x.title}`.slice(0, 120) }))} />
            <div className="min-w-0">
              {!rv ? <p className="text-xs text-slate-500 sm:pb-2">Choose a requirement version to see its provisions.</p>
                : detail.error ? <SectionRead read={detail} what="its provisions">{() => null}</SectionRead>
                : !detail.data ? <LoadingSkeleton rows={1} className="p-0" />
                : provisions.length === 0 ? <p className="text-xs text-slate-600 sm:pb-2">None of its provisions can be linked here (already linked, or not reviewed).</p>
                : <SelectField id={`${fid}-p`} label="Provision" value={pid} onChange={setPid}
                    options={provisions.map((x) => ({ value: x.provision_id, label: `${x.locator} · ${shownText(x.duty_bearer)} ${x.modality} ${shownText(x.action)}`.slice(0, 120) }))} />}
            </div>
            <button type="button" className="btn-ghost" disabled={!v || !p || busy}
              onClick={() => { if (v && p) { onPick({ requirement_version_id: v.requirement_version_id, provision_id: p.provision_id, requirementLabel: `${v.requirement_key} v${v.version_number}`, provisionLabel: `${p.locator} · ${shownText(p.action)}` }); setPid(""); } }}>
              {pickLabel}
            </button>
            {versions.data?.page?.has_more && <p className="text-[11px] text-slate-500 sm:col-span-3">Showing the first {LIMIT} requirement versions of this instrument.</p>}
          </div>
        );
      }}
    </SectionRead>
  );
}
