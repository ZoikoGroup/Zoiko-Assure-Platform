import { APPROVAL_STATUS_PATH, isPendingReview, isPublicAuthPath } from "./authFlow";

/**
 * Post-sign-in redirect target from the `?next=` parameter.
 *
 * Only an internal absolute path that resolves to exactly the current origin is honoured. Anything else (absolute or
 * protocol-relative URLs, backslash tricks such as `/\evil.example`, control characters, `javascript:` and other
 * schemes, unparsable values) falls back to "/". So do the public account pages (sign-in, registration, password reset
 * and the rest, lib/authFlow.ts): nobody is sent back to one after signing in. The returned value is the normalised
 * same-origin path, so the target that is navigated to is the one that was validated.
 *
 * The normalised path is checked as well as the raw text: dot segments ("/.//evil.example", "/..//evil.example",
 * "/%2e//evil.example") pass the raw checks but normalise to "//evil.example", which the browser reads as a
 * protocol-relative address of another site. So a normalised path that begins with "//" falls back to "/", and the value
 * returned must itself resolve to this origin.
 */
export function safeNextPath(raw: string | null | undefined, origin: string): string {
  if (!raw || !raw.startsWith("/") || raw.startsWith("//") || /[\\\u0000-\u001f\u007f]/.test(raw)) return "/";
  let url: URL;
  try {
    url = new URL(raw, origin);
  } catch {
    return "/";
  }
  if (url.origin !== origin || url.pathname.startsWith("//") || isPublicAuthPath(url.pathname)) return "/";
  const target = `${url.pathname}${url.search}${url.hash}`;
  return new URL(target, origin).origin === origin ? target : "/";
}

/**
 * Where a signed-in account goes from the sign-in pages (components/auth/hooks.ts destinationFor): the `?next=` page, with
 * its query and fragment, when it is a safe same-origin address (safeNextPath) whose screen `mayOpen` says this account
 * can use (components/nav.ts canOpen: the Shell's own rules, the Super Admin's platform screens and registry records
 * included); otherwise "/", every account's own dashboard. An organisation awaiting review goes to its review status
 * page whatever was asked. The result is never a public account page, so it cannot lead back to sign-in. Routing only:
 * the backend authorises every request.
 */
export function signInDestination(me: { tenant_status?: string | null }, next: string | null | undefined, origin: string,
  mayOpen: (pathname: string) => boolean): string {
  if (isPendingReview(me)) return APPROVAL_STATUS_PATH;
  const target = safeNextPath(next, origin);
  return mayOpen(new URL(target, origin).pathname) ? target : "/";
}
