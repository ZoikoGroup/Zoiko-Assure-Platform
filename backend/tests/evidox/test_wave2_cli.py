"""The operator CLI drives the whole Wave 2 workflow, including its refusals (exit code 2, no traceback)."""
import json

from app.evidox import corpus, editorial_cli
from app.evidox.config import Settings
from app.evidox.store import Store


def test_cli_end_to_end(tmp_path, capsys):
    s = Settings(mode="mock", database_url=f"sqlite:///{(tmp_path / 'c.db').as_posix()}", citation_hosts=("example.org",))
    st = Store(s.database_url)
    corpus.CACHE.invalidate()

    def cli(actor, role, *args):
        return editorial_cli.run(["--actor", actor, "--role", role, *args], s, st)

    spec = tmp_path / "src.json"
    spec.write_text(json.dumps({"source_id": "ZA-PUB-001", "revision": "r1", "canonical_url": "https://www.example.org/overview",
        "title": "Overview", "owner_role": "Product", "licence": "owned", "provenance": "synthetic",
        "spans": ["Zoiko Assure is designed to connect regulation to evidence."],
        "valid_from": "2026-01-01T00:00:00Z", "valid_to": "2099-01-01T00:00:00Z"}))
    assert cli("erin", "editor", "import-seed") == 0
    assert cli("erin", "editor", "source-add", str(spec)) == 0
    assert cli("erin", "editor", "source-submit", "ZA-PUB-001", "r1") == 0
    assert cli("erin", "reviewer", "source-approve", "ZA-PUB-001", "r1", "--reason", "self") == 2      # refused
    assert cli("rae", "reviewer", "source-approve", "ZA-PUB-001", "r1", "--reason", "verified") == 0
    assert cli("erin", "editor", "faq-edit", "KB-07", "--stage", "TARGET", "--spans", "ZA-PUB-001:r1:1") == 0
    assert cli("erin", "editor", "faq-submit", "KB-07") == 0
    assert cli("rae", "reviewer", "faq-approve", "KB-07", "--reason", "ok") == 0                      # KB-07 is not high-risk
    assert cli("max", "release_manager", "release-build", "REL-1") == 0
    assert cli("max", "release_manager", "release-activate", "REL-1") == 0
    capsys.readouterr()
    assert cli("max", "release_manager", "status") == 0
    status = json.loads(capsys.readouterr().out)
    assert status["active_release"] == "REL-1" and status["servable_records"] == 1 and status["faq_states"]["DRAFT"] == 17
    assert cli("max", "release_manager", "source-revoke", "ZA-PUB-001", "r1", "--reason-code", "superseded") == 0
    capsys.readouterr()
    cli("max", "release_manager", "status")
    assert json.loads(capsys.readouterr().out)["servable_records"] == 0
