"""Server-side pagination of the organisation lists (T3): one page at a time, in a stable order, with an exact total.

The lists: the four governance registers (GET /exceptions, /compensations, /issues, /risk-acceptances, paged since T2-13;
T3 adds page.total), and the lists T3 pages: GET /ipe/anomalies, /ipe/source-runs, /org/subjects, /packages,
/fact-requests and /actors. One page session (app/pagination.py ListPage) serves them all. Each list:

  * answers exactly as before without ``limit`` or ``cursor`` (include_total alone changes nothing);
  * walks page by page with no row twice and none passed over, ties in its sort included, in the order one large page
    gives, and gives page.total (with include_total) equal to the whole list's length on every page;
  * applies its filters to the page and to its total alike, and binds its cursor to the organisation, the list, the
    filters and the page size; bad parameters are refused;
  * is refused exactly when the unpaged list is (the route guard is unchanged), lists its own organisation's rows only,
    and writes nothing;
  * reads a fixed number of statements per page, whatever the number of rows (related rows are read once per page).

Every scenario runs in organisations of its own. Runs on SQLite and on PostgreSQL 17 (row-level security is proven in
test_org_list_pagination_rls.py).
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from conftest import H, add_principal
from test_dashboard_summary import DAY, NOW, TAG, _add, _compensation, _exception, _issue, _org, _seq
from test_dashboard_tab_counts import _risk, _statements

MINUTE = timedelta(minutes=1)
_n = iter(range(10 ** 6))


# ------------------------------------------------------------------------------------------------ records
# Each maker records one row of its list for organisation `t`. Rows come in pairs that tie on the list's leading sort
# column(s) (i // 2), so a page boundary falls between rows only the unique ID orders.
def _anomaly(t: dict, i: int) -> str:
    from app.models import IPEAnomaly
    [a] = _add(IPEAnomaly(tenant_id=t["tenant"], source_run_id="probe", ipe_evaluation_id="probe", check_id="probe",
                          anomaly_class="IPE_DUPLICATE_KEYS", dimension="COMPLETENESS", severity="HIGH",
                          created_at=NOW - (i // 2) * MINUTE))
    return a


def _installation(t: dict) -> str:
    """The organisation's own connector installation (a copy of a seeded one), which its source runs name."""
    from app.db import AdminSession
    from app.models import ConnectorInstallation, new_id
    if "installation" not in t:
        with AdminSession() as db:
            seed = db.execute(select(ConnectorInstallation).order_by(ConnectorInstallation.installation_id)).scalars().first()
            row = {c.key: getattr(seed, c.key) for c in ConnectorInstallation.__mapper__.column_attrs}
            row.update(installation_id=new_id(), tenant_id=t["tenant"], entity_id=t["entity"])
            db.add(ConnectorInstallation(**row))
            db.commit()
            t["installation"] = row["installation_id"]
    return t["installation"]


def _run(t: dict, i: int, *, started_at=None, evaluated: bool = True) -> str:
    """A source run of the organisation (a copy of a seeded run's row) with a bound IPE evaluation."""
    from app.db import AdminSession
    from app.models import IPEEvaluation, SourceRun, new_id
    from app.platform import next_record_seq
    installation = _installation(t)
    with AdminSession() as db:
        seed = db.execute(select(SourceRun).order_by(SourceRun.record_seq, SourceRun.source_run_id)).scalars().first()
        row = {c.key: getattr(seed, c.key) for c in SourceRun.__mapper__.column_attrs}
        row.update(source_run_id=new_id(), tenant_id=t["tenant"], entity_id=t["entity"], installation_id=installation,
                   evidence_ids=[], record_seq=next_record_seq(db), started_at=started_at or NOW - (i // 2) * MINUTE)
        db.add(SourceRun(**row))
        if evaluated:
            db.add(IPEEvaluation(tenant_id=t["tenant"], source_run_id=row["source_run_id"],
                                 ipe_policy_version_id=row["ipe_policy_version_id"],
                                 mapping_contract_version_id=row["mapping_contract_version_id"],
                                 completeness_result="PASS", accuracy_result="FAIL" if i % 3 else "PASS",
                                 overall_result="IPE_VERIFIED", checks=[], reason_codes=[f"R{i}"], engine_version="probe"))
        db.commit()
        return row["source_run_id"]


def _subject(t: dict, i: int, subject_type: str = "PRODUCT_SERVICE") -> str:
    from app.models import Subject
    [s] = _add(Subject(tenant_id=t["tenant"], entity_id=t["entity"], subject_type=subject_type,
                       display_name=f"lp subject {i // 2:03d}"))
    return s


def _package(t: dict, i: int) -> str:
    from app.models import EvidencePackage
    [p] = _add(EvidencePackage(tenant_id=t["tenant"], entity_id=t["entity"], period_from=NOW - 30 * DAY, period_to=NOW,
                               record_cutoff_seq=0, scope={}, manifest_hash="0" * 64, signer_key_id="probe",
                               file_ref="probe", verification_report={}, created_by=t["cco"],
                               created_at=NOW - (i // 2) * MINUTE))
    return p


def _fact_request(t: dict, i: int, status: str = "OPEN") -> str:
    from app.db import AdminSession
    from app.models import FactDefinition, FactRequest
    with AdminSession() as db:
        fd = db.execute(select(FactDefinition).where(FactDefinition.key == "entity.established_in_eu")).scalar_one()
        fr = FactRequest(tenant_id=t["tenant"], subject_id=t["subject"], fact_definition_id=fd.fact_definition_id,
                         reason_code="MISSING_REQUIRED_FACT", owner_role="CCO", due_at=NOW + DAY, status=status,
                         created_at=NOW - (i // 2) * MINUTE)
        db.add(fr)
        db.commit()
        return fr.request_id


def _person(t: dict, i: int, *, actor_type: str = "HUMAN", status: str = "ACTIVE", roles: tuple = (),
            name: str | None = None) -> str:
    """Another principal of the organisation. Pairs share a name in different letter case, which the directory's order
    (name ignoring case, then ID) ties."""
    from app.db import AdminSession
    from app.models import Actor
    actor_id = f"lp-{next(_n)}-{TAG}"
    display = name or (f"Lp Person {i // 2:03d}" if i % 2 else f"lp person {i // 2:03d}")
    with AdminSession() as db:
        add_principal(db, actor_id=actor_id, tenant_id=t["tenant"], actor_type=actor_type, display_name=display,
                      email=f"{actor_id}@probe.invalid", roles=list(roles))
        db.get(Actor, actor_id).status = status
        db.commit()
    return actor_id


LISTS = {  # name: (path, item ID field, maker)
    "exceptions": ("/api/exceptions", "exception_id", lambda t, i: _exception(t, t["cco"])),
    "compensations": ("/api/compensations", "compensation_id", lambda t, i: _compensation(t, t["cco"])),
    "issues": ("/api/issues", "issue_id", lambda t, i: _issue(t, created_at=NOW - (i // 2) * MINUTE)),
    "risk_acceptances": ("/api/risk-acceptances", "risk_acceptance_id", lambda t, i: _risk(t, NOW - (i // 2) * DAY)),
    "ipe_anomalies": ("/api/ipe/anomalies", "anomaly_id", _anomaly),
    "source_runs": ("/api/ipe/source-runs", "source_run_id", _run),
    "subjects": ("/api/org/subjects", "subject_id", _subject),
    "packages": ("/api/packages", "package_id", _package),
    "fact_requests": ("/api/fact-requests", "request_id", _fact_request),
    "actors": ("/api/actors", "actor_id", _person),
}


def _get(client, actor: str, path: str, **params):
    return client.get(path, headers=H(actor), params=params)


def _ok(client, actor: str, path: str, **params):
    r = _get(client, actor, path, **params)
    assert r.status_code == 200, r.text
    return r.json()


def _walk(client, actor: str, path: str, limit: int, **params) -> list[dict]:
    """Every page of `path`, first to last, as answered (each page's body)."""
    pages, cursor = [], None
    while True:
        body = _ok(client, actor, path, limit=limit, **params, **({"cursor": cursor} if cursor else {}))
        pages.append(body)
        cursor = body["page"]["next_cursor"]
        if cursor is None:
            return pages
        assert len(pages) < 100, "the walk does not end"


def _ids(items: list[dict], key: str) -> list[str]:
    return [i[key] for i in items]


# ------------------------------------------------------------------------------------------------ walking a list
@pytest.mark.parametrize("name", list(LISTS))
def test_each_list_walks_page_by_page_with_an_exact_total(client, name):
    path, key, make = LISTS[name]
    t, u = _org(f"lp-w{name[:6]}a"), _org(f"lp-w{name[:6]}b")
    mine = {make(t, i) for i in range(7)}
    theirs = {make(u, i) for i in range(3)}
    full = _ok(client, t["cco"], path)                                        # the unpaged list, unchanged
    assert isinstance(full, list) and mine <= set(_ids(full, key)) and not theirs & set(_ids(full, key))
    one = _ok(client, t["cco"], path, limit=200, include_total="true")      # the whole list as one page
    assert one["page"]["has_more"] is False and one["page"]["next_cursor"] is None
    assert one["page"]["total"] == len(full) == len(one["items"])
    assert set(_ids(one["items"], key)) == set(_ids(full, key))
    pages = _walk(client, t["cco"], path, 3, include_total="true")
    walked = [i for p in pages for i in p["items"]]
    assert _ids(walked, key) == _ids(one["items"], key), "pages walk the list in the order one page gives, none twice"
    assert len(set(_ids(walked, key))) == len(walked)
    for n, p in enumerate(pages, 1):
        last = n == len(pages)
        assert len(p["items"]) == (len(full) - 3 * (n - 1) if last else 3)
        assert p["page"]["limit"] == 3 and p["page"]["total"] == len(full)
        assert p["page"]["has_more"] is (not last) and (p["page"]["next_cursor"] is None) is last
        assert set(p["page"]["watermark"]) == {"cell_id", "record_seq", "perspective"}
    assert pages[0]["page"]["watermark"] == pages[-1]["page"]["watermark"], "one walk, one pinned watermark"


@pytest.mark.parametrize("name", list(LISTS))
def test_without_limit_or_cursor_each_list_answers_as_before_and_a_total_is_given_only_when_asked(client, name):
    path, key, make = LISTS[name]
    t = _org(f"lp-u{name[:6]}")
    for i in range(4):
        make(t, i)
    assert _ok(client, t["cco"], path, include_total="true") == _ok(client, t["cco"], path)
    page = _ok(client, t["cco"], path, limit=2)
    assert set(page) == {"items", "page"} and set(page["page"]) == {"next_cursor", "has_more", "watermark", "limit"}


def test_items_on_a_page_are_the_unpaged_lists_items(client):
    """A page's items are built exactly as the whole list's (the same item, field for field)."""
    t = _org("lp-items")
    for name, (path, key, make) in LISTS.items():
        for i in range(3):
            make(t, i)
        full = {i[key]: i for i in _ok(client, t["cco"], path)}
        paged = _ok(client, t["cco"], path, limit=200)["items"]
        assert paged and all(full[i[key]] == i for i in paged), name


# ------------------------------------------------------------------------------------------------ filters
def test_filters_select_the_same_rows_on_pages_and_in_the_total_as_without_paging(client):
    t = _org("lp-filters")
    for i in range(5):
        _subject(t, i)
    _subject(t, 9, "AI_ASSET")
    for i in range(4):
        _fact_request(t, i)
    for i in range(3):
        _fact_request(t, i, "RESOLVED")
    _fact_request(t, 7, "IN_PROGRESS")
    agent = _person(t, 0, actor_type="AGENT", name="lp filter agent")
    deactivated = _person(t, 1, status="DEACTIVATED", name="lp filter gone")
    approver = _person(t, 2, roles=("RISK_APPROVER",), name="lp filter approver")
    others = [_person(t, i) for i in range(4)]
    cases = [
        ("/api/org/subjects", "subject_id", {"subject_type": "PRODUCT_SERVICE"}),
        ("/api/org/subjects", "subject_id", {"subject_type": "AI_ASSET"}),
        ("/api/fact-requests", "request_id", {"status": ["OPEN", "IN_PROGRESS"]}),
        ("/api/fact-requests", "request_id", {"status": "RESOLVED"}),
        ("/api/actors", "actor_id", {"q": "LP FILTER"}),
        ("/api/actors", "actor_id", {"actor_type": "AGENT"}),
        ("/api/actors", "actor_id", {"role": "RISK_APPROVER"}),
        ("/api/actors", "actor_id", {"status": "DEACTIVATED"}),
        ("/api/actors", "actor_id", {"status": "ACTIVE", "actor_type": "HUMAN"}),
    ]
    for path, key, f in cases:
        full = _ok(client, t["cco"], path, **f)
        pages = _walk(client, t["cco"], path, 2, include_total="true", **f)
        walked = [i for p in pages for i in p["items"]]
        assert sorted(_ids(walked, key)) == sorted(_ids(full, key)) and len(walked) == len(set(_ids(walked, key))), (path, f)
        assert all(p["page"]["total"] == len(full) for p in pages), (path, f)
    by = lambda f: {a["actor_id"] for a in _ok(client, t["cco"], "/api/actors", **f)}  # noqa: E731
    assert by({"actor_type": "AGENT"}) == {agent}
    assert by({"status": "DEACTIVATED"}) == {deactivated}
    assert approver in by({"role": "RISK_APPROVER"}) and not set(others) & by({"role": "RISK_APPROVER"})
    assert {agent, deactivated, approver} == by({"q": "lp filter"})
    statuses = {r["status"] for r in _ok(client, t["cco"], "/api/fact-requests", status=["OPEN", "IN_PROGRESS"])}
    assert statuses == {"OPEN", "IN_PROGRESS"}
    assert len(_ok(client, t["cco"], "/api/fact-requests", status="RESOLVED")) == 3


def test_the_directorys_status_filter_reads_an_account_with_no_status_as_active(client):
    """The screen read a missing status as ACTIVE (lib/teamAccess.ts filterByStatus); the server filter does the same."""
    t = _org("lp-status")
    from app.routers.core import actors
    import inspect
    src = inspect.getsource(actors)
    assert "or_(Actor.status == ACCOUNT_ACTIVE, Actor.status.is_(None))" in src
    active = _ok(client, t["cco"], "/api/actors", status="ACTIVE", limit=50, include_total="true")
    assert t["cco"] in _ids(active["items"], "actor_id") and active["page"]["total"] == len(active["items"])


# ------------------------------------------------------------------------------------------------ the cursor
def test_a_cursor_is_bound_to_the_organisation_the_list_its_filters_and_the_page_size(client):
    t, u = _org("lp-cura", other=["CCO"]), _org("lp-curb")
    for i in range(4):
        _anomaly(t, i), _anomaly(u, i), _package(t, i), _subject(t, i), _fact_request(t, i), _person(t, i)
    cursor = _ok(client, t["cco"], "/api/ipe/anomalies", limit=2)["page"]["next_cursor"]
    assert cursor
    refused = lambda actor, path, **p: _get(client, actor, path, **p)  # noqa: E731

    def is_invalid(r):
        return r.status_code == 400 and r.json()["detail"]["error"] == "invalid_cursor"
    assert _get(client, t["other"], "/api/ipe/anomalies", limit=2, cursor=cursor).status_code == 200  # same organisation
    assert is_invalid(refused(u["cco"], "/api/ipe/anomalies", limit=2, cursor=cursor))               # another organisation
    assert is_invalid(refused(t["cco"], "/api/packages", limit=2, cursor=cursor))                     # another list
    assert is_invalid(refused(t["cco"], "/api/ipe/anomalies", limit=3, cursor=cursor))                # another page size
    assert is_invalid(refused(t["cco"], "/api/ipe/anomalies", limit=2, cursor=cursor[:-2] + "AA"))     # altered
    assert is_invalid(refused(t["cco"], "/api/ipe/anomalies", limit=2, cursor="not-a-cursor"))
    for path, f, other in [("/api/org/subjects", {"subject_type": "PRODUCT_SERVICE"}, {}),
                           ("/api/fact-requests", {"status": "OPEN"}, {"status": "RESOLVED"}),
                           ("/api/actors", {"q": "lp"}, {"q": "person"}),
                           ("/api/actors", {"status": "ACTIVE"}, {})]:
        c = _ok(client, t["cco"], path, limit=1, **f)["page"]["next_cursor"]
        assert c, (path, f)
        assert _get(client, t["cco"], path, limit=1, cursor=c, **f).status_code == 200, (path, f)
        assert is_invalid(refused(t["cco"], path, limit=1, cursor=c, **other)), (path, f, other)       # another filter


@pytest.mark.parametrize("name", list(LISTS))
def test_bad_page_parameters_are_refused(client, name):
    path = LISTS[name][0]
    t = _org(f"lp-bad{name[:6]}")
    for params in ({"limit": 0}, {"limit": 201}, {"limit": -1}, {"limit": "x"}, {"cursor": ""}, {"cursor": "c" * 2049},
                   {"limit": 5, "include_total": "maybe"}):
        assert _get(client, t["cco"], path, **params).status_code == 422, params


def test_unknown_filter_values_are_refused(client):
    t = _org("lp-badfilter")
    assert _get(client, t["cco"], "/api/fact-requests", status="CLOSED").status_code == 422
    assert _get(client, t["cco"], "/api/fact-requests", status="open", limit=5).status_code == 422
    assert _get(client, t["cco"], "/api/actors", status="SUSPENDED").status_code == 422
    assert _get(client, t["cco"], "/api/actors", status="active", limit=5).status_code == 422


# ------------------------------------------------------------------------------------------------ access and isolation
def test_a_page_is_refused_exactly_when_its_list_is_and_every_refusal_is_recorded(client):
    """The route guard decides before any page is read: pagination parameters cannot widen who is served."""
    from app.db import AdminSession
    from app.models import RoleAssignment
    from app.platform import next_record_seq
    from test_authorization import denials
    t = _org("lp-access", auditor=["EXTERNAL_AUDITOR"], tsa=["TENANT_SECURITY_ADMIN"], none=[], scoped=[])
    with AdminSession() as db:  # INTERNAL_AUDIT (read) for the one legal entity only
        db.add(RoleAssignment(tenant_id=t["tenant"], principal_id=t["scoped"], role_code="INTERNAL_AUDIT",
                              scope_type="LEGAL_ENTITY", scope_id=t["entity"], status="ACTIVE", source="TEST",
                              valid_from=NOW - timedelta(hours=1), reason="entity probe", record_seq=next_record_seq(db)))
        db.commit()
    for path, _, _ in LISTS.values():
        assert client.get(path, params={"limit": 2}).status_code == 401
        for actor in (t["cco"], t["auditor"], t["tsa"], t["none"], t["scoped"], "actor-content-analyst"):
            unpaged = _get(client, actor, path).status_code
            before = denials(actor)
            paged = _get(client, actor, path, limit=2, include_total="true").status_code
            assert paged == unpaged, (path, actor, unpaged, paged)
            if paged == 403:
                assert denials(actor) == before + 1, (path, actor)
        assert _get(client, t["cco"], path, limit=2).status_code == 200


def test_each_organisation_pages_through_only_its_own_rows(client):
    t, u = _org("lp-isoa"), _org("lp-isob")
    for name, (path, key, make) in LISTS.items():
        theirs = {make(u, i) for i in range(4)}
        make(t, 0)
        for actor, foreign in ((t["cco"], theirs), (u["cco"], set())):
            pages = _walk(client, actor, path, 2, include_total="true")
            got = {i[key] for p in pages for i in p["items"]}
            assert not got & foreign, (name, actor)
            assert pages[0]["page"]["total"] == len(_ok(client, actor, path)), (name, actor)


def test_walking_every_list_writes_nothing(client):
    t = _org("lp-readonly")
    for name, (path, key, make) in LISTS.items():
        for i in range(3):
            make(t, i)
    before = _seq()
    for path, _, _ in LISTS.values():
        _walk(client, t["cco"], path, 2, include_total="true")
    assert _seq() == before


# ------------------------------------------------------------------------------------------------ queries
@pytest.mark.parametrize("name", list(LISTS))
def test_a_page_reads_the_same_number_of_statements_whatever_the_number_of_rows(client, name):
    """A page's items and total take a fixed number of queries: no query per row (related rows are read once per page),
    and none that grows with the list."""
    path, key, make = LISTS[name]
    small, large = _org(f"lp-q{name[:6]}s"), _org(f"lp-q{name[:6]}l")
    for i in range(4):
        make(small, i)
    for i in range(16):
        make(large, i)

    def second_page(t: dict, limit: int) -> int:
        cursor = _ok(client, t["cco"], path, limit=limit, include_total="true")["page"]["next_cursor"]
        _ok(client, t["cco"], path, limit=limit, include_total="true", cursor=cursor)   # warm
        with _statements() as sent:
            _ok(client, t["cco"], path, limit=limit, include_total="true", cursor=cursor)
        return len(sent)

    assert second_page(small, 2) == second_page(large, 2) == second_page(large, 6), name


# ------------------------------------------------------------------------------------------------ consistency
def test_a_source_run_recorded_during_a_walk_is_listed_by_the_next_walk_not_on_its_later_pages(client):
    t = _org("lp-pinned")
    for i in range(6):
        _run(t, i)
    first = _ok(client, t["cco"], "/api/ipe/source-runs", limit=2, include_total="true")
    late = _run(t, 0, started_at=NOW - 365 * DAY)                    # recorded now, sorts onto the walk's last page
    rest, cursor = [], first["page"]["next_cursor"]
    while cursor:
        p = _ok(client, t["cco"], "/api/ipe/source-runs", limit=2, include_total="true", cursor=cursor)
        assert p["page"]["total"] == 6, "the walk's total is counted at its pinned watermark"
        rest += p["items"]
        cursor = p["page"]["next_cursor"]
    assert late not in _ids(first["items"] + rest, "source_run_id") and len(first["items"] + rest) == 6
    again = _walk(client, t["cco"], "/api/ipe/source-runs", 2, include_total="true")
    assert late in _ids([i for p in again for i in p["items"]], "source_run_id") and again[0]["page"]["total"] == 7


def test_one_query_for_the_bound_evaluations_finds_each_runs_own(client):
    """ipe_engine.bound_evaluations gives what bound_evaluation gives run by run: the first evaluation under the run's
    own policy, never a later one or one under another policy."""
    from app.db import AdminSession
    from app.engines import ipe as ipe_engine
    from app.models import IPEEvaluation, SourceRun
    t = _org("lp-bound")
    runs = [_run(t, i) for i in range(3)] + [_run(t, 3, evaluated=False)]
    with AdminSession() as db:
        r0 = db.get(SourceRun, runs[0])
        db.add(IPEEvaluation(tenant_id=t["tenant"], source_run_id=r0.source_run_id, ipe_policy_version_id="another-policy",
                             mapping_contract_version_id=r0.mapping_contract_version_id, completeness_result="FAIL",
                             accuracy_result="FAIL", overall_result="IPE_FAILED", checks=[], reason_codes=[],
                             engine_version="probe", created_at=NOW - 400 * DAY))
        db.add(IPEEvaluation(tenant_id=t["tenant"], source_run_id=r0.source_run_id,
                             ipe_policy_version_id=r0.ipe_policy_version_id,
                             mapping_contract_version_id=r0.mapping_contract_version_id, completeness_result="FAIL",
                             accuracy_result="FAIL", overall_result="IPE_FAILED", checks=[], reason_codes=[],
                             engine_version="probe", created_at=NOW + DAY))
        db.commit()
        rows = [db.get(SourceRun, r) for r in runs]
        got = ipe_engine.bound_evaluations(db, rows)
        for r in rows:
            one = ipe_engine.bound_evaluation(db, r)
            assert (got.get(r.source_run_id).ipe_evaluation_id if r.source_run_id in got else None) == \
                (one.ipe_evaluation_id if one else None)
        assert runs[3] not in got and got[runs[0]].overall_result == "IPE_VERIFIED"
        assert ipe_engine.bound_evaluations(db, []) == {}


def test_source_run_and_fact_request_items_are_what_the_per_row_reads_built(client):
    """The related rows are now read once per list; every item is still what the per-row reads made of it."""
    from app.db import AdminSession
    from app.engines import ipe as ipe_engine
    from app.models import ConnectorDefinition, ConnectorInstallation, FactDefinition, FactRequest, SourceRun, Subject
    from app.platform import to_dict
    from fastapi.encoders import jsonable_encoder
    t = _org("lp-peritem")
    for i in range(4):
        _run(t, i), _fact_request(t, i)
    _run(t, 9, evaluated=False)
    with AdminSession() as db:
        runs = []
        for r in db.execute(select(SourceRun).where(SourceRun.tenant_id == t["tenant"])
                            .order_by(SourceRun.started_at.desc())).scalars():
            d = to_dict(r)
            ie = ipe_engine.bound_evaluation(db, r)
            d["ipe"] = {k: getattr(ie, k) for k in ("completeness_result", "accuracy_result", "overall_result",
                                                     "reason_codes")} if ie else None
            d["connector"] = db.get(ConnectorDefinition, db.get(ConnectorInstallation, r.installation_id).connector_id).name
            runs.append(d)
        facts = []
        for fr in db.execute(select(FactRequest).where(FactRequest.tenant_id == t["tenant"])
                             .order_by(FactRequest.created_at.desc(), FactRequest.request_id)).scalars():
            d = to_dict(fr)
            fd = db.get(FactDefinition, fr.fact_definition_id)
            d["fact_key"], d["fact_label"], d["data_type"], d["enum_domain"] = fd.key, fd.label, fd.data_type, fd.enum_domain
            d["manual_attestation_policy"] = fd.manual_attestation_policy
            d["subject"] = db.get(Subject, fr.subject_id).display_name
            facts.append(d)
    by_id = lambda rows, k: {r[k]: r for r in rows}  # noqa: E731
    assert by_id(_ok(client, t["cco"], "/api/ipe/source-runs"), "source_run_id") == \
        by_id(jsonable_encoder(runs), "source_run_id")
    assert _ok(client, t["cco"], "/api/fact-requests") == jsonable_encoder(facts)
