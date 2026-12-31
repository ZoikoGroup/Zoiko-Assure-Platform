"""The register of architecture decisions says nothing it may not say (governance/adr/register.yaml, checked by
.github/scripts/adr_register.py; ZA-ADR-001 §28 test families, ADR-REQ-001..040), and no engine version runs without the
decision that governs it (STA-REQ-032).

The first tests read the real register. The others start from a small sound one and break one thing at a time."""
from __future__ import annotations

import copy
import importlib.util
from datetime import date
from pathlib import Path

import pytest

from app import codes

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2027, 3, 1)


def _script():
    path = ROOT / ".github" / "scripts" / "adr_register.py"
    spec = importlib.util.spec_from_file_location("adr_register_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


adr = _script()


@pytest.fixture(scope="module")
def real():
    return adr.load(adr.REGISTER)


def entries(reg):
    return {e["adr_id"]: e for e in reg["adrs"]}


# ------------------------------------------------------------------ the register of this repository
def test_the_register_is_sound(real, capsys):
    assert adr.problems(real) == []
    assert adr.main(["check"]) == 0 and "sound" in capsys.readouterr().out


def test_it_holds_every_decision_of_the_two_engines(real):
    """ZA-ADR-001 §30 "Migration": none of them may be missing without anybody noticing."""
    series = {f"{s}-ADR-0{n}" for s in ("APP", "RUL", "TIM", "STA") for n in range(1, 7)}
    migrated = {a for a, e in entries(real).items() if "source" in e}
    assert migrated == series | {"ARCH-ADR-002", "ARCH-ADR-003", "ARCH-ADR-008"}
    assert sum(real["source"]["decisions"].values()) == 127
    assert [o["id"] for o in real["open_decisions"]] == [f"OPEN-0{n}" for n in range(1, 9)]


def test_every_engine_version_that_runs_or_ran_has_a_governing_decision(real):
    """STA-REQ-032. A new version fails here until the register names its decision, and a version is never dropped: stored
    results name it."""
    listed = {c["constant"]: [v["value"] for v in c["versions"]] for c in real["engine_versions"]}
    assert {name: versions[-1] for name, versions in listed.items()} == {name: getattr(codes, name) for name in listed}
    assert set(listed) == {"ROLLUP_ENGINE_VERSION", "CONTROL_EVALUATOR_VERSION", "EVALUATOR_BUILD", "RULE_SCHEMA_VERSION",
                           "OPERATOR_SET_VERSION"}
    assert listed["ROLLUP_ENGINE_VERSION"][:-1] == list(codes.EARLIER_ROLLUP_ENGINES)
    assert listed["CONTROL_EVALUATOR_VERSION"][:-1] == list(codes.EARLIER_ROLLUP_ENGINES.values())


def test_the_drafts_are_complete_enough_to_be_proposed(real):
    drafts = [e for e in real["adrs"] if e["status"] == "DRAFT"]
    assert [p for e in drafts for p in adr.record_problems(e, adr.REGISTER.parent)] == []
    assert {e["adr_id"] for e in drafts} == {a for a, e in entries(real).items() if "source" not in e}


def test_a_release_is_refused_while_the_decisions_are_open(real, capsys):
    assert adr.main(["release"]) == 1
    said = capsys.readouterr()
    assert "ZA-ADR-001 is not approved" in said.err and "STA-ADR-08: is DRAFT, not accepted" in said.err
    assert "finding runtime-language" in said.err
    assert "OPEN-01" in said.out and "OPEN-01 " not in said.err  # its trigger is for the owners to judge, not a failure


# ------------------------------------------------------------------ a small sound register
RECORD = "# {id}: {title}\n\n" + "".join(
    f"## {s}\n\n{'- **A.** One.' + chr(10) + '- **B.** Another.' if s == 'Options considered' else 'Said.'}\n\n"
    for s in adr.SECTIONS)
# The lifecycle of ZA-ADR-001 §01, written out here so that the check cannot agree with itself.
ALLOWED = {(None, "DRAFT"), (None, "PROPOSED"), (None, "EMERGENCY_TEMPORARY"), ("DRAFT", "PROPOSED"), ("PROPOSED", "DRAFT"),
           ("PROPOSED", "ACCEPTED"), ("PROPOSED", "DEFERRED"), ("PROPOSED", "REJECTED"), ("DEFERRED", "PROPOSED"),
           ("ACCEPTED", "SUPERSEDED"), ("ACCEPTED", "DEPRECATED"), ("DEPRECATED", "SUPERSEDED"),
           ("EMERGENCY_TEMPORARY", "SUPERSEDED"), ("EMERGENCY_TEMPORARY", "DEPRECATED")}
STATUSES = ("DRAFT", "PROPOSED", "ACCEPTED", "DEFERRED", "REJECTED", "SUPERSEDED", "DEPRECATED", "EMERGENCY_TEMPORARY")
DECISIONS = {"ACCEPTED", "DEFERRED", "REJECTED", "SUPERSEDED", "DEPRECATED", "EMERGENCY_TEMPORARY"}
CTO = {"actor": "A. Person", "actor_type": "HUMAN", "authority": "CTO"}
HEAD = {"actor": "B. Person", "actor_type": "HUMAN", "authority": "Head of Assurance"}


def approval(*by):
    """The approval of ZA-ADR-001 itself."""
    return {"at": date(2027, 1, 1), **CTO, "decision": "Approved.", "evidence": ["doc://signed/1"], "approvals": list(by)}


def event(prior, new, at=date(2027, 1, 1), **more):
    said = {"at": at, **CTO, "reason": "Because.", "prior": prior, "new": new}
    if new in DECISIONS:
        said["evidence"] = ["doc://minutes/1"]
    return said | more


class Register:
    """A sound register in a folder of its own: ZA-ADR-001 approved, STA-ADR-07 accepted, nothing else."""

    def __init__(self, root: Path):
        self.root, self.folder = root, root / "governance" / "adr"
        self.folder.mkdir(parents=True)
        (root / "engine.py").write_text("RULE = 1\nclass Box:\n    lid = 2\ndef run():\n    pass\n", encoding="utf-8")
        self.reg = {"schema_version": 1, "source": {"decisions": {"STA": 6, "APP": 6}, "approval": approval(CTO)},
                    "adrs": [], "consolidations": [], "findings": [], "open_decisions": [],
                    "engine_versions": [{"constant": "E", "versions": [{"value": "1", "governed_by": ["STA-ADR-07"]}]}]}
        self.accept(self.draft("STA-ADR-07"))

    def draft(self, adr_id, **more):
        e = {"adr_id": adr_id, "title": f"Title of {adr_id}", "decision": "This.", "risk_class": "T0", "status": "DRAFT",
             "owners": ["CTO", "Head of Assurance"], "author": {"name": "C. Author", "type": "HUMAN"},
             "record": f"{adr_id}.md", "requirements": ["STA-REQ-032"], "scope": "Everywhere.",
             "revisit_triggers": ["The load passes 100 a second."], "supersedes": [],
             "history": [event(None, "DRAFT")],
             "implementation": {"state": "IMPLEMENTED", "evidence": ["repo://engine.py#run"],
                                "verification": ["repo://engine.py#Box.lid"], "gaps": []}} | more
        (self.folder / e["record"]).write_text(RECORD.format(id=adr_id, title=e["title"]), encoding="utf-8")
        self.reg["adrs"].append(e)
        return e

    def move(self, e, new, **more):
        e["history"].append(event(e["status"], new, **more))
        e["status"] = new
        return e

    def accept(self, e, **more):
        self.move(e, "PROPOSED")
        return self.move(e, "ACCEPTED", **{"effective_release": "R1", "approvals": [CTO, HEAD],
                                           "revision": adr.revision(e, self.folder)} | more)

    def migrated(self, adr_id="STA-ADR-01", **more):
        e = {"adr_id": adr_id, "title": "T", "decision": "D", "risk_class": "T0", "status": "PROPOSED",
             "owners": ["Head of Assurance"], "source": "ZA-STA-001", "source_status": "ACCEPTED*",
             "history": [event(None, "PROPOSED", actor="An assistant", actor_type="AI", authority="none")],
             "implementation": {"state": "PARTIAL", "evidence": [], "verification": [], "gaps": ["Something."]}} | more
        self.reg["adrs"].append(e)
        return e

    @property
    def one(self):
        return self.reg["adrs"][0]

    def problems(self):
        return adr.problems(self.reg, root=self.root, today=TODAY)

    def blockers(self):
        assert self.problems() == []
        return adr.release_blockers(self.reg, today=TODAY)


@pytest.fixture
def r(tmp_path):
    reg = Register(tmp_path)
    assert reg.problems() == []
    return reg


def only(found, *expected):
    """Each expected problem was found, and nothing else was."""
    left = list(found)
    for text in expected:
        hits = [p for p in left if text in p]
        assert hits, f"{text!r} not in {found}"
        left = [p for p in left if p not in hits]
    assert left == [], left


# ------------------------------------------------------------------ identity and content
@pytest.mark.parametrize("same", ["STA-ADR-07", "STA-ADR-007"])
def test_an_identity_is_given_once(r, same):
    again = copy.deepcopy(r.one)
    again["adr_id"] = same
    r.reg["adrs"].append(again)
    assert any("has the same identity" in p for p in r.problems())


def test_an_alias_names_one_decision(r):
    r.migrated("STA-ADR-01", source_alias="ADR-001")
    r.migrated("STA-ADR-02", source_alias="ADR-001")
    only(r.problems(), "STA-ADR-02: STA-ADR-01 has the same identity")


@pytest.mark.parametrize("adr_id, why", [("ADR-007", "not of the form"), ("sta-adr-08", "not of the form"),
                                         ("XYZ-ADR-08", "no series"), ("STA-ADR-06", "takes a number after them")])
def test_a_new_identity_has_a_domain_and_a_number_of_its_own(r, adr_id, why):
    r.draft(adr_id)
    only(r.problems(), why)


def test_a_migrated_decision_keeps_its_number(r):
    r.migrated("STA-ADR-08")
    only(r.problems(), "takes a number after them")


@pytest.mark.parametrize("field", ["title", "decision", "risk_class", "owners", "scope", "requirements", "revisit_triggers",
                                   "supersedes", "author", "record", "implementation"])
def test_what_every_decision_states_is_required(r, field):
    e = r.draft("STA-ADR-08")
    del e[field]
    assert any(p.startswith(f"STA-ADR-08: {field} is missing") for p in r.problems())


@pytest.mark.parametrize("trigger", ["Review later", "TBD", "as needed", "Periodically."])
def test_a_revisit_trigger_is_a_condition(r, trigger):
    r.draft("STA-ADR-08", revisit_triggers=[trigger])
    only(r.problems(), "is no condition (ADR-REQ-021)")


def test_an_unknown_field_is_a_mistake(r):
    r.draft("STA-ADR-08", ownres=["CTO"])
    only(r.problems(), "unknown field ownres")


@pytest.mark.parametrize("section", adr.SECTIONS)
def test_a_proposal_has_a_complete_record_and_a_draft_need_not(r, section):
    e = r.draft("STA-ADR-08")
    path = r.folder / "STA-ADR-08.md"
    path.write_text(path.read_text(encoding="utf-8").replace(f"## {section}\n", "## Other\n"), encoding="utf-8")
    assert r.problems() == []
    r.move(e, "PROPOSED")
    assert any(f"no section '{section}'" in p for p in r.problems())


def test_a_record_compares_options_and_says_nothing_else_than_the_register(r):
    e = r.move(r.draft("STA-ADR-08"), "PROPOSED")
    path, good = r.folder / "STA-ADR-08.md", (r.folder / "STA-ADR-08.md").read_text(encoding="utf-8")
    path.write_text(good.replace("- **B.** Another.\n", ""), encoding="utf-8")
    only(r.problems(), "fewer than two options")
    path.write_text(good + "\n**Status:** ACCEPTED\n", encoding="utf-8")
    only(r.problems(), "states another status")
    path.write_text(good.replace(e["title"], "Another title"), encoding="utf-8")
    only(r.problems(), "does not begin with its own ID and title")
    path.unlink()
    only(r.problems(), "its record is missing")


def test_a_record_without_an_entry_is_noticed(r):
    (r.folder / "STA-ADR-09.md").write_text("# STA-ADR-09: x\n", encoding="utf-8")
    only(r.problems(), "no decision in the register has this record")


# ------------------------------------------------------------------ status
@pytest.mark.parametrize("prior", [None, *STATUSES])
def test_a_status_changes_only_as_the_lifecycle_allows(r, prior):
    """From each status, to every one: the refused changes are named and the allowed ones are not."""
    before = [event(None, "DRAFT"), event("DRAFT", prior)] if prior else []
    e = r.draft("STA-ADR-08", status=prior, history=before)
    for new in STATUSES:
        e.update(history=[*before, event(prior, new)], status=new)
        refused = f"STA-ADR-08: {prior or 'a new entry'} may not become {new}" in r.problems()
        assert refused == ((prior, new) not in ALLOWED), new


def test_the_status_is_what_the_history_says(r):
    r.draft("STA-ADR-08")["status"] = "PROPOSED"
    only(r.problems(), "the status is PROPOSED and its history ends with DRAFT")


def test_the_history_is_one_chain_in_time(r):
    e = r.draft("STA-ADR-08")
    e["history"].append(event("DRAFT", "PROPOSED", at=date(2026, 12, 31)))
    e["status"] = "PROPOSED"
    only(r.problems(), "dated before the one it follows")
    e["history"][-1]["at"] = date(2027, 3, 2)
    only(r.problems(), "no date, or one in the future")
    e["history"] = [event(None, "DRAFT"), event("PROPOSED", "ACCEPTED")]
    assert any("starts from PROPOSED, which was not the status" in p for p in r.problems())
    e["history"] = []
    only(r.problems(), "it has no history (ADR-REQ-023)")


@pytest.mark.parametrize("field", ["at", "actor", "actor_type", "authority", "reason", "prior", "new"])
def test_an_event_says_who_when_and_why(r, field):
    e = r.draft("STA-ADR-08")
    del e["history"][0][field]
    assert any(f"an event lacks {field}" in p for p in r.problems())


# ------------------------------------------------------------------ who decides
@pytest.mark.parametrize("actor_type", ["AI", "SERVICE"])
@pytest.mark.parametrize("prior, new", sorted((c for c in ALLOWED if c[1] in DECISIONS), key=str))
def test_only_a_person_decides(r, actor_type, prior, new):
    """ADR-REQ-006, for every change that decides something."""
    history = [event(None, "DRAFT"), event("DRAFT", prior)] if prior else []
    r.draft("STA-ADR-08", status=new, history=[*history, event(prior, new, actor_type=actor_type)])
    assert f"STA-ADR-08: the change to {new} is not a person's: only people decide (ADR-REQ-006)" in r.problems()


def test_an_assistant_may_draft_and_not_be_the_author_of_a_proposal(r):
    e = r.draft("STA-ADR-08", author={"name": "An assistant", "type": "AI"},
                history=[event(None, "DRAFT", actor="An assistant", actor_type="AI", authority="none")])
    assert r.problems() == []
    r.move(e, "PROPOSED")
    only(r.problems(), "no person has taken it on as its author")


@pytest.mark.parametrize("approvals, why", [
    ([], ["the approval of CTO, Head of Assurance is missing", "only its author approved"]),
    ([CTO], ["the approval of Head of Assurance is missing"]),
    ([CTO | {"actor": "C. Author"}, HEAD | {"actor": " c. author"}], ["only its author approved a T0 decision"]),
    ([CTO, HEAD | {"actor_type": "AI"}], ["an approval is not a person's"]),
    ([CTO, HEAD | {"actor": ""}], ["an approval names no actor"])])
def test_an_acceptance_needs_every_owner_and_not_only_the_author(r, approvals, why):
    r.accept(r.draft("STA-ADR-08"), approvals=approvals)
    only(r.problems(), *why)


def test_the_author_may_be_one_of_the_approvers(r):
    r.accept(r.draft("STA-ADR-08"), approvals=[CTO | {"actor": "C. Author"}, HEAD])
    assert r.problems() == []


@pytest.mark.parametrize("field, why", [("effective_release", "names no release or scope (ADR-REQ-009)"),
                                        ("evidence", "the change to ACCEPTED has no evidence")])
def test_an_acceptance_names_its_release_and_evidence(r, field, why):
    e = r.accept(r.draft("STA-ADR-08"))
    del e["history"][-1][field]
    only(r.problems(), why)


def test_what_the_source_document_calls_accepted_is_not_accepted_without_its_approval(r):
    """ADR-REQ-039: only the approval of ZA-ADR-001 ratifies the entries it marks ACCEPTED*, each by the role that owns it
    (§00 "Accountable approvers: CTO; domain accountable owner for T0/T1 decisions")."""
    e = r.migrated()
    r.move(e, "ACCEPTED", effective_release="R1", revision=adr.revision(e, r.folder))
    for given in (None, approval(CTO)):
        r.reg["source"]["approval"] = given
        assert any("STA-ADR-01: the approval of Head of Assurance is missing" in p for p in r.problems())
    r.reg["source"]["approval"] = approval(CTO, HEAD)
    assert r.problems() == []


@pytest.mark.parametrize("given, why", [({}, "the approval of CTO is missing"),
                                        (approval(HEAD), "the approval of CTO is missing"),
                                        (approval(CTO) | {"actor_type": "AI"}, "not a person's"),
                                        (approval(CTO) | {"evidence": []}, "needs a date, a decision and evidence")])
def test_the_approval_of_the_source_document_is_a_record_and_not_a_flag(r, given, why):
    r.reg["source"]["approval"] = given
    assert any(p.startswith("the approval of ZA-ADR-001: ") and why in p for p in r.problems())


# ------------------------------------------------------------------ an accepted decision is kept
@pytest.mark.parametrize("field, value", [("decision", "That."), ("owners", ["CTO"]), ("scope", "Here."),
                                          ("risk_class", "T1"), ("revisit_triggers", ["The load passes 200 a second."])])
def test_an_accepted_decision_is_not_edited(r, field, value):
    r.one[field] = value
    assert any("a change needs a successor (ADR-REQ-003)" in p for p in r.problems())


def test_nor_is_its_record_whatever_line_endings_a_checkout_gives_it(r):
    path = r.folder / "STA-ADR-07.md"
    text = path.read_text(encoding="utf-8")
    path.write_bytes(text.replace("\n", "\r\n").encode())
    assert r.problems() == []
    path.write_text(text.replace("## Rationale\n\nSaid.", "## Rationale\n\nSaid otherwise."), encoding="utf-8")
    only(r.problems(), "a change needs a successor (ADR-REQ-003)")


def test_what_proves_it_may_be_added_afterwards(r):
    r.one["implementation"]["evidence"].append("repo://engine.py#RULE")
    assert r.problems() == []


# ------------------------------------------------------------------ supersession
def supersede(r, scope="FULL", retire=True):
    new = r.draft("STA-ADR-08", supersedes=[{"adr_id": "STA-ADR-07", "scope": scope}])
    r.accept(new)
    r.one["superseded_by"] = [{"adr_id": "STA-ADR-08", "scope": scope}]
    if retire:
        r.move(r.one, "SUPERSEDED")
    return new


def test_a_successor_replaces_a_decision_and_the_old_one_stays(r):
    supersede(r)
    assert r.problems() == [] and set(entries(r.reg)) == {"STA-ADR-07", "STA-ADR-08"}


def test_a_successor_may_replace_a_part(r):
    supersede(r, scope="Cell EU-1", retire=False)
    assert r.problems() == [] and r.one["status"] == "ACCEPTED"


def test_a_proposal_replaces_nothing_yet(r):
    e = r.draft("STA-ADR-08", supersedes=[{"adr_id": "STA-ADR-07", "scope": "FULL"}])
    assert r.problems() == []
    r.one["superseded_by"] = [{"adr_id": "STA-ADR-08", "scope": "FULL"}]
    r.move(r.one, "SUPERSEDED")
    only(r.problems(), "STA-ADR-08 was not accepted before it took over")
    assert e["status"] == "DRAFT"


def test_both_decisions_name_each_other(r):
    new = supersede(r)
    del r.one["superseded_by"]
    only(r.problems(), "does not say that STA-ADR-08 superseded it", "names no successor that replaces it fully")
    r.one["superseded_by"] = [{"adr_id": "STA-ADR-08", "scope": "Cell EU-1"}]
    only(r.problems(), "STA-ADR-07: does not say that STA-ADR-08 superseded it for FULL",
         "STA-ADR-07: STA-ADR-08 does not say that it supersedes it for Cell EU-1",
         "names no successor that replaces it fully")
    r.one["superseded_by"] = [{"adr_id": "STA-ADR-99", "scope": "FULL"}]
    assert any("STA-ADR-99, which is not in the register" in p for p in r.problems())
    r.one["superseded_by"] = [{"adr_id": "STA-ADR-08"}]
    assert any("needs one adr_id and a scope" in p for p in r.problems())
    assert new["status"] == "ACCEPTED"


def test_a_fully_replaced_decision_does_not_stay_in_force(r):
    supersede(r, retire=False)
    only(r.problems(), "was fully superseded by STA-ADR-08 and is still ACCEPTED")


def test_a_decision_ends_no_earlier_than_its_successor_begins(r):
    new = supersede(r)
    new["history"][-1]["at"] = date(2027, 2, 1)
    only(r.problems(), "STA-ADR-08 was not accepted before it took over")


def test_successors_do_not_lead_in_a_circle(r):
    supersede(r)["superseded_by"] = [{"adr_id": "STA-ADR-07", "scope": "FULL"}]
    assert any("its successors lead back to it" in p for p in r.problems())
    r.one["superseded_by"] = [{"adr_id": "STA-ADR-07", "scope": "FULL"}]
    assert any("cannot supersede itself" in p for p in r.problems())


# ------------------------------------------------------------------ deferred, temporary, deprecated
def test_a_deferred_decision_says_until_when_and_what_happens_meanwhile(r):
    e = r.move(r.move(r.draft("STA-ADR-08"), "PROPOSED"), "DEFERRED")
    only(r.problems(), "without a trigger and a safe interim behaviour (ADR-REQ-012)")
    e["deferral"] = {"trigger": "The first cell is chosen."}
    only(r.problems(), "without a trigger and a safe interim behaviour (ADR-REQ-012)")
    e["deferral"]["interim"] = "It is refused."
    assert r.problems() == []


def test_an_emergency_decision_expires_and_then_blocks(r):
    e = r.draft("STA-ADR-08", status="EMERGENCY_TEMPORARY", history=[event(None, "EMERGENCY_TEMPORARY")])
    only(r.problems(), "gives no owner", "gives no reason", "gives no review", "gives no scope", "has no expiry")
    e["emergency"] = {"owner": "CTO", "reason": "An incident.", "review": "STA-ADR-09", "scope": "R1", "expires": TODAY}
    assert r.blockers() == []
    e["emergency"]["expires"] = date(2027, 2, 28)
    only(r.blockers(), "STA-ADR-08: the emergency decision has expired")


def test_a_deprecated_decision_says_what_follows(r):
    r.move(r.one, "DEPRECATED")
    only(r.problems(), "without a successor or a removal plan")
    r.one["removal_plan"] = "Removed with R3."
    assert r.problems() == []


# ------------------------------------------------------------------ evidence, findings, open decisions
@pytest.mark.parametrize("ref, why", [("repo://gone.py", "there is no gone.py"),
                                      ("repo://engine.py#walk", "defines no walk"),
                                      ("repo://engine.py#lid", "defines no lid"), ("repo://../x.py", "there is no"),
                                      ("engine.py", "names no place"), ("", "is empty")])
@pytest.mark.parametrize("kind", ["evidence", "verification"])
def test_evidence_leads_somewhere(r, kind, ref, why):
    r.one["implementation"][kind] = [ref]
    only(r.problems(), why)


def test_implemented_means_shown_and_tested(r):
    i = r.one["implementation"]
    i["verification"] = []
    only(r.problems(), "called implemented without verification")
    i.update(verification=["repo://engine.py"], gaps=["Not all of it."])
    only(r.problems(), "called implemented and has gaps")
    i.update(state="PARTIAL", gaps=[])
    only(r.problems(), "does not say what is missing")
    i.update(state="DONE")
    only(r.problems(), "implementation state is none of")


def finding(**more):
    return {"id": "f", "kind": "CONTRADICTION", "adrs": ["STA-ADR-07"], "statement": "S.", "question": "Q?",
            "owners": ["CTO"], "evidence": ["repo://engine.py"], "disposition": None} | more


def test_a_contradiction_is_never_left_unsaid(r):
    r.one["implementation"].update(state="CONTRADICTED", gaps=["It does the opposite."])
    only(r.problems(), "the code contradicts it and no finding says so (ADR-REQ-022)")
    r.reg["findings"] = [finding()]
    assert r.problems() == []


@pytest.mark.parametrize("change, why", [({"kind": "OTHER"}, "neither CONTRADICTION nor NO_ADR"), ({"owners": []}, "owners"),
                                         ({"question": ""}, "question"), ({"adrs": ["STA-ADR-99"]}, "not in the register"),
                                         ({"evidence": ["repo://gone.py"]}, "there is no gone.py")])
def test_a_finding_is_complete(r, change, why):
    r.reg["findings"] = [finding(**change)]
    only(r.problems(), why)


def test_a_finding_is_settled_by_a_person_with_evidence(r):
    settled = {"at": date(2027, 1, 1), **CTO, "decision": "Keep it.", "evidence": ["doc://minutes/2"]}
    r.reg["findings"] = [finding(disposition=settled)]
    assert r.blockers() == []
    settled["actor_type"] = "AI"
    only(r.problems(), "not a person's")
    settled.update(actor_type="HUMAN", evidence=[])
    only(r.problems(), "needs a date, a decision and evidence")


def test_an_open_decision_keeps_its_trigger_until_an_accepted_adr_decides_it(r):
    o = {"id": "OPEN-01", "topic": "Cloud", "trigger": "Before the first cell.", "owners": ["CTO"], "decided_by": None}
    r.reg["open_decisions"] = [o]
    assert r.blockers() == []  # open on purpose is no gap (ADR-REQ-037)
    r.draft("STA-ADR-08")
    o["decided_by"] = "STA-ADR-08"
    only(r.problems(), "OPEN-01: is called decided by STA-ADR-08, which is not accepted")
    o.update(decided_by="STA-ADR-07", trigger="")
    only(r.problems(), "OPEN-01: trigger is missing (ADR-REQ-037)")


def test_an_engine_version_names_decisions_that_exist(r):
    versions = r.reg["engine_versions"][0]["versions"]
    versions.append({"value": "2", "governed_by": []})
    only(r.problems(), "2: no decision governs it (STA-REQ-032)")
    versions[-1]["governed_by"] = ["STA-ADR-99"]
    only(r.problems(), "2: STA-ADR-99 is not in the register")
    versions[-1] = dict(versions[0])
    only(r.problems(), "has no versions, or one twice")


# ------------------------------------------------------------------ the release gate
def test_an_accepted_and_implemented_register_lets_a_release_pass(r):
    assert r.blockers() == []
    r.reg["source"]["approval"] = None
    only(r.blockers(), "ZA-ADR-001 is not approved")


def test_an_undecided_decision_blocks_a_release_unless_it_is_a_local_one(r):
    e = r.draft("STA-ADR-08")
    only(r.blockers(), "STA-ADR-08: is DRAFT, not accepted (owners: CTO, Head of Assurance)")
    r.move(e, "PROPOSED")
    only(r.blockers(), "STA-ADR-08: is PROPOSED")
    r.move(e, "DEFERRED")["deferral"] = {"trigger": "The first cell is chosen.", "interim": "It is refused."}
    only(r.blockers(), "STA-ADR-08: is DEFERRED")
    e["risk_class"] = "T2"
    assert r.blockers() == []


def test_a_rejected_decision_blocks_only_where_the_engine_rests_on_it(r):
    r.move(r.move(r.draft("STA-ADR-08"), "PROPOSED"), "REJECTED")
    assert r.blockers() == []
    r.reg["engine_versions"][0]["versions"].append({"value": "2", "governed_by": ["STA-ADR-08"]})
    only(r.blockers(), "STA-ADR-08: is REJECTED and the engine in use rests on it")


def test_an_accepted_decision_the_code_does_not_follow_blocks(r):
    r.one["implementation"].update(state="CONTRADICTED", gaps=["It does the opposite."])
    r.reg["findings"] = [finding()]
    only(r.blockers(), "STA-ADR-07: is accepted and CONTRADICTED in the code", "finding f: Q? (owners: CTO)")


# ------------------------------------------------------------------ reading the file, and the command
@pytest.mark.parametrize("text, why", [("schema_version: 1\nschema_version: 1\n", "is given twice"),
                                       ("adrs:\n  - {status: DRAFT, status: ACCEPTED}\n", "status is given twice"),
                                       ("a: [", "cannot be read"), ("[]", "not a register of schema version 1"),
                                       ("schema_version: 2\n", "not a register of schema version 1"),
                                       ("a: !!python/object/apply:os.getcwd []", "cannot be read")])
def test_a_file_that_is_no_register_fails_the_check(tmp_path, monkeypatch, capsys, text, why):
    path = tmp_path / "register.yaml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(adr, "REGISTER", path)
    assert adr.main(["check"]) == 1 and why in capsys.readouterr().err
    path.unlink()
    assert adr.main(["check"]) == 1


def test_an_empty_register_proves_nothing(r):
    r.reg["adrs"] = []
    only(r.problems(), "holds no decisions")


def test_the_command_names_the_revision_an_acceptance_records(capsys):
    assert adr.main(["revision", "STA-ADR-07"]) == 0
    assert len(capsys.readouterr().out.strip()) == 64
    assert adr.main(["revision", "STA-ADR-99"]) == 1
    assert adr.main([]) == adr.main(["approve"]) == adr.main(["revision"]) == adr.main(["check", "x"]) == 2
