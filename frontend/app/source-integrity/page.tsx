"use client";

import { PlatformOnly } from "@/components/PlatformOnly";
import { PlatformSourceIntegrity } from "@/components/source-integrity/SourceIntegrity";

/* Source Integrity: the Zoiko Super Admin's view of the content releases the platform distributes, the regulatory
   sources their signed manifests name, and their verification (Platform Control Plane, T20). It reads the release list
   (GET /catalog/releases) and verifies a release (GET /catalog/releases/{id}/verify) only when the Super Admin clicks
   Verify. It belongs to the platform control plane, so customer-organisation users and content staff see Access denied
   instead (components/PlatformOnly.tsx): none of the screen is rendered for them, and it makes no request for them. */
export default function SourceIntegrityPage() {
  return <PlatformOnly><PlatformSourceIntegrity /></PlatformOnly>;
}
