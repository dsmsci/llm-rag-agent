import os
from uuid import uuid4

import pytest

from nimbus.storage import db

os.environ["PROVIDER"] = "mock"
os.environ.setdefault("EMBEDDER", "offline")


@pytest.fixture(scope="session", autouse=True)
def schema():
    db.init()


@pytest.fixture
def conn():
    with db.connect() as connection, connection.transaction(force_rollback=True):
        yield connection


@pytest.fixture(scope="session")
def gateway(schema):
    """Isolate all integration tests from an already running live stack."""
    from nimbus.agent import actions, retrieval
    from nimbus.bench.harness import serve

    with db.connect() as conn:
        retrieval.index_documents(conn)
    with pytest.MonkeyPatch.context() as patch:
        for actor in actions.users():
            patch.setenv(f"TOKEN_{actor.user_id.upper()}", uuid4().hex)
        patch.setenv("DOMAIN_SECRET", uuid4().hex)
        with serve("nimbus.api.domain:app", "/health") as (client, _):
            url = str(client.base_url).rstrip("/")
            patch.setenv("DOMAIN_URL", url)
            yield url
