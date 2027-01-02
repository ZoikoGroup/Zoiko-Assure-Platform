// Self-contained on purpose: the public assistant folder is embeddable and must not import from the tenant application.
// Zoiko Assure brand marks, drawn as SVG so they stay sharp at any size and take no extra request.
// ZoikoSeal: the seal from the logo (navy ring, scalloped white edge, orange disc, white check). ZoikoLogo: the wordmark, cropped
// from /logo.png (the file has a wide empty margin). ZoikoTile: the seal on the orange rounded square used as the app icon.

const SCALLOP = (() => {
  const pts: string[] = [];
  for (let i = 0; i <= 180; i++) {
    const t = (i / 180) * Math.PI * 2, r = 39 + 2.4 * Math.sin(t * 14);
    pts.push(`${(50 + r * Math.cos(t)).toFixed(2)},${(50 + r * Math.sin(t)).toFixed(2)}`);
  }
  return "M" + pts.join("L") + "Z";
})();

export function ZoikoSeal({ className = "h-8 w-8", title }: { className?: string; title?: string }) {
  return (
    <svg viewBox="0 0 100 100" className={className} role={title ? "img" : undefined} aria-label={title} aria-hidden={title ? undefined : true} focusable="false">
      <circle cx="50" cy="50" r="49" fill="#0b3a7a" />
      <path d={SCALLOP} fill="#fff" />
      <circle cx="50" cy="50" r="29" fill="#d46c00" />
      <path d="M35 51.5 46 62.5 66 38" fill="none" stroke="#fff" strokeWidth="7.5" strokeLinecap="square" strokeLinejoin="miter" />
    </svg>
  );
}

/** The app icon: seal on the brand-orange rounded square. */
export function ZoikoTile({ className = "h-11 w-11", sealClass = "h-[78%] w-[78%]" }: { className?: string; sealClass?: string }) {
  return <span aria-hidden className={`grid shrink-0 place-items-center rounded-[22%] bg-[#d46c00] ${className}`}><ZoikoSeal className={sealClass} /></span>;
}

export function ZoikoLogo({ className = "h-12 w-auto" }: { className?: string }) {
  return (
    <svg viewBox="214 414 574 172" className={className} role="img" aria-label="Zoiko Assure">
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <image href="/logo.png" width="1000" height="1000" />
    </svg>
  );
}
