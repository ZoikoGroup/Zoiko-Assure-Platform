# Putting the public assistant (Evidox) on the website repo

Draft. I have not seen the website repository, so this assumes it is a React or Next.js (Tailwind) site. If it is something else
(WordPress, plain HTML, Vue), the widget needs a small framework-neutral wrapper instead; tell me which.

## What lives where

| Piece | Location | Notes |
|---|---|---|
| Evidox API (own process, own database) | `backend/app/evidox/` in this repo | Deploy as a separate service. Never inside the tenant API. |
| Widget UI | `frontend/components/evidox/EvidoxWidget.tsx` | Self-contained. Imports only React, `lucide-react` and `lib/evidox/*`. |
| Widget client and state | `frontend/lib/evidox/evidox.ts`, `conversation.ts` | Pure TypeScript, no tenant imports. |
| Logo mark | `frontend/components/evidox/ZoikoMark.tsx` | Imported by the widget. |
| Voice (dictation, read aloud) | `frontend/lib/voice/voice.ts`, `frontend/components/voice/VoiceControls.tsx` | Browser speech only, no tenant imports. |
| Tests | `frontend/lib/evidox/evidox.test.mjs` | Copy with the code. |

## Steps in the website repo

1. Copy `lib/evidox/evidox.ts`, `lib/evidox/conversation.ts`, `lib/evidox/evidox.test.mjs`, `components/evidox/EvidoxWidget.tsx`,
   `components/evidox/ZoikoMark.tsx`, `lib/voice/voice.ts` and `components/voice/VoiceControls.tsx`. Copy them again whenever they change here.
   Keep the `@/...` import alias working, or change the imports at the top of the widget.
2. Install `lucide-react` if the site lacks it. The widget uses Tailwind utility classes, so the site needs Tailwind (the colour
   names `navy-*` and `slate-*` should map to the site's palette, or edit the classes). Tailwind has no `navy` scale of its own:
   copy the `--color-navy-*` values from `frontend/app/globals.css`, and the `za-*` animations from the same file.
3. Render `<EvidoxWidget />` once in the public layout. It renders nothing unless enabled.
4. Environment (build time, no secrets):
   ```
   NEXT_PUBLIC_EVIDOX_ENABLED=true
   NEXT_PUBLIC_EVIDOX_API_BASE=https://<evidox-api-host>
   NEXT_PUBLIC_EVIDOX_NOTICE_VERSION=<must equal the backend's EVIDOX_NOTICE_VERSION>
   NEXT_PUBLIC_EVIDOX_CITATION_HOSTS=<hosts citations may link to>
   ```
   Production builds hide the draft wording until `NEXT_PUBLIC_EVIDOX_COPY_APPROVED=true`, which only the release process should set
   once Legal and Privacy approve the copy (decision D-08).
5. Content Security Policy on the website: add the Evidox API origin to `connect-src`. Nothing else is needed.
6. Backend side (this repo), set `EVIDOX_ALLOWED_ORIGINS` to the website's exact origin(s). The API refuses any other browser origin.
7. Run the copied tests: `node --test lib/evidox/evidox.test.mjs` (Node 22.18 or later).

## Before it can go live (people, not code)

All eight decisions in `backend/app/evidox/governance/adr_register.json` are OPEN, so the API refuses to start in production mode.
The ones that block a website launch: D-02 (name and brand), D-03 (approved public sources and the signed corpus), D-04 (model
provider, if generated answers are wanted; reviewed FAQ answers work without one), D-05 (where handoff requests go), D-06 (retention),
D-08 (privacy notice and on-screen disclosures). Until then it can run only in mock mode with synthetic data, for staging previews.

## Open questions

1. What is the website built with, and where should the widget appear (every page, or the home and product pages)?
2. Which origin(s) will it be served from, including staging?
3. Do you want the launcher text and colours restyled to the website's brand now, or after D-02 is decided?
