/* Organisation Admin appointment safeguard (SA3 · FE-03), shown in Create organisation and Appoint Organisation Admin.
   The acknowledgement adds friction, not prevention: the API takes no acknowledgement field
   (backend/app/routers/platform.py OrganisationIn and AdminSpec refuse unknown fields), so the server neither requires
   nor records it. The server itself now enforces what it can (security review D1): no password is ever returned to the
   Super Admin (the appointee chooses one through a single-use link emailed to them), every appointment is confirmed with
   the Super Admin's security key, and an organisation that already has an active Organisation Admin gets a new one only
   when another Super Admin approves, with its active admins told by email. BE-01 admin removal exists (SA5).

   Pure functions only, so lib/appointmentSafeguard.test.mjs checks every statement against the backend source it
   describes: what TENANT_OWNER may do (security.py), the audit record of an appointment (platform.py) and who can remove
   the role or deactivate the account, and when (iam.py ASSIGNABILITY and account_target, platform.py routes). */

/** What appointing an Organisation Admin means, as the backend implements it today. */
export function appointmentFacts(organisation: string): string[] {
  return [
    `The person you appoint can read all of ${organisation}'s regulatory records, including evidence, facts and assurance, administer the organisation and appoint its security administrators.`,
    `The appointment, with your account and the email address, is recorded in ${organisation}'s own audit trail, where people in the organisation who can read that trail will see it.`,
    "They choose their own password through a single-use link emailed to that address, which expires; nobody at Zoiko sees it. Zoiko staff must not hold access to customer data, so appointing an email address you control is not permitted.",
    `If ${organisation} already has an active Organisation Admin, the appointment takes effect only when another Super Admin approves it, and ${organisation}'s active Organisation Admins are told by email.`,
    "Only a Super Admin can later remove an Organisation Admin (confirmed with a security key) or deactivate their account, and neither is allowed while they are the organisation's only active Organisation Admin: their replacement must be appointed first. Suspending the whole organisation also ends their access.",
  ];
}

/** The statement the Super Admin acknowledges, naming the address entered. */
export const acknowledgementLabel = (email: string) =>
  `I confirm that ${email || "this email address"} belongs to the person being appointed and that I do not control it.`;

/** Email addresses are compared as the server stores them (trimmed, lower case; platform.py create and appoint). */
export const normaliseEmail = (email: string) => email.trim().toLowerCase();

/** The same plausibility check the appointment forms apply before they can be submitted. */
export const plausibleEmail = (email: string) => /.+@.+\..+/.test(email.trim());

/** Whether the acknowledgement covers `email`: it was given for that same address. Changing the address after
 *  acknowledging withdraws it, so it is always given for the address that will be sent. */
export const isAcknowledged = (ackFor: string | null, email: string) =>
  ackFor !== null && plausibleEmail(email) && ackFor === normaliseEmail(email);
