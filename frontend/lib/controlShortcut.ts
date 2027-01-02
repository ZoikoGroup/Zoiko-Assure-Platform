/* The shortcut between an Obligation Dossier and the control implementation workflow (Controls & Testing).

   Backend behaviour this follows, never extends:
   - A control is implemented once per (control definition, scope subject): POST /controls (routers/assurance.py
     ControlIn: control_key, subject_id, method, valid_from, policy and tests; authorize("manage_controls"); a second
     implementation of the same pair is refused 409). The request names no obligation: nothing links a control to an
     obligation except the obligation's satisfaction expression, which references control keys.
   - A dossier shows, for each control key its expression references, the implementation the engine resolves
     (engines/assurance._resolve_impl over _leaf_subject_ids): one for the obligation's own subject first, else one for
     its legal entity's LEGAL_ENTITY subject. So implementing a missing control for the obligation's subject is what
     makes the dossier show it.

   The context travels in the address, as plain identifiers: `implement` (a control key) and `subject` (a subject ID)
   prefill the existing "Implement control" form; `from` (an obligation lineage ID) gives the way back to the dossier.
   Anything that is not a plain identifier is ignored, so a crafted link can neither inject a URL nor prefill text.
   Pure functions; lib/controlShortcut.test.mjs runs them under Node's built-in test runner. */

/** POST /controls: authorize("manage_controls"), organisation-wide. */
export const IMPLEMENT_PERMISSION = "manage_controls";

/** A plain identifier as these routes use them (UUIDs, seed IDs such as subj-entity-eu, control keys such as
 *  C_ICT_INCIDENT_PROCESS): letters, digits, "_", "-" and ".", at most 128 characters, not starting with "." or "-". */
const PLAIN_ID = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$/;
export const isPlainId = (v: unknown): v is string => typeof v === "string" && PLAIN_ID.test(v) && !v.includes("..");

/** The obligation dossier's address. */
export const dossierHref = (lineage: string) => `/obligations/${encodeURIComponent(lineage)}`;

/** Controls & Testing with the Implement control form prefilled for `controlKey` on `subjectId`, coming from `lineage`. */
export function implementControlHref(controlKey: string, subjectId: string, lineage: string): string {
  return `/controls?${new URLSearchParams({ implement: controlKey, subject: subjectId, from: lineage })}`;
}

/** A control implementation's page, remembering the dossier it was opened from. */
export const controlHref = (implementationId: string, lineage?: string | null) =>
  `/controls/${encodeURIComponent(implementationId)}${lineage && isPlainId(lineage) ? `?${new URLSearchParams({ from: lineage })}` : ""}`;

/** Controls & Testing after an implementation was created from a dossier: only the way back is kept, so reloading the
 *  page does not open the form for a control that is now implemented. */
export const controlsReturnHref = (lineage: string | null) => (lineage ? `/controls?${new URLSearchParams({ from: lineage })}` : "/controls");

export type ShortcutContext = { implement: string | null; subject: string | null; from: string | null };

/** The shortcut context in an address's query, each value kept only when it is a plain identifier. A subject is used
 *  only together with a control key (it prefills nothing on its own). */
export function readShortcut(params: { get(name: string): string | null }): ShortcutContext {
  const pick = (name: string) => { const v = params.get(name); return isPlainId(v) ? v : null; };
  const implement = pick("implement");
  return { implement, subject: implement ? pick("subject") : null, from: pick("from") };
}

/** One control the dossier lists (GET /obligations/{lineage} `controls`): its key and the implementation resolved for
 *  the obligation's subject, if any. */
export type DossierControl = { control_key: string; title?: string; implementation: { control_implementation_id: string; subject_id?: string; method?: string } | null };

/** What the dossier offers for a control: open its implementation, implement it (for someone allowed to), or only say
 *  it is missing. */
export type ControlAction =
  | { kind: "open"; href: string }
  | { kind: "implement"; href: string }
  | { kind: "missing" };
export function controlAction(c: DossierControl, subjectId: string | null | undefined, lineage: string, canImplement: boolean): ControlAction {
  if (c.implementation) return { kind: "open", href: controlHref(c.implementation.control_implementation_id, lineage) };
  if (canImplement && isPlainId(c.control_key) && isPlainId(subjectId) && isPlainId(lineage)) {
    return { kind: "implement", href: implementControlHref(c.control_key, subjectId, lineage) };
  }
  return { kind: "missing" };
}
