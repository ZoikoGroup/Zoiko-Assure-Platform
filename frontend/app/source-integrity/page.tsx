"use client";

import { PlatformOnly } from "@/components/PlatformOnly";
import { PlatformSourceIntegrity } from "@/components/source-integrity/SourceIntegrity";

/* Source Integrity: the Zoiko Super Admin's view of regulatory source authenticity, verification status, version
   changes and integrity-check history (Platform Control Plane). The screen currently shows demonstration data only and
   makes no request. It belongs to the platform control plane, so customer-organisation users and content staff see
   Access denied instead (components/PlatformOnly.tsx) and none of the screen is rendered for them. */
export default function SourceIntegrityPage() {
  return <PlatformOnly><PlatformSourceIntegrity /></PlatformOnly>;
}
