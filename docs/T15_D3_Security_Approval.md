# T15 – Platform Administrative Audit: D3 Security Approval Request

| | |
|---|---|
| **Decision** | D3: Super Admin read of platform administrative audit records (backlog item BE-09) |
| **Requested from** | Security Owner |
| **Status** | **Pending approval.** No item in this document has been approved. |
| **Date** | 17 December 2026 |
| **Basis** | T15 inspection and planning report, 17 December 2026 |
| **Code baseline** | Branch `vijay-changes`, commit `a41953b` |

> This document requests decisions and approves nothing. Nothing marked *Proposed* has been implemented. Statements
> marked *Existing* describe the code at the baseline above.

---

## 1. Purpose

**Need.** Super Admins create, rename, suspend, approve and reject customer organisations, and appoint and remove
their Organisation Admins. Today they can review these actions only one organisation at a time, from the latest 50
administrative events on that organisation's record. BE-09 calls for a bounded, read-only feed of platform
administrative events across all organisations. It would let these actions be reviewed in one place and held to
account there, without exposing customer business data.

**Why the existing audit endpoints cannot be reused** (Existing):

- `GET /api/audit` and `GET /api/audit-events` serve organisation users, each within their own organisation. They
  require the organisation `read` permission, which Super Admins deliberately do not hold, and they never include
  platform records.
- They return complete database rows, including the free-text `reason` field. That field can contain personal data and
  security identifiers (section 4).
- Organisation administrative events are stored under each organisation's own tenant ID. Row-level security (RLS) lets
  a Super Admin's session read only platform records, so any cross-organisation read needs a deliberate, reviewed
  change.

## 2. Proposed architecture

| Control | Existing or proposed | Description |
|---|---|---|
| Dedicated endpoint `GET /api/platform/audit-events` | Proposed | Read-only. The organisation audit endpoints are unchanged. |
| Super Admin, HUMAN only | Existing guard, reused | Only a human user with no organisation who holds the Super Admin role is admitted. Organisation users, service accounts, agents, content staff and connector staff are refused, and every refusal is recorded. No new permission is created. |
| Security-key confirmation | Existing | A Super Admin session must be confirmed with a registered security key before it can reach anything except key setup. |
| Signed capability `platform_audit_read` | Proposed | A flag carried in the signed database context, which only the API can produce. It is switched on only while this endpoint reads. |
| RLS policy 1: access (permissive) | Proposed | While the capability is on, a verified platform user may read organisation records whose event type is on the allowlist. |
| RLS policy 2: guard (restrictive) | Proposed | While the capability is on, every record read, platform records included, must be on the allowlist. A faulty query still cannot return anything else. |
| No `system_scope` exception | Proposed | The endpoint does not use the database-wide isolation bypass. Existing policies, forced RLS and current `system_scope` uses stay as they are. |
| Application allowlist | Proposed | The application applies the same allowlist as the database. A test fails if the two lists differ. |

## 3. Event visibility

### Tier 1: proposed allowlist

Every Tier 1 event is already recorded today (Existing), and no new event type is introduced for this list. In the
"Stored under" column, *Organisation* means the record is stored under that organisation, and *Platform* means it
belongs to no organisation.

| Area | Event types | Stored under |
|---|---|---|
| Organisation creation and registration | `organisation.created`, `organisation.self_registered` | Organisation |
| Organisation updates and status changes | `organisation.updated` (rename), `organisation.status_changed` | Organisation |
| Organisation approval and rejection | `organisation.approved`, `organisation.rejected` | Organisation |
| Admin appointment requests and decisions | `organisation.admin_appointed`, `organisation.admin_appointment_requested`, `organisation.admin_appointment_approved`, `organisation.admin_appointment_rejected` | Organisation |
| Admin revocations | `organisation.admin_revoked`, and `role.revoked` when a platform user removed the role | Organisation |
| Platform-initiated account deactivation and reactivation | `account.deactivated` and `account.reactivated`, for an Organisation Admin when a platform user acted, or for a platform staff account | Organisation or Platform |
| Account bootstrap creation | `account.bootstrap_created` | Organisation or Platform |
| Registry reads and organisation views | `platform.organisation_registry_read`, `platform.organisation_viewed` | Platform, Organisation |
| Content release verification | `content.verify` for content releases verified by platform users | Platform |

The feed would also show the proposed `platform.audit_read` records (section 6; checklist item 5).

The allowlist is explicit. A new event type can become visible only through a reviewed change to both the database and
the application allowlists.

### Tier 2: not included, separate approval required

- Platform staff security events. These are the security-key confirmations of platform writes, key enrolment and
  revocation, key recovery, enrolment codes, staff sign-ins and staff access refusals.
- Content operations. These are publication, legal approval, and changes to sources, requirements, provisions and
  obligation definitions.
- Connector certification changes.

### Never visible

- Customer business records, such as exceptions, compensations, issues, legal holds, evidence, determinations,
  controls, risk acceptances and test runs.
- Organisation-internal access and sign-in events: an organisation's own role and account changes, and its users'
  sign-ins, registrations and refusals.

## 4. Data protection

**Fixed projection (Proposed).** The endpoint returns only the following fields, never raw database rows:

`id`, `record_seq`, `recorded_at`, `action`, `category`, `scope` (organisation or platform), `tenant_id`, `actor_id`,
`actor_type`, `object_type`, `object_id`, `prior_state`, `new_state`, `reason_recorded` (true/false), and
`correlation_id` (empty until T18).

**Raw `reason` is never returned.** This free text is formatted differently by each event type (Existing). It mixes
typed justifications with generated details, so it cannot be filtered reliably. Only whether a reason exists is
returned, as `reason_recorded`.

**Never exposed.** These values appear only inside `reason` (Existing), so excluding it keeps them out:

- email addresses, including hashed email references
- session IDs
- security-key credential IDs and labels
- challenge IDs
- enrolment-code and recovery-request IDs
- request digests
- authority assignment IDs, refusal classes and verification fingerprints

**Organisation identity.** `tenant_id` may be displayed. This endpoint does not return organisation names; the admin
screen can show them from the organisation registry that the Super Admin can already read. It never returns
organisation users' names or emails.

## 5. Pagination and performance

| Setting | Proposed |
|---|---|
| Default page size | 50 |
| Maximum page size | 100 |
| Cursor | Signed, using the existing cursor mechanism. It is bound to the requesting Super Admin and the filters, so it cannot be altered or reused by another user or with other filters. |
| Cursor expiry | 1 hour |
| Order | Fixed: `record_seq DESC, id DESC` |
| Consistency | The record position is pinned on the first page, so later records never shift or duplicate pages. |
| Filters | Typed, allowlisted values only: event type, category, scope, organisation, actor, object and time range. No limit on the time range. |
| Not provided | Unrestricted export, totals, free-text search and client sorting. |
| Cost | One bounded page query per request, with no per-record or per-organisation queries. A partial index keeps the cost proportional to the page size, not to the size of the table. |

## 6. Audit-read recording

This adds one new event type (Proposed): `platform.audit_read`.

- **One record per listing,** written when the first page is read. It is a platform record that names the filters
  used and, when the feed is filtered by organisation, that organisation's ID.
- **No record for later cursor pages.**
- **No recursion.** The record position is pinned before the record is written, so a listing never includes its own
  read record. Reading records never creates further records.
- **Refused requests** are recorded only as the existing `authorization.denied`.
- **Visible in the feed,** so Super Admins can see who has read the audit.
- **No polling.** Each listing writes a record, so the frontend must load pages only when a user asks for them.

This follows existing practice: Super Admin registry reads and organisation views are already recorded (Existing).

## 7. Approval checklist

| # | Item | Proposed decision | Security rationale | Status |
|---|---|---|---|---|
| 1 | Super Admin-only access | Human Super Admins only, through the existing Super Admin guard and security-key confirmation. Everyone else is refused, and each refusal is recorded. | It is the smallest group with cross-organisation administrative duties. It reuses a guard already in service and adds no new permission. | Pending approval |
| 2 | Tier 1 event visibility | Only the Tier 1 list in section 3 is visible. Tier 2 needs separate approval. Business and organisation-internal events are never visible. | It limits the feed to administrative actions the platform itself takes, most of which Super Admins can already see one organisation at a time. An explicit list stops new event types from appearing unreviewed. | Pending approval |
| 3 | `tenant_id` without organisation names | Return `tenant_id` only. Names come from the registry the Super Admin already reads. | It avoids a second cross-organisation read of organisation records inside the audit endpoint. | Pending approval |
| 4 | Complete exclusion of raw `reason` | `reason` is never returned; `reason_recorded` (true/false) is returned instead. | The text carries emails and security identifiers and has no reliable structure to filter. A safe justification field belongs to T17. | Pending approval |
| 5 | Recording `platform.audit_read` | One platform record per listing (on the first page), naming the filters used and any organisation filtered. It is visible in the feed. | It makes access to cross-organisation audit data accountable, with bounded volume and no recursion. | Pending approval |
| 6 | Access to historical Tier 1 records | All existing Tier 1 records are visible from the start, with no cut-off date. | Each organisation's latest 50 administrative events are already visible to Super Admins on its record. Without `reason`, history shows only event types, times, IDs and state codes. | Pending approval |
| 7 | Pagination limits and cursor expiry | Pages of 50 by default and at most 100. The signed cursor is bound to the user and the filters and expires after 1 hour. No time-range limit, export, totals or free-text search. | It bounds the data and the cost of every request, and cursors cannot be replayed by another user or with other filters. | Pending approval |
| 8 | Signed capability and two-policy RLS approach | A `platform_audit_read` capability with an access policy and a restrictive guard, and no `system_scope` exception. | The database enforces the allowlist, not only application code. Organisation isolation and existing policies are unchanged, and the capability cannot be self-granted. | Pending approval |
| 9 | Shared actions only when performed by platform users | `account.deactivated`, `account.reactivated` and `role.revoked` appear only when a platform user performed them, enforced in the database policy. | Organisations' own security administrators write the same event types, and those internal events stay private to the organisation. | Pending approval |
| 10 | Partial index and migration | One migration adds the two policies and a partial index on allowlisted events, with a reversible downgrade. No table, column, data or grant changes. | It keeps every page query bounded. Building the index briefly blocks writes to the audit table, because migrations run in a single transaction. That is acceptable at today's size; for a large table, schedule a maintenance window or defer the index. | Pending approval |

## 8. Separate issues outside this D3 approval

These items are not covered by D3, and approving D3 does not approve them.

| Item | Summary | Status |
|---|---|---|
| T17: structured justification fields | Organisation renames and Organisation Admin appointments record no typed justification. Existing justifications are mixed with generated details. A separate structured field would let a justification be shown safely. | Separate task; needs its own decision (D5). |
| T18: correlation IDs | Audit records have a correlation field that is never filled. For example, a platform write and the security-key confirmation that authorised it can be linked only through text. | Separate task. |
| D6: request context | Recording IP addresses and user agents would add personal data and would need a migration. | Separate privacy and security decision. |
| Migration numbering | T15 needs one migration. The uncommitted Commercial Estate migration `0023` is the current head, and that workstream plans `0024` and `0025`. Building on the uncommitted `0023` would tie T15 to that work, and building on `0022` would create two migration heads. | The number must be agreed with the Commercial Estate and backend workstreams before implementation. |
| Existing finding: identifiers in organisation-visible audit text | Today the reasons recorded for Organisation Admin appointments, revocations and account changes contain Super Admin session IDs and appointee emails. Organisation users with `read` can see them through the organisation audit endpoints, and Super Admins can see them on the organisation record. These are session identifiers, not tokens, which are stored hashed. T15 does not change this. | Separate decision for the Security Owner. |

## 9. Conclusion

T15 implementation will begin only after both of the following:

1. explicit D3 approval of the checklist in section 7, item by item; and
2. agreement on the migration number with the relevant development workstreams.

Until then, no application code, migration or database change will be made. If any item is approved with changes,
this document will be revised before implementation starts.

## Security Owner sign-off

| | |
|---|---|
| Name | |
| Decision | Approve / Approve with changes / Reject |
| Items approved | |
| Conditions or changes | |
| Date | |
