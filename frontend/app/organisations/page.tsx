"use client";

import { Suspense } from "react";
import { SuperAdminDashboard } from "@/components/PlatformAdmin";
import { PlatformOnly } from "@/components/PlatformOnly";

/* Tenants & Entities: the Super Admin's organisation registry (WF-TEN-01 · ZA-TEN-001), moved here from "/" when "/"
   became the Platform Command Center. Same component, same reads and actions. Only the platform Super Admin is served
   GET /platform/organisations, so nobody else's view makes a request the server would refuse (and audit): everyone else
   sees Access denied, and nothing is rendered before the session is known (components/PlatformOnly.tsx). The applied
   search and status filter are read from the address, hence the Suspense boundary. */
export default function Organisations() {
  return <PlatformOnly><Suspense fallback={null}><SuperAdminDashboard title="Tenants & Entities" /></Suspense></PlatformOnly>;
}
