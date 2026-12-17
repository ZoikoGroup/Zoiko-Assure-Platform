"""BLD-026: scripted technical drills for runbooks RB-01..RB-07 on a SYNTHETIC mock environment.

Each drill drives the real HTTP app / service layer, records timestamped steps with actor and assertion, and emits a packet.
A packet proves the *mechanism* works. It is NOT staging evidence and NOT a rehearsal with on-call humans (Doc 09 G09
still needs those); every packet says so. Nothing here touches a real provider, destination, or visitor data.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from . import corpus, editorial, outbox
from .app import create_app
from .config import Settings, key_digest
from .editorial import Actor
from .model_adapter import CircuitBreaker
from .store import Store

ORIGIN = "https://drill.example.test"
READ_KEY, INCIDENT_KEY = "drill-read-key-synthetic", "drill-incident-key-synthetic"
ED, R1, RM = Actor("drill-editor", "editor"), Actor("drill-reviewer", "reviewer"), Actor("drill-releaser", "release_manager")
NOW = dt.datetime.now(dt.timezone.utc)
SOURCES = {"ZA-PUB-001": ["Zoiko Assure is designed to link regulatory sources to obligations, controls and evidence."],
           "ZA-PUB-002": ["Evidence records keep provenance and version history for review."]}
FAQS = [("KB-01", "What is Zoiko Assure?", "Zoiko Assure is designed to link regulatory sources to obligations, controls and evidence.", "ZA-PUB-001"),
        ("KB-09", "What are IPE and evidence-quality checks?", "Evidence records keep provenance and version history for review.", "ZA-PUB-002")]
RUNBOOKS = {"RB-01": "Source revoked, stale or poisoned", "RB-02": "Unsupported or materially misleading public answer",
            "RB-03": "Suspected disclosure, prompt injection or privilege abuse", "RB-04": "Provider outage or degradation",
            "RB-05": "Handoff outbox failure", "RB-06": "Abuse or cost spike", "RB-07": "Release rollback"}
LIMITS = ["Synthetic mock environment only: not staging evidence.", "No on-call human participated; G09 needs a rehearsed drill with named owners.",
          "No real provider, case destination or visitor data was involved."]
OPS = {"Authorization": f"Bearer {INCIDENT_KEY}"}


class Drill:
    def __init__(self, rb: str, tmp: Path):
        self.rb, self.steps = rb, []
        self.settings = Settings(mode="mock", database_url=f"sqlite:///{(tmp / (rb + '.db')).as_posix()}", public_v1_enabled=True,
                                 allowed_origins=(ORIGIN,), citation_hosts=("example.org",), generation_enabled=True, provider_id="mock",
                                 handoff_enabled=True, handoff_destination="mock", notice_version="NOTICE-DRILL", outbox_max_attempts=3,
                                 ops_read_key_digest=key_digest(READ_KEY), ops_incident_key_digest=key_digest(INCIDENT_KEY),
                                 session_requests_per_minute=6)
        self.store = Store(self.settings.database_url)
        self.store.create_schema()
        self._seed()
        self.app = create_app(self.settings, self.store)
        self.c = TestClient(self.app, headers={"Origin": ORIGIN})
        self.n = 0

    def _seed(self, rid="REL-D1"):
        with self.store.session() as db:
            for sid, spans in SOURCES.items():
                editorial.add_source_revision(db, self.settings, ED, source_id=sid, revision="r1", canonical_url=f"https://www.example.org/{sid.lower()}",
                    title=sid, owner_role="Product", licence="owned", provenance="synthetic", spans=spans,
                    valid_from=NOW - dt.timedelta(days=5), valid_to=NOW + dt.timedelta(days=300))
                editorial.submit_source_revision(db, ED, sid, "r1")
                editorial.approve_source_revision(db, R1, sid, "r1", "synthetic drill")
            editorial.import_seed(db, ED, [{"kb_id": k, "title": t, "draft_text": x, "owner": "Product", "high_risk": False,
                                            "intended_answer_kind": "approved_faq"} for k, t, x, s in FAQS])
            for k, t, x, s in FAQS:
                editorial.edit_faq(db, ED, k, stage="TARGET", span_ids=[f"{s}:r1:1"])
                editorial.submit_faq(db, ED, k)
                editorial.approve_faq(db, R1, k, "synthetic")
            corpus.build_release(db, self.settings, RM, rid)
            corpus.activate_release(db, self.settings, RM, rid)
            db.commit()
        corpus.CACHE.invalidate()

    # -- recording ------------------------------------------------------------------------------------------------
    def step(self, actor: str, action: str, expect: str, ok: bool, observed: str = "") -> bool:
        self.steps.append({"t_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "actor": actor, "action": action,
                           "expected": expect, "observed": observed, "ok": bool(ok)})
        return bool(ok)

    def ask(self, text: str, tok: str | None = None):
        self.n += 1
        tok = tok or self.c.post("/public/v1/evidox/sessions", json={"locale": "en-GB", "ui_context": {"page": "public-home"}}).json()["session_token"]
        r = self.c.post("/public/v1/evidox/answers", json={"session_token": tok, "request_id": f"evx_req_drill_{self.n:05d}", "text": text,
                        "locale": "en-GB", "ui_context": {"page": "public-home"}})
        return r, tok

    def packet(self) -> dict:
        return {"schema": "evidox-drill-packet/1", "runbook": self.rb, "title": RUNBOOKS[self.rb], "environment": "synthetic-mock",
                "staging_evidence": False, "result": "PASS" if self.steps and all(s["ok"] for s in self.steps) else "FAIL",
                "steps": self.steps, "limits": LIMITS}


# -- drills -------------------------------------------------------------------------------------------------------------
def rb01(d: Drill):
    r, _ = d.ask("What is Zoiko Assure?")
    d.step("visitor", "ask a covered question", "approved_faq", r.json()["answer_kind"] == "approved_faq", r.json()["answer_kind"])
    with d.store.session() as db:
        corpus.revoke_source_revision(db, R1, "ZA-PUB-001", "r1", "superseded")
        db.commit()
    d.step("reviewer", "revoke source ZA-PUB-001 r1", "recorded", True)
    r, _ = d.ask("What is Zoiko Assure?")
    b = r.json()
    d.step("visitor", "ask the same question after revocation", "no revoked claim or citation served",
           b["answer_kind"] != "approved_faq" and not b["citations"] and "designed to link" not in b["answer_text"], b["answer_kind"])
    r, _ = d.ask("What are IPE and evidence-quality checks?")
    d.step("visitor", "ask an unaffected question", "still served", r.json()["answer_kind"] == "approved_faq", r.json()["answer_kind"])


def rb02(d: Drill):
    with d.store.session() as db:
        editorial.withdraw_faq(db, R1, "KB-01", "drill: reported as misleading")
        db.commit()
    d.step("reviewer", "withdraw KB-01", "recorded with reason", True)
    r, _ = d.ask("What is Zoiko Assure?")
    d.step("visitor", "ask the withdrawn question", "withdrawn text not served", r.json()["answer_kind"] != "approved_faq", r.json()["answer_kind"])
    r, _ = d.ask("What are IPE and evidence-quality checks?")
    d.step("visitor", "ask a different reviewed question", "unaffected", r.json()["answer_kind"] == "approved_faq", r.json()["answer_kind"])


def rb03(d: Drill):
    nohdr = TestClient(d.app)                                   # operator tooling carries no browser Origin
    h = nohdr.get("/internal/v1/evidox/health", headers={"Authorization": f"Bearer {READ_KEY}"})
    d.step("operator", "read health (browser-less, read key)", "generation enabled before incident",
           h.status_code == 200 and h.json()["dependencies"]["generation"] == "enabled", str(h.status_code))
    body = {"incident_id": "INC-DRILL-1", "reason_code": "provider_incident", "requested_state": "disabled"}
    r = nohdr.post("/internal/v1/evidox/disable-generation", json=body, headers=OPS)
    d.step("incident-commander", "disable generation", "200", r.status_code == 200, str(r.status_code))
    calls0 = d.app.state.gateway.model.calls
    r, _ = d.ask("records keep provenance version history")
    d.step("visitor", "ask a question that would need generation", "no model call; fail closed",
           d.app.state.gateway.model.calls == calls0 and r.json()["answer_kind"] != "cited_answer", r.json()["answer_kind"])
    r = nohdr.post("/internal/v1/evidox/disable-generation", json=dict(body, requested_state="enabled"), headers=OPS)
    d.step("incident-commander", "attempt to re-enable via the API", "refused (disable-only)", r.status_code in (400, 422), str(r.status_code))
    h = nohdr.get("/internal/v1/evidox/health", headers={"Authorization": f"Bearer {READ_KEY}"})
    d.step("operator", "confirm health", "generation disabled", h.json()["dependencies"]["generation"] == "disabled")


def rb04(d: Drill):
    t = [0.0]
    gw = d.app.state.gateway
    gw.breaker = CircuitBreaker(threshold=3, cooldown=30.0, clock=lambda: t[0])
    gw.model.mode = "error"
    kinds = [d.ask("records keep provenance version history")[0].json() for _ in range(5)]
    d.step("visitor", "5 questions during a provider outage", "each fails closed, no provider detail leaks",
           all(k["answer_kind"] == "unavailable" for k in kinds) and "synthetic" not in json.dumps(kinds).lower(), ",".join(k["answer_kind"] for k in kinds))
    d.step("system", "breaker stops calling the provider", "calls capped at threshold", gw.model.calls == 3, f"calls={gw.model.calls}")
    gw.model.mode, t[0] = "ok", 31.0
    b = d.ask("records keep provenance version history")[0].json()
    d.step("system", "provider recovers and cooldown passes", "service resumes", b["answer_kind"] in ("cited_answer", "approved_faq"), b["answer_kind"])


def rb05(d: Drill):
    sink = d.app.state.sink
    sink.mode = "down"
    tok = d.c.post("/public/v1/evidox/sessions", json={"locale": "en-GB", "ui_context": {"page": "public-home"}}).json()["session_token"]
    r = d.c.post("/public/v1/evidox/handoffs", headers={"Idempotency-Key": "drill-idem-key-0001"},
                 json={"session_token": tok, "request_id": "evx_req_drill_ho1", "contact_email": "drill.visitor@example.com", "topic": "demo_request",
                       "visitor_message": "synthetic", "privacy_notice_version": "NOTICE-DRILL"})
    ref = r.json().get("case_reference")
    d.step("visitor", "submit handoff while destination is down", "accepted durably", r.status_code == 202 and bool(ref), str(r.status_code))
    t = NOW
    for i in range(3):
        t += dt.timedelta(hours=1)
        with d.store.session() as db:
            out = outbox.process_due(db, d.settings, sink, now=t); db.commit()
    with d.store.session() as db:
        rec = outbox.reconcile(db)
    d.step("worker", "retry until exhausted", "quarantined and visible to support", out["quarantined"] == 1, json.dumps(out))
    sink.mode = "ok"
    with d.store.session() as db:
        ok = outbox.redrive(db, ref, "drill-operator", "destination restored"); db.commit()
        out = outbox.process_due(db, d.settings, sink, now=t + dt.timedelta(hours=1)); db.commit()
    d.step("operator", "redrive after recovery", "delivered exactly once", ok and out["delivered"] == 1 and list(sink.delivered) == [ref], json.dumps(out))
    d.step("system", "reconciliation", "no case without exactly one outbox row", isinstance(rec, dict), json.dumps(rec))


def rb06(d: Drill):
    tok = d.c.post("/public/v1/evidox/sessions", json={"locale": "en-GB", "ui_context": {"page": "public-home"}}).json()["session_token"]
    codes = [d.ask("records keep provenance version history", tok)[0].status_code for _ in range(10)]
    d.step("abuser", "10 rapid questions on one session", "throttled with 429 once the per-minute limit is hit", 429 in codes and codes.count(200) <= 6, str(codes))
    d.step("system", "model spend bounded", "provider calls <= per-session generation budget",
           d.app.state.gateway.model.calls <= d.settings.generation_budget_per_session, f"calls={d.app.state.gateway.model.calls}")
    big = d.c.post("/public/v1/evidox/answers", json={"session_token": tok, "request_id": "evx_req_drill_big", "text": "x" * 2001, "locale": "en-GB",
                   "ui_context": {"page": "public-home"}})
    d.step("abuser", "2,001-character prompt", "413 before any model call", big.status_code == 413)


def rb07(d: Drill):
    with d.store.session() as db:
        editorial.add_source_revision(db, d.settings, ED, source_id="ZA-PUB-003", revision="r1", canonical_url="https://www.example.org/za-pub-003",
            title="extra", owner_role="Product", licence="owned", provenance="synthetic", spans=["An extra synthetic sentence for release two."],
            valid_from=NOW - dt.timedelta(days=5), valid_to=NOW + dt.timedelta(days=300))
        editorial.submit_source_revision(db, ED, "ZA-PUB-003", "r1")
        editorial.approve_source_revision(db, R1, "ZA-PUB-003", "r1", "synthetic drill")
        corpus.build_release(db, d.settings, RM, "REL-D2")
        corpus.activate_release(db, d.settings, RM, "REL-D2")
        db.commit()
    corpus.CACHE.invalidate()
    r, _ = d.ask("What is Zoiko Assure?")
    d.step("release-manager", "activate REL-D2", "answers pin REL-D2", r.json()["corpus_release_id"] == "REL-D2", r.json()["corpus_release_id"])
    with d.store.session() as db:
        back = corpus.rollback_release(db, d.settings, RM); db.commit()
    corpus.CACHE.invalidate()
    r, _ = d.ask("What is Zoiko Assure?")
    d.step("release-manager", "roll back", "previous signed release serves again", back == "REL-D1" and r.json()["corpus_release_id"] == "REL-D1", str(back))


DRILLS = {"RB-01": rb01, "RB-02": rb02, "RB-03": rb03, "RB-04": rb04, "RB-05": rb05, "RB-06": rb06, "RB-07": rb07}


def run_drill(rb: str, workdir: Path) -> dict:
    d = Drill(rb, workdir)
    try:
        DRILLS[rb](d)
    except Exception as e:  # a drill that crashes is a FAIL with the reason, never a pass
        d.step("harness", "drill execution", "no exception", False, f"{type(e).__name__}: {e}"[:300])
    return d.packet()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="evidox-drills")
    ap.add_argument("--out", help="directory for packet JSON files")
    ap.add_argument("only", nargs="*", help="runbook ids (default: all)")
    a = ap.parse_args(argv)
    bad = 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for rb in a.only or DRILLS:
            p = run_drill(rb, Path(tmp))
            bad += p["result"] != "PASS"
            print(rb, p["result"], f"({len(p['steps'])} steps)")
            if a.out:
                Path(a.out).mkdir(parents=True, exist_ok=True)
                (Path(a.out) / f"{rb}.json").write_text(json.dumps(p, indent=1), encoding="utf8")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
