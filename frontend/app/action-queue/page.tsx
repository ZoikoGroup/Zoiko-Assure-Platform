"use client";

import { PlatformActionQueue } from "@/components/PlatformActionQueue";
import { PlatformOnly } from "@/components/PlatformOnly";

/* Action Queue: the Zoiko Super Admin's platform conditions (Platform Control Plane). Only the platform Super Admin is
   served its reads (GET /platform/organisations), so nobody else's view makes a request the server would refuse (and
   audit): customer-organisation users and content staff see Access denied instead (components/PlatformOnly.tsx). */
export default function ActionQueuePage() {
  return <PlatformOnly><PlatformActionQueue /></PlatformOnly>;
}
