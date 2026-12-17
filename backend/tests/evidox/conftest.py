import dataclasses

import pytest
from fastapi.testclient import TestClient

from evx_helpers import INCIDENT_KEY, ORIGIN, READ_KEY


@pytest.fixture()
def make_app(tmp_path):
    from app.evidox.app import create_app
    from app.evidox.config import Settings, key_digest
    from app.evidox.store import Store
    made = []

    def _make(**over):
        base = Settings(mode="mock", database_url=f"sqlite:///{(tmp_path / f'e{len(made)}.db').as_posix()}",
                        public_v1_enabled=True, allowed_origins=(ORIGIN,),
                        ops_read_key_digest=key_digest(READ_KEY), ops_incident_key_digest=key_digest(INCIDENT_KEY))
        s = dataclasses.replace(base, **over)
        app = create_app(s, Store(s.database_url))
        made.append(app)
        return app
    return _make


@pytest.fixture()
def client(make_app):
    return TestClient(make_app(), headers={"Origin": ORIGIN})
