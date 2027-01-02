"use client";

/* Security review D2: the step before a security key confirms a platform write. It shows what the key will confirm, as
   the server stated it for the exact request body (lib/webauthn.ts ActionConfirmation): the action in words, its
   target and each value, written out exactly (spaces and line breaks kept). Only "Confirm with security key" lets
   lib/api.ts ask the key; Cancel, Escape, the backdrop and Close answer no, and nothing is sent; so does a sign-out, a
   change of account, or the challenge running out (lib/api.ts confirmAction) while it is open. Mounted once by the app
   shell (components/Shell.tsx).

   It is always asked from inside a page's own dialog (Save, Approve, Suspend…), so it must be drawn above that dialog.
   Page dialogs are z-index 60 (components/ui.tsx Modal, components/ds Modal), and the ds Modal is portaled to the end
   of <body> when it opens, so at the same z-index it is painted over anything placed before it, this dialog included
   (it was: its backdrop took every click, Confirm could not be reached, and the page stayed on "Saving…"). So this one
   is portaled to <body> too, in a layer of its own (LAYER) above every page dialog and below the toasts (z-index 70).

   What it shows besides the server's statement (T6), none of which the key confirms: the target by the name the page
   gave it, never by its ID; which registered key the browser will ask for, by the name the person gave it (GET
   /auth/step-up), never by its ID; and the time limit only as the server stated it, with the time left on this page's
   monotonic clock (lib/actionConfirmation.ts ConfirmationView). */

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ShieldCheck } from "lucide-react";
import { api } from "@/lib/api";
import { clockText, expiryText, setActionConfirmer, targetText, type ConfirmationView } from "@/lib/actionConfirmation";
import { useAuth } from "@/lib/actor";
import { keysToUse, type ActionConfirmation, type StepUpStatus } from "@/lib/webauthn";
import { Button, Modal } from "./ui";

type Pending = { what: ActionConfirmation; view: ConfirmationView; answer: (ok: boolean) => void };
/** Shown when the page gave no presentation details: no name for the target, and no duration claimed. */
const PLAIN: ConfirmationView = { targetName: null, windowMs: null, deadline: null };

/** The time left to confirm, by the lifetime the server stated, on this page's monotonic clock; redrawn each second on
 *  its own (the dialog is not), and not announced each second. */
function TimeLeft({ deadline }: { deadline: number }) {
  const [now, setNow] = useState(() => performance.now());
  useEffect(() => {
    const t = window.setInterval(() => setNow(performance.now()), 1000);
    return () => window.clearInterval(t);
  }, []);
  return <span className="font-medium tabular-nums text-slate-700" data-testid="confirm-time-left">Time left: {clockText(deadline - now)}.</span>;
}

/** The layer the dialog is drawn in: above page dialogs (z-index 60), below the Super Admin's idle sign-out warning (68,
 *  components/IdleSignOut.tsx, which must be seen whatever is open) and the toasts (70). */
const LAYER = "relative z-[65]";

export function ActionConfirmationHost() {
  const [pending, setPending] = useState<Pending | null>(null);
  const open = useRef<Pending | null>(null);
  const { me } = useAuth();
  const account = me?.actor_id ?? null;
  // A confirmation belongs to the account that asked for it: signing out, or another account, answers no.
  useEffect(() => () => { open.current?.answer(false); }, [account]);
  // The account's registered keys, read as a confirmation opens, to say which one the browser will ask for by the name the
  // person gave it. Until read, or if the read fails, a neutral name: nothing waits on it, and no key's ID is shown.
  const [keys, setKeys] = useState<StepUpStatus["credentials"] | null>(null);
  useEffect(() => {
    setKeys(null);
    if (!pending) return;
    let live = true;
    api<StepUpStatus>("/auth/step-up")
      .then((s) => { if (live) setKeys(Array.isArray(s?.credentials) ? s.credentials : null); }, () => {});
    return () => { live = false; };
  }, [pending]);

  useEffect(() => {
    const remove = setActionConfirmer((what, expiry, view) => new Promise<boolean>((resolve) => {
      if (open.current) { resolve(false); return; }  // one at a time: a second is answered no, never shown over the first
      const p: Pending = {
        what,
        view: view ?? PLAIN,
        answer: (ok) => {
          if (open.current !== p) return;
          open.current = null;
          setPending(null);
          resolve(ok);
        },
      };
      open.current = p;
      setPending(p);
      expiry?.addEventListener("abort", () => p.answer(false), { once: true });  // the challenge ran out: closed, no
    }));
    return () => {
      remove();
      open.current?.answer(false);  // the shell went away (sign-out): nothing was confirmed
    };
  }, []);

  if (!pending) return null;
  const { what, view, answer } = pending;
  return createPortal(
    <div className={LAYER}>
      <Modal open onClose={() => answer(false)} title="Confirm with your security key" size="md">
        <div className="space-y-4">
          <div className="flex items-start gap-3">
            <ShieldCheck size={20} aria-hidden className="mt-0.5 shrink-0 text-navy-600" />
            <div>
              <p className="text-sm text-slate-600">Your security key will confirm exactly this:</p>
              <p className="mt-0.5 text-[15px] font-semibold text-slate-900" data-testid="confirm-action">{what.label}</p>
            </div>
          </div>
          <dl className="divide-y divide-slate-100 rounded-lg border border-slate-200 text-sm">
            {what.target && (
              <div className="grid grid-cols-[minmax(8rem,auto)_1fr] gap-3 px-3 py-2">
                <dt className="text-slate-500">{what.target.kind}</dt>
                <dd className="break-words font-medium text-slate-900" data-testid="confirm-target">{targetText(what.target, view.targetName)}</dd>
              </div>
            )}
            {what.values.map((v) => (
              <div key={v.label} className="grid grid-cols-[minmax(8rem,auto)_1fr] gap-3 px-3 py-2">
                <dt className="text-slate-500">{v.label}</dt>
                <dd className="whitespace-pre-wrap break-words font-medium text-slate-900">{v.value}</dd>
              </div>
            ))}
            {what.values.length === 0 && !what.target && (
              <p className="px-3 py-2 text-slate-500">No values to show for this change.</p>
            )}
          </dl>
          <p className="text-sm text-slate-600">
            Security key: <span className="font-medium text-slate-900" data-testid="confirm-key">{keysToUse(keys)}</span>.
            Your browser asks for it when you confirm.
          </p>
          <p className="text-xs text-slate-500">
            If these are not the values you entered, cancel: nothing is sent. {expiryText(view.windowMs)}
            {view.deadline !== null && <> <TimeLeft deadline={view.deadline} /></>}
          </p>
          <div className="flex justify-end gap-2">
            <Button variant="secondary" onClick={() => answer(false)}>Cancel</Button>
            <Button variant="primary" icon={ShieldCheck} onClick={() => answer(true)}>Confirm with security key</Button>
          </div>
        </div>
      </Modal>
    </div>,
    document.body,
  );
}
