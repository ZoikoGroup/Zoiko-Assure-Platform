import { notFound } from "next/navigation";
import PublicHome from "@/components/PublicHome";

// Staging preview of the public home (same component the signed-out "/" shows). 404 unless the build enables the assistant.
export const metadata = { title: "Zoiko Assure · Home preview", robots: { index: false, follow: false } };

export default function PublicHomePreview() {
  if (process.env.NEXT_PUBLIC_EVIDOX_ENABLED !== "true") notFound();
  return <PublicHome />;
}
