"use client";

import { PlatformOnly } from "@/components/PlatformOnly";
import { PlatformServiceHealth } from "@/components/PlatformServiceHealth";

/* Service Health: the Zoiko Super Admin's view of this deployment's API, PostgreSQL and Redis (Platform Control Plane),
   from the public health check GET /api/health. The check itself needs no sign-in, but this screen belongs to the
   platform control plane, so customer-organisation users and content staff see Access denied instead
   (components/PlatformOnly.tsx) and make no request. */
export default function ServiceHealthPage() {
  return <PlatformOnly><PlatformServiceHealth /></PlatformOnly>;
}
