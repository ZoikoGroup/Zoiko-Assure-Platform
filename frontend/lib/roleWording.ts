/* How role explanations name the signed-in person's roles. Display only: nothing here decides what anyone may do (the
   backend authorises every request; lib/roles.ts useCan only shapes the screen).

   `Me.roles` (lib/actor.tsx) lists the roles held organisation- or platform-wide. A role held for one legal entity is
   only in `role_assignments`, so a person with an empty `roles` may still hold roles: an explanation says "No
   organisation-wide role" for them, never "none".

   An explanation names the roles after a colon, at the end of its sentence ("Not available to your role: Encoding
   Engineer – Zoiko."). Some role names carry a qualifier in brackets ("Encoding Engineer (Zoiko)"); there it follows a
   dash instead, so no explanation nests brackets ("your role (Encoding Engineer (Zoiko))"). The words of each role
   name are kept as they are.

   Pure, with no imports, so lib/roleWording.test.mjs runs it under Node's built-in test runner. */

/** What a role explanation shows in place of role names when the person holds no organisation-wide role. */
export const NO_WIDE_ROLE = "No organisation-wide role";

/** A role name as an explanation shows it: a closing qualifier in brackets follows a dash instead ("Encoding Engineer
 *  (Zoiko)" → "Encoding Engineer – Zoiko", "Super Admin (Zoiko platform)" → "Super Admin – Zoiko platform"). */
export const roleInText = (label: string): string => label.trim().replace(/\s*\(([^()]+)\)$/, " – $1");

const named = (labels: readonly string[]) => labels.map(roleInText).filter(Boolean);

/** The roles an explanation names, from their labels (lib/roles.ts roleLabels): "Chief Compliance Officer, Risk
 *  Approver", "Encoding Engineer – Zoiko", or NO_WIDE_ROLE when there are none. */
export const rolesShown = (labels: readonly string[]): string => named(labels).join(", ") || NO_WIDE_ROLE;

/** Whom an explanation addresses: "your role", "your roles", or "you" when there is no organisation-wide role. */
export const rolesSubject = (labels: readonly string[]): string => {
  const n = named(labels).length;
  return n === 0 ? "you" : n === 1 ? "your role" : "your roles";
};

/** The end of an explanation: whom it addresses, then the roles after a colon. "your role: Encoding Engineer – Zoiko",
 *  "your roles: Chief Compliance Officer, Risk Approver", or "you: No organisation-wide role". */
export const toYourRoles = (labels: readonly string[]): string => `${rolesSubject(labels)}: ${rolesShown(labels)}`;

/** Why an action is unavailable (the disabled-action explanation): the person's roles, what the action needs and which
 *  organisation roles hold it. `labels` are the person's role labels; `needs` are permission descriptions; `heldBy` is
 *  empty when no organisation role holds any of them. */
export function unavailableText(labels: readonly string[], needs: readonly string[], heldBy: string): string {
  return `Not available to ${toYourRoles(labels)}. Needs “${needs.join("” or “")}”${heldBy ? `, held by ${heldBy}` : ""}.`;
}
