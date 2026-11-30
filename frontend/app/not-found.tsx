import { NotFound } from "@/components/NotFound";

/* Any address the application does not have. Next.js renders this inside the root layout (app/layout.tsx), so the Shell
   decides first, as on every page: a signed-out visitor goes to sign-in, and a signed-in one sees Page not found in the
   usual sidebar and header (the Design System's full-page area has neither). The Shell's route check leaves unknown
   addresses to this page rather than refusing them (components/nav.ts routeAccess). */
export default function NotFoundPage() {
  return <NotFound />;
}
