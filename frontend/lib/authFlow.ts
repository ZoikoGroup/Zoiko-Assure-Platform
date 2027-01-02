/* Registration-first account access: the rules the public account pages share (sign in, register, verify email,
   onboarding, password reset, federated sign-in). The backend decides every outcome (app/auth.py, app/registration.py,
   app/federation.py); this module only routes, validates for early feedback, words the answers and keeps the short-lived
   hand-offs between pages. No React and no requests, so lib/authFlow.test.mjs runs it in Node. */

import { ApiError } from "./errors";

/* ------------------------------------------------------------------------------------------------ public pages */

/** The pages a signed-out visitor may open. Every other page is protected: lib/actor.tsx sends a signed-out visitor to
 *  /register on a device that has never signed in, and to /login on one that has (isReturningDevice). The backend
 *  refuses every protected request without a session whatever the browser shows. */
export const PUBLIC_AUTH_PATHS = [
  "/login", "/login/sso", "/register", "/verify-email", "/onboarding", "/forgot-password", "/reset-password",
  "/admin-enrolment", "/accept-invitation", "/legal/terms", "/legal/privacy",
] as const;

const normalise = (path: string) => (path.length > 1 && path.endsWith("/") ? path.slice(0, -1) : path);

/** Whether `path` (a pathname, no query) is one of PUBLIC_AUTH_PATHS. */
export function isPublicAuthPath(path: string | null | undefined): boolean {
  return !!path && (PUBLIC_AUTH_PATHS as readonly string[]).includes(normalise(path));
}

/** The browser tab title of each public page. */
export const PUBLIC_PAGE_TITLES: Record<(typeof PUBLIC_AUTH_PATHS)[number], string> = {
  "/login": "Sign in",
  "/login/sso": "Signing in",
  "/register": "Create your account",
  "/verify-email": "Verify your email",
  "/onboarding": "Set up your organisation",
  "/forgot-password": "Forgot password",
  "/reset-password": "Reset password",
  "/admin-enrolment": "Set up your account",
  "/accept-invitation": "Accept your invitation",
  "/legal/terms": "Terms of Service",
  "/legal/privacy": "Privacy Policy",
};

export function publicPageTitle(path: string): string | null {
  return isPublicAuthPath(path) ? PUBLIC_PAGE_TITLES[normalise(path) as (typeof PUBLIC_AUTH_PATHS)[number]] : null;
}

/* --------------------------------------------------------------------------------------- organisation review */

/** A self-registered organisation awaits the Zoiko Assure team's review (app/registration.py): its people may sign in,
 *  but the backend refuses them every route that needs a principal (app/security.py get_ctx, 403
 *  ORGANISATION_PENDING_REVIEW), so the app shows them only the review status, at APPROVAL_STATUS_PATH. */
export const PENDING_REVIEW = "PENDING_REVIEW";
export const APPROVAL_STATUS_PATH = "/approval-status";

/** Whether the signed-in account's organisation awaits review (GET /auth/session `actor.tenant_status`). */
export const isPendingReview = (me: { tenant_status?: string | null } | null | undefined) => me?.tenant_status === PENDING_REVIEW;

/** Where a signed-in account belongs when it is on `path`: a pending organisation's people only on the review status
 *  page, everyone else anywhere but there. null: stay. */
export function reviewRedirect(path: string, pending: boolean): string | null {
  const here = normalise(path) === APPROVAL_STATUS_PATH;
  if (pending) return here ? null : APPROVAL_STATUS_PATH;
  return here ? "/" : null;
}

/** Where a signed-out visitor is sent from protected page `path` (its address within the site, with any query and
 *  fragment): a device that has signed in before goes to sign-in, any other to registration (every new user registers
 *  first). The page they asked for travels as `?next=`, except the bare dashboard, which is where both pages lead anyway.
 *  It is checked again after sign-in (lib/redirect.ts signInDestination), never trusted as sent. */
export function signedOutDestination(path: string, returning: boolean): string {
  const base = returning ? "/login" : "/register";
  return path && path !== "/" ? `${base}?next=${encodeURIComponent(path)}` : base;
}

/* ------------------------------------------------------------------------------------------------- validation */

const EMAIL_FORMAT = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/** The backend's password policy (app/auth.py password_policy_ok), checked here only for early feedback. */
export const PASSWORD_POLICY = "At least 10 characters, with upper- and lower-case letters and a digit.";
export const meetsPasswordPolicy = (pw: string) =>
  pw.length >= 10 && pw.toLowerCase() !== pw && pw.toUpperCase() !== pw && /\p{Nd}/u.test(pw);

export function emailError(email: string): string | undefined {
  const v = email.trim();
  if (!v) return "Enter your work email address.";
  if (v.length > 200 || !EMAIL_FORMAT.test(v)) return "Enter a valid email address, such as name@company.com.";
  return undefined;
}

/** Names and titles: 2-120 characters on one line (app/registration.py Name). */
export function nameError(value: string, what: string, max = 120): string | undefined {
  const v = value.trim();
  if (!v) return `Enter your ${what}.`;
  if (v.length < 2) return `Your ${what} needs at least 2 characters.`;
  if (v.length > max) return `Your ${what} can be at most ${max} characters.`;
  if (/[\u0000-\u001f\u007f]/.test(v)) return `Your ${what} can't contain control characters.`;
  return undefined;
}

export function newPasswordError(pw: string, email?: string): string | undefined {
  if (!pw) return "Create a password.";
  if (pw.length > 256) return "Use at most 256 characters.";
  if (!meetsPasswordPolicy(pw)) return "Use at least 10 characters, with upper- and lower-case letters and a digit.";
  if (email && pw.trim().toLowerCase() === email.trim().toLowerCase()) return "Your password can't be your email address.";
  return undefined;
}

export const confirmError = (pw: string, confirm: string) =>
  !confirm ? "Confirm your password." : confirm !== pw ? "Passwords don't match." : undefined;

const compact = <T extends Record<string, string | undefined>>(errors: T): Partial<T> => {
  for (const k of Object.keys(errors)) if (!errors[k]) delete errors[k];
  return errors;
};

/** Step 1 of registration: the person and their sign-in. */
export type AccountForm = {
  display_name: string; email: string; password: string; confirm: string; accept_terms: boolean; accept_privacy: boolean;
};

export const TERMS_REQUIRED_TEXT = "Accept the Terms of Service to create an account.";
export const PRIVACY_REQUIRED_TEXT = "Accept the Privacy Policy to create an account.";

/** Field errors for step 1, in the order the fields appear (the first is focused). */
export function accountErrors(f: AccountForm): Partial<Record<keyof AccountForm, string>> {
  return compact({
    display_name: nameError(f.display_name, "full name"),
    email: emailError(f.email),
    password: newPasswordError(f.password, f.email),
    confirm: confirmError(f.password, f.confirm),
    accept_terms: f.accept_terms ? undefined : TERMS_REQUIRED_TEXT,
    accept_privacy: f.accept_privacy ? undefined : PRIVACY_REQUIRED_TEXT,
  });
}

/** The industries a registrant chooses from (app/registration.py INDUSTRIES, same codes and order). */
export const INDUSTRIES = [
  { code: "BANKING", label: "Banking" },
  { code: "INSURANCE", label: "Insurance" },
  { code: "ASSET_MANAGEMENT", label: "Asset and wealth management" },
  { code: "PAYMENTS_FINTECH", label: "Payments and fintech" },
  { code: "HEALTHCARE_LIFE_SCIENCES", label: "Healthcare and life sciences" },
  { code: "TECHNOLOGY", label: "Technology and software" },
  { code: "TELECOMMUNICATIONS", label: "Telecommunications" },
  { code: "ENERGY_UTILITIES", label: "Energy and utilities" },
  { code: "MANUFACTURING", label: "Manufacturing" },
  { code: "RETAIL_CONSUMER", label: "Retail and consumer" },
  { code: "PROFESSIONAL_SERVICES", label: "Professional services" },
  { code: "PUBLIC_SECTOR", label: "Public sector" },
  { code: "OTHER", label: "Other" },
] as const;

/** Organisation sizes by number of employees (app/registration.py ORGANISATION_SIZES, same codes and order). */
export const ORGANISATION_SIZES = [
  { code: "1-49", label: "1–49 employees" },
  { code: "50-249", label: "50–249 employees" },
  { code: "250-999", label: "250–999 employees" },
  { code: "1000-4999", label: "1,000–4,999 employees" },
  { code: "5000+", label: "5,000 or more employees" },
] as const;

export const industryLabel = (code: string | null | undefined) => INDUSTRIES.find((i) => i.code === code)?.label ?? code ?? "";
export const sizeLabel = (code: string | null | undefined) => ORGANISATION_SIZES.find((s) => s.code === code)?.label ?? code ?? "";

/** Step 2 of registration: the organisation, created PENDING_REVIEW once the email is verified. */
export type OrganisationForm = {
  name: string; website: string; country: string; industry: string; size: string; phone: string; address: string;
};
export const EMPTY_ORGANISATION: OrganisationForm = { name: "", website: "", country: "", industry: "", size: "", phone: "", address: "" };

const HOST = /^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;

/** The backend's website rule (app/registration.py _website): optional; a bare domain is read as https://. */
export function websiteError(value: string): string | undefined {
  const v = value.trim();
  if (!v) return undefined;
  const message = "Enter a web address such as https://example.com, or leave it blank.";
  if (/\s/.test(v) || v.length > 300) return message;
  const url = /^https?:\/\//i.test(v) ? v : `https://${v}`;
  try {
    const u = new URL(url);
    if (!/^https?:$/.test(u.protocol) || u.username || u.password || !HOST.test(u.hostname.toLowerCase())) return message;
  } catch { return message; }
  return undefined;
}

/** The backend's phone rule (app/registration.py _phone): digits with spaces, brackets, dots, dashes or slashes, an
 *  optional leading +, and 6 to 20 digits. */
export function phoneError(value: string): string | undefined {
  const v = value.trim().replace(/\s+/g, " ");
  if (!v) return "Enter a business phone number.";
  const digits = (v.match(/[0-9]/g) ?? []).length;
  if (v.length > 40 || !/^\+?[0-9][0-9 ().\-/]*[0-9]$/.test(v) || digits < 6 || digits > 20) {
    return "Enter a phone number with its country code, such as +44 20 7946 0000.";
  }
  return undefined;
}

/** Field errors for step 2, in the order the fields appear. */
export function organisationErrors(f: OrganisationForm): Partial<Record<keyof OrganisationForm, string>> {
  const name = f.name.trim();
  return compact({
    name: !name ? "Enter your organisation's name." : name.length < 2 ? "The organisation name needs at least 2 characters."
      : name.length > 200 ? "The organisation name can be at most 200 characters." : /[\u0000-\u001f\u007f]/.test(name)
      ? "The organisation name can't contain control characters." : undefined,
    website: websiteError(f.website),
    country: /^[A-Z]{2}$/.test(f.country) ? undefined : "Choose the country where your organisation is registered.",
    industry: INDUSTRIES.some((i) => i.code === f.industry) ? undefined : "Choose your industry.",
    size: ORGANISATION_SIZES.some((s) => s.code === f.size) ? undefined : "Choose your organisation's size.",
    phone: phoneError(f.phone),
    address: f.address.trim().length > 300 ? "The address can be at most 300 characters."
      : /[\u0000-\u001f\u007f]/.test(f.address.trim()) ? "Write the address on one line." : undefined,
  });
}

/** The organisation as POST /auth/register and /auth/onboarding take it (app/registration.py OrganisationDetails). */
export function organisationBody(f: OrganisationForm) {
  return {
    name: f.name.trim(), website: f.website.trim() || null, country: f.country, industry: f.industry, size: f.size,
    phone: f.phone.trim().replace(/\s+/g, " "), address: f.address.trim().replace(/\s+/g, " ") || null,
  };
}

/** POST /auth/register's body (app/registration.py RegisterIn). The confirmation never leaves the browser. */
export function registrationBody(a: AccountForm, o: OrganisationForm) {
  return {
    display_name: a.display_name.trim(), email: a.email.trim(), password: a.password,
    accept_terms: a.accept_terms, accept_privacy: a.accept_privacy, organisation: organisationBody(o),
  };
}

/* ---------------------------------------------------------------------------------------------- server answers */

export type ProviderId = "microsoft" | "google" | "apple" | "sso";
export type ProviderOption = { id: ProviderId; label: string; enabled: boolean };

/** GET /auth/options: what the account pages may offer. */
export type AuthOptions = {
  self_registration: boolean; password_reset: boolean; providers: ProviderOption[]; terms_version: string;
  /** Development only: verification and reset emails are written to backend/var/mail-outbox instead of being sent. */
  development_outbox: boolean;
};

/** What a registrant may see of their own registration (app/registration.py registration_view). */
export type RegistrationView = {
  email: string; display_name: string; company_name: string | null; job_title: string | null; terms_accepted: boolean;
  privacy_accepted?: boolean; organisation?: ReturnType<typeof organisationBody> | null;
  method: "password" | "provider"; provider: string | null;
};

/** POST /auth/register/verify: REGISTERED, the organisation was created and awaits review (sign in next); VERIFIED,
 *  the email is verified and sign-in continues to onboarding (federated registrations). */
export type VerifyResult =
  | { status: "REGISTERED"; email: string; display_name: string; organisation: { name: string; status: string } }
  | ({ status: "VERIFIED" } & RegistrationView);

/** The answer that sends a verified registrant to onboarding: a one-time token, never a session. */
export type OnboardingHandoff = { onboarding_required: true; onboarding_token: string; registration: RegistrationView };

export const isOnboardingHandoff = (v: unknown): v is OnboardingHandoff =>
  !!v && typeof v === "object" && (v as OnboardingHandoff).onboarding_required === true
  && typeof (v as OnboardingHandoff).onboarding_token === "string" && !!(v as OnboardingHandoff).registration;

/** The reason code of a refusal (`{"detail": {"error": CODE, "message": ...}}`), or null. */
export function errorCode(e: unknown): string | null {
  if (!(e instanceof ApiError)) return null;
  const d = e.detail as { error?: unknown } | null;
  return d && typeof d === "object" && typeof d.error === "string" ? d.error : null;
}

/** Fixed wording for the account pages' refusals, by reason code. The server's own text is never shown. */
const MESSAGES: Record<string, string> = {
  REGISTRATION_DISABLED: "Self-service registration isn't available. Contact your organisation's administrator for access.",
  EMAIL_UNAVAILABLE: "We can't send email right now, so this step isn't available. Please try again later.",
  WEAK_PASSWORD: "Use at least 10 characters, with upper- and lower-case letters and a digit, and not your email address.",
  SAME_PASSWORD: "Choose a new password that differs from your current one.",
  TERMS_REQUIRED: "Accept the Terms of Service to continue.",
  PRIVACY_REQUIRED: "Accept the Privacy Policy to continue.",
  ORGANISATION_REQUIRED: "Enter your organisation's details to continue.",
  ORGANISATION_PENDING_REVIEW: "Your organisation is awaiting review by the Zoiko Assure team. Its workspace opens once the registration is approved.",
  ORGANISATION_REJECTED: "Your organisation's registration was not approved, so its accounts can't sign in. Contact Zoiko Assure support if you think this is a mistake.",
  TOKEN_INVALID: "This link has expired or has already been used.",
  ACCOUNT_EXISTS: "An account with this email address already exists. Sign in instead.",
  EMAIL_NOT_VERIFIED: "Verify your email address to continue. Open the link we sent you, or ask for a new one below.",
  PASSWORD_REQUIRED: "Enter the password you chose when you registered.",
  PASSWORD_MISMATCH: "That isn't the password this registration was made with. If you registered more than once, use the password you chose most recently.",
  REGISTRATION_LOCKED: "Too many incorrect passwords. Wait 15 minutes, then try again.",
  LINK_INVALID: "The single sign-on connection expired. Sign in with your password, then use the provider again to connect it.",
  RATE_LIMITED: "Too many attempts from this network. Wait a few minutes and try again.",
  PROVIDER_UNAVAILABLE: "This sign-in option isn't available right now.",
  PROVIDER_DENIED: "Sign-in was cancelled at the provider, so nothing changed.",
  ACCOUNT_UNAVAILABLE: "This account can't sign in. Contact your organisation's administrator.",
  ORGANISATION_SUSPENDED: "Sign-in is disabled because your organisation's access is suspended. Contact your administrator.",
  SSO_EMAIL_REQUIRED: "The provider didn't share an email address, so we can't create or find your account.",
  SSO_EMAIL_UNVERIFIED: "The provider didn't confirm your email address, so it can't be used to create an account. Register with your email address and a password instead; you can connect the provider once your account exists.",
  REGISTRATION_IN_PROGRESS: "You've already started registering with this email address. Sign in with your password to finish setting up.",
  ACCOUNT_NOT_ELIGIBLE: "This account can't use single sign-on. Sign in with your email address and password.",
  SSO_HANDOFF_INVALID: "This sign-in has expired or was started in another browser. Please try again.",
  SSO_STATE_INVALID: "This sign-in has expired or was started in another browser. Please try again.",
  SSO_TOKEN_INVALID: "The provider's answer couldn't be verified, so you weren't signed in. Please try again.",
};
// The provider's token was refused or failed a check (issuer, audience, nonce, expiry): one wording, as the backend
// gives one (app/federation.py GENERIC_REFUSAL), so the page reveals nothing about which check failed.
for (const code of ["SSO_TOKEN_REJECTED", "SSO_ISSUER_MISMATCH", "SSO_AUDIENCE_MISMATCH", "SSO_NONCE_MISMATCH", "SSO_TOKEN_EXPIRED"]) {
  MESSAGES[code] = MESSAGES.SSO_TOKEN_INVALID;
}

export const messageFor = (code: string | null | undefined): string | null => (code && MESSAGES[code]) || null;

/** The wording for a failed account-page request: no answer, a server fault, a known refusal, or `fallback`. */
export function authErrorText(e: unknown, fallback: string): string {
  if (e instanceof ApiError) {
    if (e.status === 0) return "Couldn't reach the Zoiko Assure server. Check your connection and try again.";
    if (e.status === 429) return MESSAGES.RATE_LIMITED;
    const known = messageFor(errorCode(e));
    if (known) return known;
    if (e.status >= 500) return "This isn't available right now because of a server problem. Please try again shortly.";
  }
  return fallback;
}

/* -------------------------------------------------------------------------------------- hand-offs between pages */

/** localStorage: this browser has signed in before, so a signed-out visit goes to sign-in rather than registration. */
export const RETURNING_KEY = "za-returning-device";
/** sessionStorage (this tab): the onboarding hand-off between sign-in (or federated sign-in) and /onboarding. */
export const ONBOARDING_KEY = "za-onboarding";
/** sessionStorage: the random value whose SHA-256 a federated sign-in was started with (only this tab can finish it). */
export const SSO_BINDING_KEY = "za-sso-binding";
/** sessionStorage (this tab): the address a just-verified registrant signs in with, so the sign-in page can fill it in
 *  without the address travelling in the URL. Read once and removed. */
export const SIGNIN_EMAIL_KEY = "za-signin-email";
/** sessionStorage: a federated identity waiting to be connected to an existing account at its next password sign-in. */
export const SSO_LINK_KEY = "za-sso-link";

type StorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;
const store = (kind: "local" | "session"): StorageLike | null => {
  try { return typeof window === "undefined" ? null : kind === "local" ? window.localStorage : window.sessionStorage; } catch { return null; }
};
const read = (kind: "local" | "session", key: string): string | null => { try { return store(kind)?.getItem(key) ?? null; } catch { return null; } };
const write = (kind: "local" | "session", key: string, value: string | null) => {
  try { if (value === null) store(kind)?.removeItem(key); else store(kind)?.setItem(key, value); } catch {}
};

export const isReturningDevice = () => read("local", RETURNING_KEY) === "1";
export const markReturningDevice = () => write("local", RETURNING_KEY, "1");

/** The hand-off keeps for the onboarding token's own lifetime (one hour, app/registration.py ONBOARDING_TTL). */
const ONBOARDING_MAX_AGE_MS = 60 * 60 * 1000;

export function saveOnboarding(h: OnboardingHandoff) {
  write("session", ONBOARDING_KEY, JSON.stringify({ token: h.onboarding_token, registration: h.registration, saved_at: Date.now() }));
}
export function readOnboarding(): { token: string; registration: RegistrationView } | null {
  try {
    const v = JSON.parse(read("session", ONBOARDING_KEY) ?? "null");
    if (!v || typeof v.token !== "string" || !v.registration || typeof v.saved_at !== "number") return null;
    if (Date.now() - v.saved_at > ONBOARDING_MAX_AGE_MS) { clearOnboarding(); return null; }
    return { token: v.token, registration: v.registration };
  } catch { return null; }
}
export const clearOnboarding = () => write("session", ONBOARDING_KEY, null);

export type PendingLink = { ticket: string; email: string; provider_label: string };
export const savePendingLink = (l: PendingLink) => write("session", SSO_LINK_KEY, JSON.stringify({ ...l, saved_at: Date.now() }));
/** A pending connection keeps for the link ticket's lifetime (15 minutes, app/federation.py LINK_TTL). */
export function readPendingLink(): PendingLink | null {
  try {
    const v = JSON.parse(read("session", SSO_LINK_KEY) ?? "null");
    if (!v || typeof v.ticket !== "string" || typeof v.email !== "string" || Date.now() - v.saved_at > 15 * 60 * 1000) return null;
    return { ticket: v.ticket, email: v.email, provider_label: String(v.provider_label ?? "your provider") };
  } catch { return null; }
}
export const clearPendingLink = () => write("session", SSO_LINK_KEY, null);

export const saveSsoBinding = (binding: string) => write("session", SSO_BINDING_KEY, binding);
export const readSsoBinding = () => read("session", SSO_BINDING_KEY);
export const clearSsoBinding = () => write("session", SSO_BINDING_KEY, null);

const hex = (bytes: Uint8Array) => Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");

/** A random value of `bytes` bytes, as hex (64 characters for the default 32). */
export function randomHex(bytes = 32): string {
  const a = new Uint8Array(bytes);
  crypto.getRandomValues(a);
  return hex(a);
}

/** SHA-256 of `text` (UTF-8), as lower-case hex: what the backend stores of the binding (app/registration.py token_hash). */
export async function sha256Hex(text: string): Promise<string> {
  return hex(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text))));
}

/* ----------------------------------------------------------------------------------------------- countries */

/** ISO 3166-1 alpha-2 codes for the country of the organisation (its first legal entity); names come from Intl.DisplayNames. */
export const COUNTRY_CODES = (
  "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD " +
  "CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF " +
  "GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN " +
  "KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA " +
  "NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI " +
  "SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI " +
  "VN VU WF WS YE YT ZA ZM ZW"
).split(" ");

/** Every country as { code, name }, sorted by name in `locale`. */
export function countryOptions(locale = "en"): { code: string; name: string }[] {
  let names: Intl.DisplayNames | null = null;
  try { names = new Intl.DisplayNames([locale], { type: "region" }); } catch {}
  return COUNTRY_CODES.map((code) => ({ code, name: names?.of(code) ?? code }))
    .sort((a, b) => a.name.localeCompare(b.name, locale));
}
