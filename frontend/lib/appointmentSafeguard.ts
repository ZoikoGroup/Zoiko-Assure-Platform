/* Organisation Admin appointment safeguard (SA3 · FE-03): an interim safeguard for SA1 finding S-01, shown in Create
   organisation and Appoint Organisation Admin. It adds friction, not prevention: the API takes no acknowledgement field
   (backend/app/routers/platform.py OrganisationIn and AdminSpec refuse unknown fields), so the server neither requires
   nor records it, and the temporary password is still returned to the Super Admin. The lasting fix is backend work
   (SA1 BE-05 invitation onboarding); BE-01 admin removal now exists (SA5, behind a security-key step-up).

   Pure functions only, so lib/appointmentSafeguard.test.mjs checks every statement against the backend source it
   describes: what TENANT_OWNER may do (security.py), the audit record of an appointment (platform.py) and who can remove
   the role or deactivate the account, and when (iam.py ASSIGNABILITY and account_target, platform.py routes). */

/** What appointing an Organisation Admin means, as the backend implements it today. */
export function appointmentFacts(organisation: string): string[] {
  return [
    `The person you appoint can read all of ${organisation}'s regulatory records, including evidence, facts and assurance, administer the organisation and appoint its security administrators.`,
    `The appointment, with your account and the email address, is recorded in ${organisation}'s own audit trail, where people in the organisation who can read that trail will see it.`,
    "You will see their temporary password once. Zoiko staff must not hold access to customer data, so appointing an email address you control, or signing in with that password yourself, is not permitted.",
    "Only a Super Admin can later remove an Organisation Admin (confirmed with a security key) or deactivate their account, and neither is allowed while they are the organisation's only active Organisation Admin: their replacement must be appointed first. Suspending the whole organisation also ends their access.",
  ];
}

/** The statement the Super Admin acknowledges, naming the address entered. */
export const acknowledgementLabel = (email: string) =>
  `I confirm that ${email || "this email address"} belongs to the person being appointed, that I do not control it, and that I will pass the temporary password to them securely.`;

/** Email addresses are compared as the server stores them (trimmed, lower case; platform.py create and appoint). */
export const normaliseEmail = (email: string) => email.trim().toLowerCase();

/** The same plausibility check the appointment forms apply before they can be submitted. */
export const plausibleEmail = (email: string) => /.+@.+\..+/.test(email.trim());

/** Whether the acknowledgement covers `email`: it was given for that same address. Changing the address after
 *  acknowledging withdraws it, so it is always given for the address that will be sent. */
export const isAcknowledged = (ackFor: string | null, email: string) =>
  ackFor !== null && plausibleEmail(email) && ackFor === normaliseEmail(email);
