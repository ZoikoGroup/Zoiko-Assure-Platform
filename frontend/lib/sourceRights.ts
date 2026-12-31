/* What a source's rights class permits (backend/app/engines/source_rights.py, which enforces it). Only wording and an early
   explanation live here; the server refuses what is not permitted whatever this file says. */
export const RIGHTS_CLASSES = ["OFFICIAL_REUSE_PERMITTED", "LICENSED_INTERNAL", "REFERENCE_ONLY"] as const;

export const RIGHTS_NOTE: Record<string, string> = {
  OFFICIAL_REUSE_PERMITTED: "The text is stored and organisations can read it.",
  LICENSED_INTERNAL: "The text is stored for Zoiko content staff. Organisations see the reference, not the text.",
  REFERENCE_ONLY: "The text is fingerprinted and not stored. Requirements must be written in Zoiko's own words.",
};

type Source = { rights_class?: string; permissions?: Record<string, boolean> };

/** A provision field as shown: the API sends null for one it withholds under the source's rights. */
export const shownText = (value: string | null | undefined): string => value ?? "Withheld under source rights";

/** Why extraction, which copies the source's sentences into proposals, is not offered; undefined when it is permitted. */
export function extractionBlocked(source: Source): string | undefined {
  const p = source.permissions;
  if (!p || (p.store && p.model_use && p.customer_display)) return undefined;
  return "This source's rights do not permit extracting its text. Write the requirement in Zoiko's own words with a reference to it.";
}
