"use client";

import { useState } from "react";
import { api, useApi } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { Badge, Card, ErrorBox, Hash, Json, PageHeader, Table, useAction } from "@/components/ui";
import { SIGNATURE_STATUS, termOf } from "@/lib/sourceIntegrity";

export function ContentReleases() {
  return (
    <>
      <PageHeader spec="ZA-ARCH-001 §7 · ZA-RUL-001" title="Content Releases"
        subtitle="Signed regulatory content releases delivered to your organisation."
        help="Each release manifest is canonicalised, hashed and Ed25519-signed, so it can be verified independently of the database." />
      <Releases />
    </>
  );
}

function Releases() {
  const { data, error } = useApi<any[]>("/catalog/releases");
  const a = useAction();
  const [ver, setVer] = useState<Record<string, any>>({});
  return (
    <Card title="Signed content releases" subtitle="Each release manifest is canonicalised, hashed and Ed25519-signed; verification is independent of the database.">
      <ErrorBox error={error || a.error} />
      <Table head={["Label", "Published", "Manifest hash", "Signer", "Impact", "Verification"]} empty={data?.length === 0} loading={!data && !error}>
        {data?.map((r) => (
          <tr key={r.content_release_id} className="align-top">
            <td className="td"><div className="font-medium">{r.label}</div><div className="text-[11px] text-slate-500">{r.changelog}</div>
              {r.correction_of_release_id && <Badge tone="info" label="Correction"
                explain={`This release corrects release ${data.find((x) => x.content_release_id === r.correction_of_release_id)?.label ?? `${String(r.correction_of_release_id).slice(0, 8)}…`}.`} />}</td>
            <td className="td text-xs">{fmtDate(r.published_at, true)}<div className="text-slate-500">by {r.released_by}</div></td>
            <td className="td"><Hash value={r.manifest_hash} /></td>
            <td className="td mono text-xs">{r.signer_key_id}</td>
            <td className="td text-xs">{r.tenant_impacted_evaluations !== undefined ? `${r.tenant_impacted_evaluations} of your evaluations` : "aggregate only"}</td>
            <td className="td">
              {ver[r.content_release_id] ? (
                <VerificationMarks v={ver[r.content_release_id]} />
              ) : (
                <button className="btn-ghost" onClick={() => a.run(async () => setVer({ ...ver, [r.content_release_id]: await api(`/catalog/releases/${r.content_release_id}/verify`) }))}>Verify</button>
              )}
            </td>
          </tr>
        ))}
      </Table>
      {data?.[0] && <details className="mt-4"><summary className="cursor-pointer text-sm font-medium text-navy-700">Latest manifest</summary><div className="mt-2"><Json value={data[0].manifest} /></div></details>}
    </Card>
  );
}

/** Two booleans of the verification answer (manifest_hash_ok, signature_ok; backend/app/engines/release_verification.py),
 *  coloured as before. Only the colour comes from a status: nothing records PASS or FAIL. The hash mark is in the backend's
 *  own words. The signature mark gives the meaning Source Integrity gives the answer's signature status (VALID, MISSING,
 *  KEY_UNAVAILABLE…; lib/sourceIntegrity.ts), since signature_ok is false for each that is not VALID, and a signature
 *  that verifies says nothing about trust in the signer. An answer without that status gets the backend's sentence for a
 *  signature that verifies, or a plain "did not verify" (the backend's sentence for a failed check says the manifest or
 *  the signature was altered, which only INVALID means). */
function VerificationMarks({ v }: { v: { manifest_hash_ok?: boolean; signature_ok?: boolean; signature?: { status?: string | null } } }) {
  const status = v.signature?.status;
  const signature = (status && termOf(SIGNATURE_STATUS, status)?.meaning)
    || (v.signature_ok ? "The signature verifies over the exact canonical manifest." : "The signature did not verify over the canonical manifest.");
  return (
    <div className="flex gap-1">
      <Badge tone={v.manifest_hash_ok ? "good" : "bad"} label="hash"
        title={v.manifest_hash_ok ? "The manifest re-hashes to the recorded manifest hash." : "The manifest does not re-hash to the recorded manifest hash."} />
      <Badge tone={v.signature_ok ? "good" : "bad"} label="signature" title={signature} />
    </div>
  );
}
