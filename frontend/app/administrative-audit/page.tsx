"use client";

import { PlatformAdministrativeAudit } from "@/components/administrative-audit/AdministrativeAudit";
import { PlatformOnly } from "@/components/PlatformOnly";

/* Administrative Audit: the Zoiko Super Admin's demonstration of exploring platform-level and organisation-level
   administrative events (Platform Control Plane). It runs on demonstration data only and makes no request. It belongs
   to the platform control plane, so customer-organisation users and content staff see Access denied instead
   (components/PlatformOnly.tsx) and none of the screen is rendered for them. */
export default function AdministrativeAuditPage() {
  return <PlatformOnly><PlatformAdministrativeAudit /></PlatformOnly>;
}
