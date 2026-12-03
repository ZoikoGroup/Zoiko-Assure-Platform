"use client";

import type { ReactNode } from "react";
import { useAuth } from "@/lib/actor";
import { platformGate } from "@/lib/platformAccess";
import { AccessDenied } from "./AccessDenied";

/* The one guard every Zoiko Super Admin page renders through (SA2 · FE-01): the platform screens linked from
   components/PlatformShell.tsx and each organisation's registry record. lib/platformAccess.test.mjs checks that each of
   those pages uses it.

   It decides from the session the application already holds (lib/actor.tsx) and reads nothing itself, so it adds no
   request. The page inside is rendered only for the Super Admin, so none of its reads (each of which the server records)
   is made for anyone else:
     - session not known yet: nothing; the application shell shows its own loading or unconfirmed state meanwhile;
     - the Super Admin: the page;
     - anyone else: Access denied, as the Shell's own route check shows before the page is reached
       (components/nav.ts routeAccess). This second check keeps a page safe should it ever be rendered elsewhere.
   Presentation only: the backend refuses every platform endpoint to anyone but the Super Admin. */
export function PlatformOnly({ children }: { children: ReactNode }) {
  const { me } = useAuth();
  const gate = platformGate(me);
  if (gate === "pending") return null;
  if (gate === "denied") return <AccessDenied />;
  return <>{children}</>;
}
