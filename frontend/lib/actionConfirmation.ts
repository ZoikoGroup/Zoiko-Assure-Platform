/* Security review D2: before a security key confirms a platform write, the person is shown what it confirms (the action
   in words, its target and the values in the request body, as the server states them: lib/webauthn.ts
   ActionConfirmation) and says yes or no. lib/api.ts asks through askToConfirm; the dialog that answers is
   components/ActionConfirmation.tsx, mounted by the app shell, which registers itself here. With no dialog mounted, or
   one already open, the answer is no: a key is never asked for something the person was not shown. No React here, so
   it can be tested in Node. */
import type { ActionConfirmation } from "./webauthn";

/** How the dialog presents a confirmation beside what the server stated (`what`), which alone is what the key confirms
 *  (T6):
 *  - `targetName`: the target in words, as the page that asked names it, and only when it names the very target the
 *    server stated (confirmTargetName); null otherwise. The target's ID is never shown.
 *  - `windowMs`: the challenge's lifetime as the server stated it (its options' relative timeout); null when it stated
 *    none, and then no duration is claimed.
 *  - `deadline`: when that lifetime ends on this page's monotonic clock (performance.now()), for the time left; null
 *    with `windowMs`. Never the server's expires_at against the browser's clock. */
export type ConfirmationView = { targetName: string | null; windowMs: number | null; deadline: number | null };

/** Shows `what` and resolves true only when the person confirms it. `expiry`, when given, is aborted once the challenge
 *  can no longer be answered: the dialog then closes, answering no. `view`: how to present it (ConfirmationView). */
export type ActionConfirmer = (what: ActionConfirmation, expiry?: AbortSignal, view?: ConfirmationView) => Promise<boolean>;

/** A page's own name for the target of a write that may need a security-key confirmation (lib/api.ts `confirmSubject`):
 *  the record's ID, as the request names it, and what the person knows it as. */
export type ConfirmSubject = { id: string; name: string };

/** The page's name for the confirmation's target, if it names the very target the server stated (same ID), on one line;
 *  otherwise null (a name for another record is never shown as this one's). */
export function confirmTargetName(target: ActionConfirmation["target"], subject: ConfirmSubject | null | undefined): string | null {
  if (!target || !subject || subject.id !== target.id || typeof subject.name !== "string") return null;
  const name = subject.name.replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim();
  return name || null;
}
/** What a target is called without its name: by its kind (app/step_up.py TARGET_KIND), never by its ID. */
const UNNAMED_TARGET: Record<string, string> = {
  "Organisation": "The organisation you are changing",
  "Organisation Admin": "The Organisation Admin you selected",
  "Account": "The account you selected",
  "Appointment request": "The appointment request you are deciding",
  "Recovery request": "The recovery request you are deciding",
};
/** The target as the dialog shows it: the page's name for it, else a phrase naming its kind. Never its ID. */
export function targetText(target: { kind: string; id: string }, name: string | null): string {
  return name ?? UNNAMED_TARGET[target.kind] ?? "The record you selected";
}

/** A duration in words, in whole seconds rounded up: "2 minutes", "1 minute 30 seconds", "45 seconds". */
export function durationText(ms: number): string {
  const s = Math.max(1, Math.ceil(ms / 1000));
  const m = Math.floor(s / 60);
  const r = s % 60;
  const part = (n: number, unit: string) => `${n} ${unit}${n === 1 ? "" : "s"}`;
  return m === 0 ? part(r, "second") : r === 0 ? part(m, "minute") : `${part(m, "minute")} ${part(r, "second")}`;
}
/** Time left as m:ss, rounded up to the second and never below 0:00. */
export function clockText(ms: number): string {
  const s = Math.max(0, Math.ceil(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}
/** What the dialog says about the time limit: the lifetime the server stated, or, with none stated, no duration. */
export function expiryText(windowMs: number | null): string {
  return windowMs === null
    ? "Complete the security-key confirmation before this request expires; if it expires, this dialog closes and nothing is sent."
    : `The confirmation is valid for this one change, with exactly these values, for ${durationText(windowMs)} from when it was issued; after that this dialog closes and nothing is sent.`;
}
/** The refusal when the challenge ran out before the key answered (the dialog closed, or the key prompt was withdrawn). */
export function expiredText(windowMs: number | null): string {
  return `The security-key confirmation expired before it was completed${windowMs === null ? "" : ` (it lasts ${durationText(windowMs)})`}, so nothing was changed. Submit the change again for a new confirmation.`;
}
/** The refusal when the person cancelled or closed the dialog (Cancel, Close, Escape or a click outside it). */
export const CONFIRMATION_CANCELLED = "You cancelled the security-key confirmation, so nothing was changed. To make this "
  + "change, submit it again and choose “Confirm with security key”.";

let confirmer: ActionConfirmer | null = null;

/** Registers the dialog that asks; returns the function that removes it again (only if it is still the one set). */
export function setActionConfirmer(f: ActionConfirmer): () => void {
  confirmer = f;
  return () => { if (confirmer === f) confirmer = null; };
}

/** Whether the person confirms `what`: false when nothing can show it, when the dialog fails, and once `expiry` is
 *  aborted, even if the dialog never answered. So the answer always comes by the expiry (a page never waits on a
 *  dialog it cannot see), and a yes given after it is a no: the key is not asked for a challenge the server refuses. */
export function askToConfirm(what: ActionConfirmation, expiry?: AbortSignal, view?: ConfirmationView): Promise<boolean> {
  const ask = confirmer;
  if (!ask || expiry?.aborted) return Promise.resolve(false);
  return new Promise<boolean>((resolve) => {
    const expired = () => resolve(false);
    expiry?.addEventListener("abort", expired, { once: true });
    new Promise<boolean>((r) => r(ask(what, expiry, view)))
      .then((ok) => ok === true && !expiry?.aborted, () => false)
      .then((ok) => { expiry?.removeEventListener("abort", expired); resolve(ok); });
  });
}
