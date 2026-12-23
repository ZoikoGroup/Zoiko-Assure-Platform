// Role explanations (lib/roleWording.ts): how the "why is this unavailable" texts name the signed-in person's roles.
// `Me.roles` lists only organisation- or platform-wide roles, so an empty list says "No organisation-wide role", never
// "none" (someone may hold a role for one legal entity). The roles follow a colon and a role name's bracketed qualifier
// follows a dash, so no explanation nests brackets. Display only: the permission checks themselves are unchanged.
import test from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { NO_WIDE_ROLE, roleInText, rolesShown, rolesSubject, toYourRoles, unavailableText } from "./roleWording.ts";

const read = (p) => readFileSync(new URL(`../${p}`, import.meta.url), "utf8").replace(/\r\n/g, "\n");

/** Brackets inside brackets, as in "Not available to your role (Encoding Engineer (Zoiko))". */
const NESTED = /\([^()]*\(/;

test("a person without an organisation-wide role is told so, in those words", () => {
  assert.equal(NO_WIDE_ROLE, "No organisation-wide role");
  assert.equal(rolesShown([]), NO_WIDE_ROLE);
  assert.equal(rolesShown(["   "]), NO_WIDE_ROLE);
  assert.equal(rolesShown(["Chief Compliance Officer", "Risk Approver"]), "Chief Compliance Officer, Risk Approver");
  assert.equal(rolesSubject([]), "you");
  assert.equal(toYourRoles([]), "you: No organisation-wide role");
});

test("a role name's qualifier follows a dash, word for word, so no catalogue role nests brackets", () => {
  assert.equal(roleInText("Encoding Engineer (Zoiko)"), "Encoding Engineer – Zoiko");
  assert.equal(roleInText("Super Admin (Zoiko platform)"), "Super Admin – Zoiko platform");
  assert.equal(roleInText("Chief Compliance Officer"), "Chief Compliance Officer");
  assert.equal(roleInText("SOME_NEW_ROLE"), "SOME_NEW_ROLE"); // a code the catalogue doesn't name is shown as it is
  // Every role name in the catalogue (lib/roles.ts ROLES) keeps its words and loses only the brackets.
  const labels = [...read("lib/roles.ts").matchAll(/^\s+[A-Z_]+: \{ label: "([^"]+)"/gm)].map((m) => m[1]);
  assert.ok(labels.length >= 17, "the role catalogue was read");
  assert.ok(labels.includes("Encoding Engineer (Zoiko)") && labels.includes("Super Admin (Zoiko platform)"), "qualified names are among them");
  const words = (s) => s.replace(/[()–]/g, " ").split(/\s+/).filter(Boolean);
  for (const label of labels) {
    assert.deepEqual(words(roleInText(label)), words(label), label);
    assert.doesNotMatch(roleInText(label), /[()]/, label);
    assert.doesNotMatch(unavailableText([label], ["Author regulatory content and rule drafts"], ""), NESTED, label);
  }
  // Several roles: "your roles", each named the same way.
  assert.equal(rolesSubject(["Chief Compliance Officer"]), "your role");
  assert.equal(rolesSubject(["Content Analyst (Zoiko)", "Encoding Engineer (Zoiko)"]), "your roles");
  assert.equal(toYourRoles(["Content Analyst (Zoiko)", "Encoding Engineer (Zoiko)"]), "your roles: Content Analyst – Zoiko, Encoding Engineer – Zoiko");
});

test("the disabled-action explanation names the person's roles after a colon, what is needed and who holds it", () => {
  // The audit's example, "Not available to your role (Encoding Engineer (Zoiko))", now reads without nested brackets.
  assert.equal(unavailableText(["Encoding Engineer (Zoiko)"], ["Author regulatory content and rule drafts"], ""),
    "Not available to your role: Encoding Engineer – Zoiko. Needs “Author regulatory content and rule drafts”.");
  assert.equal(unavailableText([], ["Implement and maintain controls"], "Control Owner"),
    "Not available to you: No organisation-wide role. Needs “Implement and maintain controls”, held by Control Owner.");
  assert.equal(unavailableText(["Chief Compliance Officer"], ["Submit evidence and test results"], "Control Owner"),
    "Not available to your role: Chief Compliance Officer. Needs “Submit evidence and test results”, held by Control Owner.");
  assert.equal(unavailableText(["Chief Compliance Officer", "Risk Approver"], ["Submit evidence and test results"], "Control Owner"),
    "Not available to your roles: Chief Compliance Officer, Risk Approver. Needs “Submit evidence and test results”, held by Control Owner.");
  // Any one of several permissions is enough; a permission no organisation role holds names no role.
  assert.equal(unavailableText(["Internal Audit"], ["Approve exceptions and risk acceptances", "Approve compensating controls"], "Chief Compliance Officer or Risk Approver"),
    "Not available to your role: Internal Audit. Needs “Approve exceptions and risk acceptances” or “Approve compensating controls”, held by Chief Compliance Officer or Risk Approver.");
  assert.equal(unavailableText(["Control Owner"], ["Release content to organisations"], ""),
    "Not available to your role: Control Owner. Needs “Release content to organisations”.");
  // A permission's own description is quoted as it is, brackets included.
  assert.equal(unavailableText(["Super Admin (Zoiko platform)"], ["Certify connectors in the global registry (Zoiko platform)"], ""),
    "Not available to your role: Super Admin – Zoiko platform. Needs “Certify connectors in the global registry (Zoiko platform)”.");
  assert.doesNotMatch(unavailableText([], ["x"], ""), /\(none\)/);
});

test("the permission helper uses it and still decides exactly as before", () => {
  const ROLES = read("lib/roles.ts");
  // The check is the same: any one of the permissions the person holds makes the action available.
  assert.match(ROLES, /const whyAny = useCallback\(\(perms: readonly string\[\]\) => \{\n\s+if \(perms\.some\(\(p\) => me\?\.permissions\?\.includes\(p\)\)\) return undefined;\n\s+return unavailableText\(roleLabels\(me\), perms\.map\(permissionText\), heldByText\(perms\)\);/);
  assert.match(ROLES, /const can = useCallback\(\(perm: string\) => !!me\?\.permissions\?\.includes\(perm\), \[me\]\);/);
  // The roles named are the ones the rest of the screen names (rolesText joins the same labels).
  assert.match(ROLES, /export const roleLabels = \(me: Pick<Me, "roles"> \| null\) => \(me\?\.roles \?\? \[\]\)\.map\(roleLabel\);/);
  assert.match(ROLES, /export const rolesText = \(me: Pick<Me, "roles"> \| null\) => roleLabels\(me\)\.join\(", "\);/);
});

/** Every .tsx and .ts file under `dir` (relative to frontend/), recursively. */
const sources = (dir) => readdirSync(new URL(`../${dir}/`, import.meta.url), { withFileTypes: true }).flatMap((e) =>
  e.isDirectory() ? sources(`${dir}/${e.name}`) : /\.tsx?$/.test(e.name) ? [`${dir}/${e.name}`] : []);

test("no role explanation anywhere falls back to \"none\" or puts the role names in brackets", () => {
  const files = [...sources("app"), ...sources("components"), ...sources("lib")];
  assert.ok(files.length > 100, "the sources were found");
  for (const f of files) {
    const src = read(f);
    assert.doesNotMatch(src, /rolesText\([^)]*\)\s*\|\|\s*"none"/, f);
    // "(Encoding Engineer (Zoiko))": role names in brackets nest them. Explanations name roles after a colon.
    assert.doesNotMatch(src, /\(\$?\{\s*(?:rolesText|rolesShown|rolesNamed|toYourRoles|roleLabels)\b/, f);
    assert.doesNotMatch(src, /\(\$\{roles\}\)/, f);
  }
  // The explanations that name the roles end with them, after a colon.
  const UI = read("components/ui.tsx");
  assert.match(UI, /const labels = roleLabels\(me\);\n\s+const yourRole = rolesSubject\(labels\);/);
  assert.match(UI, /\{viewOnly \? `This page is view only for \$\{yourRole\}:` : `Some actions here aren't available to \$\{yourRole\}:`\}<\/span> \{rolesShown\(labels\)\}\./);
  assert.match(read("components/WorkspaceHub.tsx"), /It was not loaded, because reading it isn&apos;t available to \{toYourRoles\(labels\)\}\./);
  assert.match(read("app/obligations/_register/ObligationsRegister.tsx"), /Nothing was loaded, because the server refused the list for \{toYourRoles\(roleLabels\(me\)\)\}\./);
});

test("the design-system demos name the signed-in person's roles in an attribution without nesting brackets", () => {
  // useYou() gives the roles as the rest of the interface lists them, and as named inside brackets or a sentence.
  assert.match(read("app/design-system/_shared/demo.tsx"), /roles: rolesText\(me\) \|\| NO_WIDE_ROLE, rolesInText: rolesShown\(roleLabels\(me\)\),/);
  for (const [file, label] of [["app/design-system/flows/_flows/AttestationFlow.tsx", "Signed by"], ["app/design-system/flows/_flows/EvidenceFlow.tsx", "Submitted by"]]) {
    assert.ok(read(file).includes(`["${label}", \`\${you.name} (\${you.rolesInText})\`]`), `${file}: ${label}`);
  }
  // No demo puts the listed role names, qualifiers in brackets included, inside brackets of its own.
  const demos = sources("app/design-system");
  assert.ok(demos.length > 10, "the design-system sources were found");
  for (const f of demos) assert.doesNotMatch(read(f), /\(\$\{you\.roles\}\)/, f);
  // What such an attribution reads: every catalogue role, several roles, and none.
  const labels = [...read("lib/roles.ts").matchAll(/^\s+[A-Z_]+: \{ label: "([^"]+)"/gm)].map((m) => m[1]);
  for (const label of labels) assert.doesNotMatch(`Casey Brooks (${rolesShown([label])})`, NESTED, label);
  assert.equal(`Casey Brooks (${rolesShown(["Encoding Engineer (Zoiko)"])})`, "Casey Brooks (Encoding Engineer – Zoiko)");
  assert.equal(`Drew Kim (${rolesShown(["Content Legal Reviewer (Zoiko)", "Content Release Manager (Zoiko)"])})`,
    "Drew Kim (Content Legal Reviewer – Zoiko, Content Release Manager – Zoiko)");
  assert.equal(`Jordan Lee (${rolesShown([])})`, "Jordan Lee (No organisation-wide role)");
});

test("the Approval demos say “No organisation-wide role” for someone who holds none, never “no roles”", () => {
  // useYou().roles keeps the interface's role labels; only the empty case changed, to the established words.
  const DEMO = read("app/design-system/_shared/demo.tsx");
  assert.match(DEMO, /^import \{ NO_WIDE_ROLE, permissionText, roleLabels, rolesShown, rolesText, useCan \} from "@\/lib\/roles";$/m);
  assert.match(DEMO, /roles: rolesText\(me\) \|\| NO_WIDE_ROLE, rolesInText: rolesShown\(roleLabels\(me\)\),/);
  assert.match(read("lib/roles.ts"), /^export \{ NO_WIDE_ROLE, rolesShown, rolesSubject, toYourRoles \};$/m);
  // The two Approval demos show useYou().roles where they did, and nothing else about them changed.
  assert.ok(read("app/design-system/flows/_flows/ApprovalFlow.tsx").includes("{you.name} (you) · {you.roles}</span>],"), "ApprovalFlow: Approver");
  assert.ok(read("app/design-system/org-workspace/_areas/Approvals.tsx").includes(`["Requester role", <span key="r">{exc.byYou ? you.roles : exc.proposed.role}<Proposed /></span>],`), "Approvals: Requester role");
  // No source falls back to "no roles", and no design-system demo says it.
  for (const f of [...sources("app"), ...sources("components"), ...sources("lib")]) assert.doesNotMatch(read(f), /\|\|\s*"no roles"/i, f);
  for (const f of sources("app/design-system")) assert.doesNotMatch(read(f), /\bno roles\b/i, f);
  // What the Approver line reads: the interface's role labels, or the established words when there are none.
  const approver = (name, labels) => `${name} (you) · ${labels.join(", ") || NO_WIDE_ROLE}`;
  assert.equal(approver("Jordan Lee", []), "Jordan Lee (you) · No organisation-wide role");
  assert.equal(approver("Casey Brooks", ["Encoding Engineer (Zoiko)"]), "Casey Brooks (you) · Encoding Engineer (Zoiko)");
});
