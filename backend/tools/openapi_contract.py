"""The API contract: the committed OpenAPI snapshot and the breaking-change check (T5-01, audit F-H01).

    python tools/openapi_contract.py check        # the live app against openapi/openapi.json; exit 1 on a breaking change
    python tools/openapi_contract.py write        # regenerate openapi/openapi.json from the app
    python tools/openapi_contract.py dump         # print the app's document (the snapshot's exact bytes)
    python tools/openapi_contract.py check --baseline OLD.json --current NEW.json    # compare two documents
    python tools/openapi_contract.py coverage     # list 2xx responses that declare no schema (DSA-11); always exit 0

`check` also lists changed field types, formats and allowed values (DSA-11), which never change its result.

What fails. ZA-API-001 v1.0 §02 "Compatibility classes" (Proposed for lock) lists "Rename/remove field | No" and "Make
optional field required | No | Breaking; new major or new explicit action/operation". §29 says "CI compares current
contract to last released v1 and fails unapproved breaking changes" (API-REQ-041). This check fails on:
  * a removed route: a method and path in the snapshot that the app no longer serves;
  * a removed field: a parameter (path, query, header or cookie), a request body media type, or a request or response
    body property at any depth that the snapshot declares and the app no longer does. A renamed field shows as removed;
  * an optional request field made required: a parameter, request body or request body property.

What passes: additions. §02 allows "Add endpoint/resource", "Add optional request field" and "Add optional response
field", and so does this check. New routes, fields, responses and media types are listed but don't fail the check, and
neither does a response field becoming required.

Listed but not judged: a parameter, request body or property whose type, format or allowed values changed. Which of those
are breaking has no controlled rule yet (an API-owner decision), so they are printed for the reviewer and pass.

Neither checked nor listed, for the same reason: length and range limits; removed status codes or media types that
declare no fields; authorization changes; deprecation marking; and changes of meaning, which §02 also forbids but which
no schema shows.

Response fields are checked only where the contract declares them. Today no 2xx response declares a schema, because the
routes return plain dicts without a response_model. So the only response fields protected are those of the declared
error schemas, such as the 422 validation error. `coverage` lists those success responses (DSA-11). It only reports:
which schema each should declare, and whether declaring one should filter the response, are API-owner decisions.

Changing the contract on purpose. A breaking change needs approval (§29 "fails unapproved breaking changes"). Once it is
approved, run `write` in the same change, so the review shows the contract diff. Additive changes pass without it;
write them into the snapshot when the contract is released, since §29 compares against the last released contract.

Building the document needs no database: it comes from the route declarations. The document is built in a child process
whose environment this tool pins: no backend/.env, no DATABASE_URL or other ZA_* setting from the caller, and an explicit
throwaway SQLite opt-in in a temporary data directory. So it never connects to or writes into a real database. Standard
library only.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
SNAPSHOT = BACKEND / "openapi" / "openapi.json"
METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
REQUEST = ("parameter ", "request body ")  # fields whose optional -> required change is breaking (§02)


# ------------------------------------------------------------------------------------------------ the document
def render(doc: dict) -> bytes:
    """The snapshot's bytes: sorted keys, one-space indent, UTF-8, final newline. The same document always renders to
    the same bytes."""
    return (json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=False) + "\n").encode("utf-8")


def live_document() -> dict:
    """The app's OpenAPI document, built in a child process with the pinned environment described above."""
    with tempfile.TemporaryDirectory(prefix="za-openapi-") as tmp:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ZA_", "DATABASE_"))}
        env.update(ZA_ENVIRONMENT="test", ZA_SKIP_DOTENV="1", ZA_ALLOW_SQLITE="1", ZA_DEMO_MODE="0",
                   ZA_DATA_DIR=str(Path(tmp) / "data"))
        out = Path(tmp) / "openapi.json"
        r = subprocess.run([sys.executable, str(Path(__file__).resolve()), "_emit", str(out)], cwd=BACKEND, env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        if r.returncode != 0 or not out.exists():
            raise RuntimeError(f"could not build the OpenAPI document from the app:\n{(r.stderr or r.stdout)[-4000:]}")
        return json.loads(out.read_bytes().decode("utf-8"))


def _emit(path: str) -> None:
    """Child process only: import the app and write its rendered document to `path`."""
    sys.path.insert(0, str(BACKEND))
    from app.main import app
    Path(path).write_bytes(render(app.openapi()))


# ------------------------------------------------------------------------------------------------ the contract
def _pointer(doc: dict, ref: str):
    """A local JSON reference ("#/components/schemas/Name")."""
    if not ref.startswith("#/"):
        raise ValueError(f"only local references are supported, not {ref!r}")
    node = doc
    for part in ref[2:].split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def _deref(doc: dict, obj):
    seen = set()
    while isinstance(obj, dict) and "$ref" in obj and obj["$ref"] not in seen:
        seen.add(obj["$ref"])
        obj = _pointer(doc, obj["$ref"])
    return obj


def _walk(doc: dict, schema, at: str, stack: tuple = ()):
    """(field, required, schema) for every property under `schema`, each keyed by its path from `at`: `.name` for a
    property, `[]` for array items, `{}` for the values of a map. A field is required when its own object lists it. A
    schema that refers back to itself is walked once along each path; its repeated fields are those already listed
    above it."""
    if not isinstance(schema, dict):
        return
    ref = schema.get("$ref")
    if ref is not None and ref not in stack:
        yield from _walk(doc, _pointer(doc, ref), at, stack + (ref,))
    for key in ("allOf", "anyOf", "oneOf"):
        for part in schema.get(key) or []:
            yield from _walk(doc, part, at, stack)
    required = set(schema.get("required") or [])
    for name, sub in (schema.get("properties") or {}).items():
        yield f"{at}.{name}", name in required, sub
        yield from _walk(doc, sub, f"{at}.{name}", stack)
    if isinstance(schema.get("items"), dict):
        yield from _walk(doc, schema["items"], f"{at}[]", stack)
    for i, part in enumerate(schema.get("prefixItems") or []):
        yield from _walk(doc, part, f"{at}[{i}]", stack)
    if isinstance(schema.get("additionalProperties"), dict):
        yield from _walk(doc, schema["additionalProperties"], f"{at}{{}}", stack)


def _operations(doc: dict):
    """(route, its fields as `_walk` yields them) for every operation in an OpenAPI document. A route is "METHOD /path".
    Its fields: "parameter <in> <name>", "request body <media type>" and its properties ("request body <media
    type>.name..."), and "response <status> <media type>.name..." for the properties of each declared response."""
    def fields(shared: list, op: dict):
        for p in (_deref(doc, p) for p in [*shared, *(op.get("parameters") or [])]):
            yield f"parameter {p['in']} {p['name']}", bool(p.get("required")), p.get("schema")
        body = _deref(doc, op.get("requestBody"))
        if isinstance(body, dict):
            for media, content in (body.get("content") or {}).items():
                schema = (content or {}).get("schema")
                yield f"request body {media}", bool(body.get("required")), schema
                yield from _walk(doc, schema, f"request body {media}")
        for status, response in (op.get("responses") or {}).items():
            for media, content in ((_deref(doc, response) or {}).get("content") or {}).items():
                yield from _walk(doc, (content or {}).get("schema"), f"response {status} {media}")
    for path, item in (doc.get("paths") or {}).items():
        item = _deref(doc, item)
        for method, op in item.items():
            if method in METHODS:
                yield f"{method.upper()} {path}", fields(item.get("parameters") or [], op)


def contract(doc: dict) -> dict[str, dict[str, bool]]:
    """{route: {field: required}}, routes and fields named as in `_operations`."""
    out: dict[str, dict[str, bool]] = {}
    for route, fields in _operations(doc):
        mine = out[route] = {}
        for field, required, _ in fields:
            mine[field] = mine.get(field, False) or required
    return out


def _types(doc: dict, schema, stack: tuple = ()) -> set[str]:
    """What a field may hold, one entry per alternative: "string", "string (date-time)", "array of integer", an allowed
    value as JSON, and "any" where the schema doesn't say."""
    if not isinstance(schema, dict) or schema.get("$ref") in stack:
        return set() if isinstance(schema, dict) else {"any"}
    if "$ref" in schema:
        return _types(doc, _pointer(doc, schema["$ref"]), stack + (schema["$ref"],))
    parts = [p for key in ("allOf", "anyOf", "oneOf") for p in schema.get(key) or []]
    if parts:
        return set().union(*(_types(doc, p, stack) for p in parts))
    if "enum" in schema or "const" in schema:
        return {json.dumps(v, ensure_ascii=True) for v in schema.get("enum", [schema.get("const")])}
    kinds = schema.get("type") or ("object" if "properties" in schema else "any")
    out = set()
    for kind in [kinds] if isinstance(kinds, str) else kinds:
        inner = schema.get("items") if kind == "array" else schema.get("additionalProperties") if kind == "object" else None
        if isinstance(inner, dict):
            held = " | ".join(sorted(_types(doc, inner, stack))) or "itself"
            kind = f"{'array' if kind == 'array' else 'map'} of {held}"
        out.add(f"{kind} ({schema['format']})" if "format" in schema else kind)
    return out


def type_changes(baseline: dict, current: dict) -> list[str]:
    """Every field in both documents whose type, format or allowed values differ, sorted. Reported only: which of these
    are breaking is an API-owner decision."""
    def types(doc: dict) -> dict[tuple[str, str], set[str]]:
        out: dict[tuple[str, str], set[str]] = {}
        for route, fields in _operations(doc):
            for field, _, schema in fields:
                out.setdefault((route, field), set()).update(_types(doc, schema))
        return out
    old, new = types(baseline), types(current)
    show = lambda kinds: " | ".join(sorted(kinds))  # noqa: E731
    return [f"{route} :: {field}: {show(old[route, field])} -> {show(new[route, field])}"
            for route, field in sorted(old.keys() & new.keys()) if old[route, field] != new[route, field]]


def _without_descendants(keys: list[str]) -> list[str]:
    """Drop the fields inside a field already in the list (a removed object reports once, not once per property)."""
    kept: list[str] = []
    for k in sorted(keys):
        if not any(k.startswith(p) and k[len(p):len(p) + 1] in (".", "[", "{") for p in kept):
            kept.append(k)
    return kept


def compare(baseline: dict, current: dict) -> tuple[list[str], list[str]]:
    """(breaking changes, additions) from `baseline` to `current`, each sorted. Only the breaking list fails a check."""
    old, new = contract(baseline), contract(current)
    breaking = [f"route removed: {r}" for r in sorted(old.keys() - new.keys())]
    added = [f"route added: {r}" for r in sorted(new.keys() - old.keys())]
    for route in sorted(old.keys() & new.keys()):
        was, now = old[route], new[route]
        breaking += [f"field removed: {route} :: {f}" for f in _without_descendants(list(was.keys() - now.keys()))]
        breaking += [f"optional request field made required: {route} :: {f}" for f in sorted(was.keys() & now.keys())
                     if f.startswith(REQUEST) and not was[f] and now[f]]
        added += [f"field added: {route} :: {f}" for f in _without_descendants(list(now.keys() - was.keys()))]
    return breaking, added


def undeclared_success_responses(doc: dict) -> list[str]:
    """Every success (2xx) response body that declares no schema, as "METHOD /path STATUS media-type", sorted: a media
    type whose schema is absent or empty ({}), which is what FastAPI publishes for a route without a response model.
    DSA-11's acceptance is that none remains. A success response that declares no body at all (a 204, say) is not
    listed: it promises no fields. Reported only: which schema a route should declare is the API owner's decision."""
    out = []
    for path, item in (doc.get("paths") or {}).items():
        item = _deref(doc, item)
        for method, op in item.items():
            if method not in METHODS:
                continue
            for status, response in (op.get("responses") or {}).items():
                if not str(status).startswith("2"):
                    continue
                for media, content in ((_deref(doc, response) or {}).get("content") or {}).items():
                    if not (content or {}).get("schema"):
                        out.append(f"{method.upper()} {path} {status} {media}")
    return sorted(out)


# ------------------------------------------------------------------------------------------------ command line
def _load(path: Path) -> dict:
    return json.loads(path.read_bytes().decode("utf-8"))


def _check(baseline_path: Path, current_path: Path | None) -> int:
    if not baseline_path.exists():
        print(f"OpenAPI contract: no baseline at {baseline_path}. Create it with: python tools/openapi_contract.py write")
        return 2
    baseline = _load(baseline_path)
    current = _load(current_path) if current_path else live_document()
    breaking, added = compare(baseline, current)
    changed = type_changes(baseline, current)
    source = str(current_path) if current_path else "the live app"
    print(f"OpenAPI contract: {source} against {baseline_path.name}: {len(contract(baseline))} routes in the baseline, "
          f"{len(contract(current))} now; {len(breaking)} breaking change(s), {len(added)} addition(s), "
          f"{len(changed)} changed type(s) to review.")
    for line in added:
        print(f"  added     {line}")
    for line in changed:
        print(f"  changed   {line}")
    for line in breaking:
        print(f"  BREAKING  {line}")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error title=OpenAPI contract::{line}")
    if breaking:
        # Console output stays ASCII, so it reads the same in any terminal encoding.
        print("FAIL: removed routes or fields, or optional request fields made required, break existing clients "
              "(ZA-API-001 section 02). Restore them. For an approved breaking change, regenerate the snapshot in the "
              "same change: python tools/openapi_contract.py write")
        return 1
    print("PASS: every route and field of the baseline is still served.")
    return 0


def _coverage(document_path: Path | None) -> int:
    """Report the success responses that declare no schema. Always exits 0: a report, not a gate."""
    doc = _load(document_path) if document_path else live_document()
    missing = undeclared_success_responses(doc)
    operations = {" ".join(line.split(" ")[:2]) for line in missing}
    source = str(document_path) if document_path else "the live app"
    print(f"OpenAPI 2xx response schemas (DSA-11): {source}: {len(contract(doc))} operations; {len(operations)} with a "
          f"success response that declares no schema ({len(missing)} response bodies).")
    for line in missing:
        print(f"  no schema  {line}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_emit"] and len(argv) == 2:
        _emit(argv[1])
        return 0
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n\n".join(__doc__.split("\n\n")[1:]))
    sub = ap.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="fail on a breaking change against the baseline")
    check.add_argument("--baseline", type=Path, default=SNAPSHOT, help="default: openapi/openapi.json")
    check.add_argument("--current", type=Path, default=None, help="a document to check instead of the live app")
    sub.add_parser("write", help="regenerate openapi/openapi.json from the app")
    sub.add_parser("dump", help="print the app's document")
    coverage = sub.add_parser("coverage", help="list success responses that declare no schema (report only)")
    coverage.add_argument("--document", type=Path, default=None, help="a document to report on instead of the live app")
    args = ap.parse_args(argv)
    if args.command == "check":
        return _check(args.baseline, args.current)
    if args.command == "coverage":
        return _coverage(args.document)
    data = render(live_document())
    if args.command == "write":
        SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT.write_bytes(data)
        print(f"wrote {SNAPSHOT.relative_to(BACKEND)} ({len(data)} bytes)")
    else:
        sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
