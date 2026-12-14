/* Security review D2: before a security key confirms a platform write, the person is shown what it confirms (the action
   in words, its target and the values in the request body, as the server states them: lib/webauthn.ts
   ActionConfirmation) and says yes or no. lib/api.ts asks through askToConfirm; the dialog that answers is
   components/ActionConfirmation.tsx, mounted by the app shell, which registers itself here. With no dialog mounted, or
   one already open, the answer is no: a key is never asked for something the person was not shown. No React here, so
   it can be tested in Node. */
import type { ActionConfirmation } from "./webauthn";

/** Shows `what` and resolves true only when the person confirms it. `expiry`, when given, is aborted once the challenge
 *  can no longer be answered: the dialog then closes, answering no. */
export type ActionConfirmer = (what: ActionConfirmation, expiry?: AbortSignal) => Promise<boolean>;

let confirmer: ActionConfirmer | null = null;

/** Registers the dialog that asks; returns the function that removes it again (only if it is still the one set). */
export function setActionConfirmer(f: ActionConfirmer): () => void {
  confirmer = f;
  return () => { if (confirmer === f) confirmer = null; };
}

/** Whether the person confirms `what`: false when nothing can show it, when the dialog fails, and once `expiry` is
 *  aborted, even if the dialog never answered. So the answer always comes by the expiry (a page never waits on a
 *  dialog it cannot see), and a yes given after it is a no: the key is not asked for a challenge the server refuses. */
export function askToConfirm(what: ActionConfirmation, expiry?: AbortSignal): Promise<boolean> {
  const ask = confirmer;
  if (!ask || expiry?.aborted) return Promise.resolve(false);
  return new Promise<boolean>((resolve) => {
    const expired = () => resolve(false);
    expiry?.addEventListener("abort", expired, { once: true });
    new Promise<boolean>((r) => r(ask(what, expiry)))
      .then((ok) => ok === true && !expiry?.aborted, () => false)
      .then((ok) => { expiry?.removeEventListener("abort", expired); resolve(ok); });
  });
}
