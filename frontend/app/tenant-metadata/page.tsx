"use client";

import { PlatformOnly } from "@/components/PlatformOnly";
import { PlatformTenantMetadata } from "@/components/PlatformTenantMetadata";

/* Tenant Metadata: a read-only, registry-wide summary of organisation placement, residency and lifecycle for the Zoiko
   Super Admin (Platform Control Plane). Only the platform Super Admin is served GET /platform/organisations, so
   customer-organisation users and content staff see Access denied instead (components/PlatformOnly.tsx) and make no
   request: the server would refuse it and record the refusal in their own audit trail. */
export default function TenantMetadataPage() {
  return <PlatformOnly><PlatformTenantMetadata /></PlatformOnly>;
}
