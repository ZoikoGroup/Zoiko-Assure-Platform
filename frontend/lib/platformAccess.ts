/* Who may open the Zoiko Super Admin's platform screens (SA2 · FE-01). Pure functions and constants only, with no
   imports, so lib/platformAccess.test.mjs runs them under Node's built-in test runner exactly as the app does.

   The rules have one source each:
     personaOf ............ who is signed in, from the session check (lib/actor.tsx re-exports it unchanged)
     platformRouteAccess .. the Shell's route check for platform addresses (components/nav.ts routeAccess)
     platformGate ......... what a platform page renders (components/PlatformOnly.tsx)
   They shape presentation only. Every platform endpoint is refused by the backend to anyone but a human, tenant-less
   principal holding `manage_organisations` (backend/app/routers/platform.py SUPER_ADMIN_ONLY), whatever is shown here. */

/** Who is signed in: a customer organisation user, Zoiko content staff, or the platform Super Admin. */
export type Persona = "tenant" | "content" | "platform";

/** The session fields the persona depends on (lib/actor.tsx `Me` has both). */
export type SessionActor = { tenant_id?: string | null; permissions?: readonly string[] | null };

/** The one permission of the platform Super Admin (backend/app/security.py ROLE_PERMISSIONS SUPER_ADMIN). */
export const PLATFORM_PERMISSION = "manage_organisations";

/** A member of a customer organisation is a tenant user, whatever else it holds. Zoiko staff belong to no organisation:
 *  the Super Admin holds `manage_organisations`, every other staff account is content staff. */
export function personaOf(me: SessionActor | null | undefined): Persona {
  if (me?.tenant_id) return "tenant";
  return me?.permissions?.includes(PLATFORM_PERMISSION) ? "platform" : "content";
}

/** The Super Admin's own screens: every linked platform sidebar entry except the Command Center ("/", every account's
 *  home). components/PlatformShell.tsx PLATFORM_NAV links exactly these, as lib/platformAccess.test.mjs checks. */
export const PLATFORM_SCREEN_PATHS: readonly string[] = [
  "/action-queue", "/organisations", "/tenant-metadata", "/source-integrity", "/jit-access", "/administrative-audit",
  "/service-health",
];

/** One customer organisation's registry record (/organisations/{id}). Deeper addresses are not pages. */
export const PLATFORM_RECORD_PATH = /^\/organisations\/[^/]+$/;

/** Whether `path` is a platform screen in `screens` or an organisation's registry record. */
export function isPlatformPath(path: string, screens: Iterable<string> = PLATFORM_SCREEN_PATHS): boolean {
  return new Set(screens).has(path) || PLATFORM_RECORD_PATH.test(path);
}

/** The Shell's decision for a platform address: the Super Admin may open it and nobody else may. Null for any other
 *  address, which the organisation and staff navigation rules decide (components/nav.ts routeAccess). */
export function platformRouteAccess(persona: Persona, path: string, screens: Iterable<string> = PLATFORM_SCREEN_PATHS):
  "allowed" | "denied" | null {
  if (!isPlatformPath(path, screens)) return null;
  return persona === "platform" ? "allowed" : "denied";
}

/** What a platform page renders for the session it has: nothing while the session is not known yet (`pending`: still
 *  being checked, unconfirmed or signed out, when the application shell shows its own state), the page itself for the
 *  Super Admin, and Access denied for anyone else. Nothing of the page is rendered, and so nothing is requested, unless
 *  this is `allowed`. */
export type PlatformGate = "pending" | "allowed" | "denied";
export function platformGate(me: SessionActor | null | undefined): PlatformGate {
  if (!me) return "pending";
  return personaOf(me) === "platform" ? "allowed" : "denied";
}
