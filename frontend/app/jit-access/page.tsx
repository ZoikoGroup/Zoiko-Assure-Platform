"use client";

import { PlatformJitAccess } from "@/components/jit-access/JitAccess";
import { PlatformOnly } from "@/components/PlatformOnly";

/* JIT Access: the Zoiko Super Admin's demonstration of temporary, approved privileged access for platform staff
   (Platform Control Plane). It runs on demonstration data only and makes no request. It belongs to the platform
   control plane, so customer-organisation users and content staff see Access denied instead
   (components/PlatformOnly.tsx) and none of the screen is rendered for them. */
export default function JitAccessPage() {
  return <PlatformOnly><PlatformJitAccess /></PlatformOnly>;
}
