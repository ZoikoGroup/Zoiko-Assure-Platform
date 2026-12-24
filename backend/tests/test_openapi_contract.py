"""The API contract check (T5-01, audit F-H01): tools/openapi_contract.py and the committed openapi/openapi.json.

Register acceptance: "A removed field or route fails CI". ZA-API-001 v1.0 §02 "Compatibility classes" (Proposed for
lock) also makes "Make optional field required" breaking, and lets additions through ("Add endpoint/resource", "Add
optional request field", "Add optional response field"). The rules are tested on small synthetic documents. The real app
is checked against the committed snapshot. None of these tests needs a database: the document is built from route
declarations, in a child process that never sees DATABASE_URL.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
TOOL = BACKEND / "tools" / "openapi_contract.py"
_spec = importlib.util.spec_from_file_location("openapi_contract", TOOL)
oc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(oc)

JSON = "application/json"


def _doc() -> dict:
    """A small contract shaped like FastAPI's: $ref models, Optional as anyOf [X, null], arrays, maps, a recursive
    response model and the standard 422 validation error."""
    ref = lambda name: {"$ref": f"#/components/schemas/{name}"}  # noqa: E731
    invalid = {"description": "Validation Error", "content": {JSON: {"schema": ref("HTTPValidationError")}}}
    return {"openapi": "3.1.0", "info": {"title": "t", "version": "1"}, "paths": {
        "/api/things": {
            "get": {"operationId": "list", "parameters": [
                {"name": "limit", "in": "query", "required": False, "schema": {"type": "integer"}},
                {"name": "cursor", "in": "query", "required": False, "schema": {"type": "string"}}],
                "responses": {"200": {"description": "ok", "content": {JSON: {"schema": {}}}}, "422": invalid}},
            "post": {"operationId": "create",
                     "requestBody": {"required": True, "content": {JSON: {"schema": ref("ThingIn")}}},
                     "responses": {"200": {"description": "ok", "content": {JSON: {"schema": ref("ThingOut")}}},
                                   "422": invalid}}},
        "/api/things/{thing_id}": {
            "get": {"operationId": "read", "parameters": [
                {"name": "thing_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                "responses": {"200": {"description": "ok"}, "422": invalid}},
            "delete": {"operationId": "remove", "parameters": [
                {"name": "thing_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                "responses": {"204": {"description": "gone"}}},
            "patch": {"operationId": "note",
                      "requestBody": {"content": {JSON: {"schema": {"type": "object", "properties": {
                          "note": {"type": "string"}}}}}},
                      "responses": {"200": {"description": "ok"}}}}},
        "components": {"schemas": {
            "ThingIn": {"type": "object", "required": ["name"], "properties": {
                "name": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "object", "properties": {"label": {"type": "string"}}}},
                "owner": {"anyOf": [ref("Owner"), {"type": "null"}]},
                "meta": {"type": "object", "additionalProperties": ref("Meta")}}},
            "Owner": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"},
                                                                          "email": {"type": "string"}}},
            "Meta": {"type": "object", "properties": {"k": {"type": "string"}}},
            "ThingOut": {"type": "object", "required": ["id"], "properties": {
                "id": {"type": "string"}, "name": {"type": "string"},
                "children": {"type": "array", "items": ref("ThingOut")}}},
            "HTTPValidationError": {"type": "object", "properties": {
                "detail": {"type": "array", "items": ref("ValidationError")}}},
            "ValidationError": {"type": "object", "required": ["loc", "msg", "type"], "properties": {
                "loc": {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
                "msg": {"type": "string"}, "type": {"type": "string"}}}}}}


def _breaking(change) -> list[str]:
    base = _doc()
    new = copy.deepcopy(base)
    change(new)
    return oc.compare(base, new)[0]


S = lambda d, name: d["components"]["schemas"][name]  # noqa: E731
POST, GET = "POST /api/things", "GET /api/things"
BODY = f"request body {JSON}"


# ------------------------------------------------------------------------------------------------ what passes
def test_an_unchanged_contract_passes():
    assert oc.compare(_doc(), _doc()) == ([], [])


def test_additions_pass_and_are_listed():
    def add(d):
        d["paths"]["/api/widgets"] = {"get": {"operationId": "w", "responses": {"200": {"description": "ok"}}}}
        d["paths"]["/api/things"]["get"]["parameters"].append({"name": "q", "in": "query", "required": False})
        S(d, "ThingIn")["properties"]["colour"] = {"type": "string"}
        S(d, "ThingOut")["properties"]["created_at"] = {"type": "string"}
    base = _doc()
    new = copy.deepcopy(base)
    add(new)
    breaking, added = oc.compare(base, new)
    assert breaking == []
    assert added == ["route added: GET /api/widgets",
                     f"field added: {GET} :: parameter query q",
                     f"field added: {POST} :: {BODY}.colour",
                     f"field added: {POST} :: response 200 {JSON}.created_at"]


def test_a_response_field_made_required_passes():
    """Clients reading a response are not broken when a field is always present (§02: only request fields)."""
    assert _breaking(lambda d: S(d, "ThingOut")["required"].append("name")) == []


def test_a_renamed_model_with_the_same_fields_passes():
    """The check compares fields, not schema names: renaming a Pydantic model renames its component."""
    def rename(d):
        S(d, "ThingIn")  # exists
        d["components"]["schemas"]["ThingCreate"] = d["components"]["schemas"].pop("ThingIn")
        d["paths"]["/api/things"]["post"]["requestBody"]["content"][JSON]["schema"] = {
            "$ref": "#/components/schemas/ThingCreate"}
    assert _breaking(rename) == []


def test_a_recursive_model_is_walked_once_along_each_path():
    fields = oc.contract(_doc())[POST]
    assert f"response 200 {JSON}.children" in fields
    assert not [f for f in fields if f.startswith(f"response 200 {JSON}.children[].")]


# ------------------------------------------------------------------------------------------------ what fails
def test_a_removed_route_fails():
    assert _breaking(lambda d: d["paths"]["/api/things/{thing_id}"].pop("delete")) == [
        "route removed: DELETE /api/things/{thing_id}"]


def test_a_removed_path_fails_once_per_method_and_not_per_field():
    assert _breaking(lambda d: d["paths"].pop("/api/things/{thing_id}")) == [
        "route removed: DELETE /api/things/{thing_id}", "route removed: GET /api/things/{thing_id}",
        "route removed: PATCH /api/things/{thing_id}"]


def test_a_route_moved_to_another_path_fails_as_removed():
    def move(d):
        d["paths"]["/api/items"] = d["paths"].pop("/api/things")
    assert _breaking(move) == [f"route removed: {GET}", f"route removed: {POST}"]


def test_a_removed_parameter_fails():
    assert _breaking(lambda d: d["paths"]["/api/things"]["get"]["parameters"].pop(1)) == [
        f"field removed: {GET} :: parameter query cursor"]


def test_a_removed_request_body_property_fails():
    def drop(d):
        S(d, "ThingIn")["properties"].pop("name")
        S(d, "ThingIn")["required"] = []
    assert _breaking(drop) == [f"field removed: {POST} :: {BODY}.name"]


@pytest.mark.parametrize("change, field", [
    (lambda d: S(d, "Owner")["properties"].pop("email"), ".owner.email"),         # through anyOf [X, null] and $ref
    (lambda d: S(d, "ThingIn")["properties"]["tags"]["items"]["properties"].pop("label"), ".tags[].label"),  # array
    (lambda d: S(d, "Meta")["properties"].pop("k"), ".meta{}.k"),                # map values
], ids=["optional-ref", "array-items", "map-values"])
def test_a_removed_nested_request_field_fails(change, field):
    assert _breaking(change) == [f"field removed: {POST} :: {BODY}{field}"]


def test_a_removed_object_reports_once_not_once_per_property():
    assert _breaking(lambda d: S(d, "ThingIn")["properties"].pop("owner")) == [
        f"field removed: {POST} :: {BODY}.owner"]


def test_a_removed_request_body_media_type_fails():
    def form(d):
        content = d["paths"]["/api/things"]["post"]["requestBody"]["content"]
        content["multipart/form-data"] = content.pop(JSON)
    assert _breaking(form) == [f"field removed: {POST} :: {BODY}"]


def test_a_removed_response_field_fails():
    assert _breaking(lambda d: S(d, "ThingOut")["properties"].pop("name")) == [
        f"field removed: {POST} :: response 200 {JSON}.name"]


def test_a_removed_error_response_field_fails_on_every_route_that_declares_it():
    def drop(d):
        S(d, "ValidationError")["properties"].pop("msg")
        S(d, "ValidationError")["required"].remove("msg")
    assert _breaking(drop) == [f"field removed: {r} :: response 422 {JSON}.detail[].msg"
                               for r in (GET, "GET /api/things/{thing_id}", POST)]  # sorted by route


@pytest.mark.parametrize("change, field", [
    (lambda d: d["paths"]["/api/things"]["get"]["parameters"][0].update(required=True), f"{GET} :: parameter query limit"),
    (lambda d: S(d, "ThingIn").update(required=["name", "owner"]), f"{POST} :: {BODY}.owner"),
    (lambda d: S(d, "Owner")["required"].append("email"), f"{POST} :: {BODY}.owner.email"),
    (lambda d: d["paths"]["/api/things/{thing_id}"]["patch"]["requestBody"].update(required=True),
     f"PATCH /api/things/{{thing_id}} :: {BODY}"),
], ids=["parameter", "body-property", "nested-property", "body"])
def test_an_optional_request_field_made_required_fails(change, field):
    assert _breaking(change) == [f"optional request field made required: {field}"]


# ------------------------------------------------------------------------------------------------ coverage (DSA-11)
def test_coverage_lists_only_success_bodies_without_a_schema():
    """GET /api/things answers 200 with schema {}. The POST declares ThingOut; the read and patch answer 200 with no
    body; the delete is a 204; the 422 is not a success. Only the first is listed."""
    assert oc.undeclared_success_responses(_doc()) == [f"GET /api/things 200 {JSON}"]


def test_coverage_counts_an_absent_schema_every_2xx_status_and_each_media_type():
    doc = _doc()
    doc["paths"]["/api/things/{thing_id}"]["patch"]["responses"] = {
        "201": {"description": "made", "content": {JSON: {}, "text/csv": {"schema": {}}}},
        "202": {"description": "queued", "content": {JSON: {"schema": {"type": "object"}}}},
        "409": {"description": "conflict", "content": {JSON: {"schema": {}}}}}
    assert oc.undeclared_success_responses(doc) == [
        f"GET /api/things 200 {JSON}", f"PATCH /api/things/{{thing_id}} 201 {JSON}",
        "PATCH /api/things/{thing_id} 201 text/csv"]


def test_coverage_follows_a_shared_response_reference():
    doc = _doc()
    doc["components"]["responses"] = {"Bare": {"description": "ok", "content": {JSON: {"schema": {}}}}}
    doc["paths"]["/api/things/{thing_id}"]["get"]["responses"]["200"] = {"$ref": "#/components/responses/Bare"}
    assert f"GET /api/things/{{thing_id}} 200 {JSON}" in oc.undeclared_success_responses(doc)


def test_coverage_does_not_change_the_contract_comparison():
    """Coverage only reads: the document it reports on compares equal to itself and is not modified."""
    doc = _doc()
    before = copy.deepcopy(doc)
    oc.undeclared_success_responses(doc)
    assert doc == before and oc.compare(before, doc) == ([], [])


def test_the_coverage_command_reports_the_snapshot_and_always_exits_zero(tmp_path):
    raw = oc.SNAPSHOT.read_bytes()
    snapshot = json.loads(raw.decode("utf-8"))
    missing = oc.undeclared_success_responses(snapshot)
    routes = set(oc.contract(snapshot))
    assert {" ".join(line.split(" ")[:2]) for line in missing} <= routes
    synthetic = tmp_path / "doc.json"
    synthetic.write_bytes(oc.render(_doc()))
    for document in (oc.SNAPSHOT, synthetic):
        run = subprocess.run([sys.executable, str(TOOL), "coverage", "--document", str(document)], cwd=BACKEND,
                             capture_output=True, text=True, encoding="utf-8", timeout=120)
        assert run.returncode == 0, run.stdout + run.stderr
        assert run.stdout.isascii() and "declares no schema" in run.stdout
    assert f"no schema  GET /api/things 200 {JSON}" in run.stdout and "1 with a success response" in run.stdout
    assert oc.SNAPSHOT.read_bytes() == raw, "the coverage report must never rewrite the snapshot"


# ------------------------------------------------------------------------------------------------ changed types (DSA-11)
def _changes(change) -> list[str]:
    base = _doc()
    new = copy.deepcopy(base)
    change(new)
    assert oc.compare(base, new) == ([], []), "a type change alone is neither breaking nor an addition"
    return oc.type_changes(base, new)


def _limit(d) -> dict:
    return d["paths"]["/api/things"]["get"]["parameters"][0]


@pytest.mark.parametrize("change, line", [
    pytest.param(lambda d: _limit(d).update(schema={"type": "string"}),
                 f"{GET} :: parameter query limit: integer -> string", id="parameter-type"),
    pytest.param(lambda d: _limit(d).update(schema={"anyOf": [{"type": "integer"}, {"type": "null"}]}),
                 f"{GET} :: parameter query limit: integer -> integer | null", id="made-nullable"),
    pytest.param(lambda d: _limit(d).update(schema={}), f"{GET} :: parameter query limit: integer -> any", id="undeclared"),
    pytest.param(lambda d: S(d, "ThingIn")["properties"].update(name={"type": "string", "format": "date-time"}),
                 f"{POST} :: {BODY}.name: string -> string (date-time)", id="format"),
    pytest.param(lambda d: S(d, "ThingIn")["properties"].update(name={"type": "string", "enum": ["B", "A"]}),
                 f'{POST} :: {BODY}.name: string -> "A" | "B"', id="allowed-values"),
    pytest.param(lambda d: S(d, "ThingIn")["properties"]["tags"]["items"]["properties"].update(label={"type": "integer"}),
                 f"{POST} :: {BODY}.tags[].label: string -> integer", id="nested"),
    pytest.param(lambda d: S(d, "ThingIn")["properties"].update(tags={"type": "array", "items": {
        "type": "object", "properties": {"label": {"type": "string"}}, "additionalProperties": {"type": "integer"}}}),
                 f"{POST} :: {BODY}.tags: array of object -> array of map of integer", id="array-items"),
])
def test_a_changed_type_is_listed_with_both_sides_and_judged_by_no_rule(change, line):
    assert _changes(change) == [line]


def test_the_same_types_written_another_way_are_not_a_change():
    """A renamed model, an inlined one, and reordered alternatives and allowed values say the same thing."""
    def rewrite(d):
        d["components"]["schemas"]["Person"] = S(d, "Owner")
        S(d, "ThingIn")["properties"]["owner"] = {"oneOf": [{"type": "null"}, {"$ref": "#/components/schemas/Person"}]}
        _limit(d)["schema"] = {"type": ["integer"]}
    assert _changes(rewrite) == []


def test_the_check_command_lists_type_changes_and_still_passes(tmp_path):
    new = _doc()
    _limit(new)["schema"] = {"type": "string"}
    for name, doc in (("old.json", _doc()), ("new.json", new)):
        (tmp_path / name).write_bytes(oc.render(doc))
    run = subprocess.run([sys.executable, str(TOOL), "check", "--baseline", str(tmp_path / "old.json"), "--current",
                          str(tmp_path / "new.json")], cwd=BACKEND, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert run.returncode == 0 and run.stdout.isascii(), run.stdout + run.stderr
    assert "1 changed type(s) to review" in run.stdout and "PASS" in run.stdout
    assert f"  changed   {GET} :: parameter query limit: integer -> string" in run.stdout


# ------------------------------------------------------------------------------------------------ the real app
@pytest.fixture(scope="module")
def live() -> list[dict]:
    """The app's document, built twice by the tool (each in its own child process)."""
    return [oc.live_document(), oc.live_document()]


def test_the_document_is_built_deterministically(live):
    first, second = (oc.render(d) for d in live)
    assert first == second
    assert live[0]["openapi"].startswith("3.1")


def test_the_committed_snapshot_is_canonical():
    """openapi/openapi.json is the tool's own rendering (sorted keys, one-space indent), never a hand edit."""
    raw = oc.SNAPSHOT.read_bytes().replace(b"\r\n", b"\n")
    assert raw == oc.render(json.loads(raw.decode("utf-8")))


def test_the_app_still_serves_every_route_and_field_of_the_snapshot(live):
    breaking, _ = oc.compare(json.loads(oc.SNAPSHOT.read_bytes().decode("utf-8")), live[0])
    assert breaking == [], "\n".join(breaking[:50])


def test_the_command_fails_on_a_breaking_change_and_passes_without_one(tmp_path):
    snapshot = json.loads(oc.SNAPSHOT.read_bytes().decode("utf-8"))
    route = sorted(snapshot["paths"])[0]
    trimmed = copy.deepcopy(snapshot)
    trimmed["paths"].pop(route)
    current = tmp_path / "current.json"
    current.write_bytes(oc.render(trimmed))

    def run(*args):
        return subprocess.run([sys.executable, str(TOOL), "check", *args], cwd=BACKEND, capture_output=True, text=True,
                              encoding="utf-8", timeout=120)
    broken = run("--baseline", str(oc.SNAPSHOT), "--current", str(current))
    assert broken.returncode == 1, broken.stdout + broken.stderr
    assert "BREAKING  route removed:" in broken.stdout and route in broken.stdout and "FAIL" in broken.stdout
    same = run("--baseline", str(oc.SNAPSHOT), "--current", str(oc.SNAPSHOT))
    assert same.returncode == 0 and "PASS" in same.stdout, same.stdout + same.stderr
    missing = run("--baseline", str(tmp_path / "none.json"), "--current", str(current))
    assert missing.returncode == 2 and "no baseline" in missing.stdout
