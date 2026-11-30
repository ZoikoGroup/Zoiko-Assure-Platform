import type { Metadata } from "next";
import { IBM_Plex_Mono, IBM_Plex_Sans } from "next/font/google";
import "./globals.css";
import Shell from "@/components/Shell";
import { ActorProvider } from "@/lib/actor";
import { THEME_SCRIPT } from "@/lib/theme";

/* IBM Plex is downloaded at build time and served from this app (/_next/static/media), so browsers never request
   Google Fonts. A stylesheet <link> to fonts.googleapis.com in <head> blocked rendering and the inline scripts that
   hydrate the page while it was pending, so a stalled connection left the sign-in button disabled. The variables feed
   --font-sans and --font-mono (app/globals.css), which keep their system-font fallbacks. The mono font has no
   generated fallback: next/font would base it on Arial, so identifiers would lose their fixed width; without it the
   ui-monospace / Consolas fallbacks in --font-mono apply. */
const plexSans = IBM_Plex_Sans({ subsets: ["latin"], weight: ["400", "500", "600", "700"], display: "swap", variable: "--font-plex-sans" });
const plexMono = IBM_Plex_Mono({ subsets: ["latin"], weight: ["400", "500"], display: "swap", variable: "--font-plex-mono", adjustFontFallback: false });

export const metadata: Metadata = {
  title: "Zoiko Assure",
  description: "Regulatory obligation and proof infrastructure for multi-entity, multi-jurisdiction enterprises",
  icons: { icon: "/logo.png" },
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    // THEME_SCRIPT sets data-theme on <html> before first paint, so the server's markup cannot match it.
    <html lang="en" suppressHydrationWarning className={`${plexSans.variable} ${plexMono.variable}`}>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_SCRIPT }} />
      </head>
      <body>
        <ActorProvider>
          <Shell>{children}</Shell>
        </ActorProvider>
      </body>
    </html>
  );
}
