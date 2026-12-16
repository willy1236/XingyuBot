"""個人區：可見範圍的共用判斷與 /dashboard/personal/overview（假 auth server、假 bot，真實 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from starlib import sclient
from starServer.dashboard import personal
from starServer.dashboard.personal import PersonalScope, personal_scope, require_personal
from starServer.dashboard.session import SessionInfo
from tests.accounts.personal_helpers import OWN, directory, identity  # noqa: F401  (fixture)
from tests.helpers.accounts import OTHER_ID, FakeBot
from tests.helpers.dashboard_auth import FRONTEND, USER_ID, make_app, make_session

pytestmark = pytest.mark.usefixtures("dashboard_env")

OTHER = int(OTHER_ID)
HEADERS = {"Origin": FRONTEND}


def scope_of(info: SessionInfo) -> PersonalScope:
    return asyncio.run(personal_scope(info))


class TestPersonalScope:
    def test_with_account(self, identity):
        acc_id = uuid4()
        info = SessionInfo(
            "sid", USER_ID, "n", None, account_id=acc_id, account_username="willy", discord_ids=(OWN, OTHER)
        )
        assert scope_of(info) == PersonalScope(acc_id, "willy", [OWN, OTHER], False, acc_id, True, False)

    def test_partial_when_stale_and_only_own(self, identity):
        acc_id = uuid4()
        info = SessionInfo("sid", USER_ID, "n", None, account_id=acc_id, discord_ids=(OWN,), stale=True)
        s = scope_of(info)
        assert s.partial and s.discord_ids == [OWN] and s.account_username is None


@pytest.fixture
def client(repo, identity, monkeypatch) -> TestClient:
    monkeypatch.setattr(personal, "sqldb", repo)
    monkeypatch.setattr(sclient, "bot", FakeBot({OWN: ("Some One", "abc"), OTHER: ("Other", None)}))
    app = make_app()

    @app.post("/dashboard/probe-write")
    async def probe(scope: PersonalScope = Depends(require_personal(write=True))):
        return {"ok": True}

    c = TestClient(app, base_url="https://testserver", follow_redirects=False)
    make_session(repo)
    c.cookies.set("dashboard_session", "sid")
    return c


class TestRequirePersonal:
    def test_write_requires_account(self, client):
        res = client.post("/dashboard/probe-write", headers=HEADERS)
        assert (res.status_code, res.json()) == (403, {"error": "domalyze_required"})
