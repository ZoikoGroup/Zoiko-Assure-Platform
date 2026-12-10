"use client";

/* Microsoft, Google, Apple and Company SSO (OpenID Connect, backend app/federation.py). A button is enabled only when the
   backend reports the provider configured (GET /auth/options). Starting one keeps a random value in this tab
   (sessionStorage) and sends only its SHA-256, so only this tab can collect the result when the provider sends the
   browser back (app/login/sso). First use creates the account through onboarding; later uses sign in to the same
   account; an email that already has an account is connected only after that account's password is entered. */

import { useState } from "react";
import { Building2, ChevronRight, Info, Loader2 } from "lucide-react";
import { publicPost } from "@/lib/authApi";
import { authErrorText, clearSsoBinding, randomHex, saveSsoBinding, sha256Hex, type ProviderId, type ProviderOption } from "@/lib/authFlow";
import { Notice } from "./fields";

type Glyph = (props: { className?: string }) => React.ReactElement;

const ICONS: Record<ProviderId, Glyph> = {
  microsoft: MicrosoftLogo,
  google: GoogleLogo,
  apple: AppleLogo,
  sso: ({ className }) => <Building2 strokeWidth={1.75} className={`text-navy-800 ${className}`} />,
};

const DEFAULT_PROVIDERS: ProviderOption[] = [
  { id: "microsoft", label: "Microsoft", enabled: false }, { id: "google", label: "Google", enabled: false },
  { id: "apple", label: "Apple", enabled: false }, { id: "sso", label: "Company SSO", enabled: false },
];

/**
 * `providers`: from GET /auth/options; null while it loads (every button disabled, no note).
 * `verb`: "Continue with" on sign-in, "Sign up with" on registration.
 * `compact`: two columns of short buttons (registration, where the form is long).
 * `only`: show just this provider (continuing a registration that was started with it).
 * `next`: the page to open after a sign-in that ends in a session.
 */
export function SsoButtons({ providers, verb = "Continue with", compact = false, only, next, disabled = false }: {
  providers: ProviderOption[] | null; verb?: string; compact?: boolean; only?: string | null; next?: string | null; disabled?: boolean;
}) {
  const [starting, setStarting] = useState<ProviderId | null>(null);
  const [error, setError] = useState<string | null>(null);
  const list = (providers ?? DEFAULT_PROVIDERS).filter((p) => !only || p.id === only);
  const loaded = providers !== null;
  const anyEnabled = list.some((p) => p.enabled);

  const start = async (p: ProviderOption) => {
    if (starting || !p.enabled) return;
    setStarting(p.id);
    setError(null);
    try {
      if (!globalThis.crypto?.subtle) throw new Error("insecure context");  // Web Crypto needs https (or localhost)
      const binding = randomHex(32);
      const binding_hash = await sha256Hex(binding);
      saveSsoBinding(binding);
      const r = await publicPost<{ authorize_url: string }>(`/auth/sso/${p.id}/start`, { binding_hash, next: next || null });
      const url = new URL(r.authorize_url);
      if (url.protocol !== "https:") throw new Error("provider address is not https");
      window.location.assign(url.toString());  // the page stays busy until the browser leaves for the provider
    } catch (e) {
      clearSsoBinding();
      setError(authErrorText(e, `${p.label} sign-in couldn't be started. Please try again.`));
      setStarting(null);
    }
  };

  return (
    <div>
      {error && <Notice tone="error" className="mb-(--lg-gap-xs)">{error}</Notice>}
      <ul className={`grid gap-(--lg-gap-xs) ${compact ? "grid-cols-2" : ""}`}>
        {list.map((p) => {
          const Icon = ICONS[p.id] ?? ICONS.sso;
          const off = !p.enabled || disabled || (!!starting && starting !== p.id);
          const label = compact ? p.label : `${verb} ${p.label}`;
          return (
            <li key={p.id}>
              <button type="button" onClick={() => void start(p)} disabled={off} aria-busy={starting === p.id}
                aria-describedby={loaded && !p.enabled ? "sso-unavailable" : undefined}
                aria-label={compact ? `${verb} ${p.label}` : undefined}
                className={`flex h-(--lg-sso-h) w-full items-center gap-3 rounded-lg border text-left text-(length:--lg-text) font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-navy-400 ${compact ? "pl-3 pr-2" : "pl-4 pr-3"} ${p.enabled
                  ? "border-[#cfd7e0] bg-white text-navy-950 hover:border-[#b7c3cf] hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60"
                  : "cursor-not-allowed border-[#dfe4ea] bg-[#fafbfc] text-slate-500"}`}>
                <span aria-hidden className={`flex w-6 shrink-0 justify-center ${p.enabled ? "" : "opacity-60"}`}>
                  {starting === p.id ? <Loader2 className="size-5 text-navy-700 motion-safe:animate-spin" /> : <Icon className="size-5" />}
                </span>
                <span className="min-w-0 flex-1 truncate">{label}</span>
                {!compact && <ChevronRight size={18} aria-hidden className="shrink-0 text-slate-400" />}
              </button>
            </li>
          );
        })}
      </ul>
      {loaded && !list.every((p) => p.enabled) && (
        <p id="sso-unavailable" className="mt-(--lg-gap-xs) flex items-start gap-1.5 text-[12px] leading-4 text-slate-600">
          <Info size={14} aria-hidden className="mt-0.5 shrink-0 text-slate-500" />
          {anyEnabled ? "Options shown greyed out aren't configured for this workspace." : "Single sign-on isn't configured for this workspace yet."}
        </p>
      )}
    </div>
  );
}

// Provider marks, drawn to each provider's published logo colours.
function MicrosoftLogo({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 21 21" aria-hidden className={className}>
      <rect x="1" y="1" width="9" height="9" fill="#f25022" /><rect x="11" y="1" width="9" height="9" fill="#7fba00" />
      <rect x="1" y="11" width="9" height="9" fill="#00a4ef" /><rect x="11" y="11" width="9" height="9" fill="#ffb900" />
    </svg>
  );
}

function GoogleLogo({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 48 48" aria-hidden className={className}>
      <path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z" />
      <path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z" />
      <path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z" />
      <path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z" />
    </svg>
  );
}

function AppleLogo({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 24 24" aria-hidden className={className}>
      <path fill="#111" d="M12.152 6.896c-.948 0-2.415-1.078-3.96-1.04-2.04.027-3.91 1.183-4.961 3.014-2.117 3.675-.546 9.103 1.519 12.09 1.013 1.454 2.208 3.09 3.792 3.039 1.52-.065 2.09-.987 3.935-.987 1.831 0 2.35.987 3.96.948 1.637-.026 2.676-1.48 3.676-2.948 1.156-1.688 1.636-3.325 1.662-3.415-.039-.013-3.182-1.221-3.22-4.857-.026-3.04 2.48-4.494 2.597-4.559-1.429-2.09-3.623-2.324-4.39-2.376-2-.156-3.675 1.09-4.61 1.09zM15.53 3.83c.843-1.012 1.4-2.427 1.245-3.83-1.207.052-2.662.805-3.532 1.818-.78.896-1.454 2.338-1.273 3.714 1.338.104 2.715-.688 3.559-1.701" />
    </svg>
  );
}
