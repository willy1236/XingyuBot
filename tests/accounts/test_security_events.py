"""`POST /security-events`：析域登出事件讓網站的 session 失效（假 auth server、假 bot，真實 PostgreSQL）。"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from starlib import sqldb
from starServer import bot_website
from tests.accounts.oidc_helpers import (  # noqa: F401  server 是 fixture
    EVENT_TOKEN,
    alive,
    callback,
    deliver,
    event_headers,
    link,
    login,
    new_client,
    point_settings_at,
    revocation,
    select_discord,
    server,
    session_rows,
    set_claims,
    set_header,
)
from tests.helpers.auth_server import SET_CONTENT_TYPE, SET_KID, ec_key, id_token, rsa_key, sign
from tests.helpers.dashboard_setup import make_session, make_twitch_session


# ====== 撤銷的範圍 ======
@pytest.mark.parametrize("path", ["single", "multi", "discordless"])
def test_revocation_ends_the_session_that_holds_the_sid(server, path):
    client, sid = login(server, path)

    res = deliver(revocation(server, sid))

    assert res.status_code == 202, res.text
    assert not alive(client)
    assert session_rows(server.account_id) == []


def test_revocation_leaves_every_other_session_alone(server):
    revoked, sid = login(server)
    account_id = server.account_id
    same_sid_again, _ = login(server, sid=sid, account_id=account_id)
    other_browser, _ = login(server, account_id=account_id)
    other_account, _ = login(server, "discordless")
    discord_client, twitch_client = new_client(), new_client()
    discord_client.cookies.set("dashboard_session", make_session(sqldb, session_id="discord-login"))
    twitch_client.cookies.set("dashboard_session", make_twitch_session(sqldb, session_id="twitch-login"))
    sqldb.release_session()

    res = deliver(revocation(server, sid))

    assert res.status_code == 202, res.text
    assert not alive(revoked) and not alive(same_sid_again)
    survivors = {
        "同帳號的其他瀏覽器": other_browser,
        "別人的 session": other_account,
        "Discord 登入": discord_client,
        "Twitch 登入": twitch_client,
    }
    assert [name for name, client in survivors.items() if not alive(client)] == []


def test_redelivering_the_same_event_has_the_same_result(server):
    client, sid = login(server)
    bystander, _ = login(server)
    token = revocation(server, sid)

    first, second = deliver(token), deliver(token)

    assert (first.status_code, second.status_code) == (202, 202)
    assert not alive(client) and alive(bystander)


def test_old_iat_is_still_accepted(server):
    """重試的事件可能是數天前簽發的。"""
    client, sid = login(server)

    res = deliver(revocation(server, sid, iat=1_700_000_000))

    assert res.status_code == 202, res.text
    assert not alive(client)


def test_rotated_signing_key_is_fetched_again(server):
    first, first_sid = login(server)
    second, second_sid = login(server)
    assert deliver(revocation(server, first_sid)).status_code == 202
    server.set_keys = [ec_key(), ec_key("rotated-key", "rotated")]

    token = sign(set_header(kid="rotated-key"), set_claims(server, second_sid), ec_key("rotated-key", "rotated"))
    res = deliver(token)

    assert res.status_code == 202, res.text
    assert not alive(second)


# ====== 登入進行中收到撤銷 ======
def test_revocation_on_the_pick_screen_prevents_the_session(server):
    link(server, "multi")
    client = new_client()
    callback(client, server)

    res = deliver(revocation(server, server.sid))

    assert res.status_code == 202, res.text
    selected = select_discord(client)
    assert selected.status_code in (400, 401), selected.text
    assert client.cookies.get("dashboard_session") is None
    assert session_rows(server.account_id) == []


@pytest.mark.parametrize("path", ["single", "discordless"])
def test_revocation_during_the_callback_prevents_the_session(server, monkeypatch, path):
    """撤銷在 callback 已換到 ID token、還沒建立 session 時抵達。"""
    link(server, path)
    revoked_sid = server.sid
    find = server.directory.find_by_account_id
    delivered = []

    async def find_while_revoked(account_id):
        if not delivered:
            transport = httpx.ASGITransport(app=bot_website.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as auth_server:
                res = await auth_server.post(
                    "/security-events", content=revocation(server, revoked_sid), headers=event_headers()
                )
                delivered.append(res.status_code)
        return await find(account_id)

    monkeypatch.setattr(server.directory, "find_by_account_id", find_while_revoked)
    client = new_client()

    callback(client, server)

    assert delivered == [202]
    assert client.cookies.get("dashboard_session") is None
    assert session_rows(server.account_id) == []
    # 只擋撤銷掉的 sid：下一次登入照常
    login(server, path, account_id=server.account_id)


# ====== 偽造與格式錯誤 ======
def _signed(header: dict | None = None, claims: dict | None = None, key=None):
    """組出偽造的 SET：`header`、`claims` 覆寫合法值，`key` 換掉簽章金鑰。"""

    def build(server, sid):
        return sign(set_header(**(header or {})), set_claims(server, sid, **(claims or {})), key or ec_key())

    return build


def _hs256_with_public_key(server, sid):
    return sign(set_header(alg="HS256"), set_claims(server, sid), ec_key().as_pem(private=False))


def _genuine_id_token(server, sid):
    return id_token(server.issuer, "xingyu-website", str(server.account_id), sid)


FORGED_SETS = [
    pytest.param(_signed(key=ec_key(SET_KID, "forger")), 400, id="bad-signature"),
    pytest.param(_signed(claims={"aud": "domalyze-api"}), 400, id="set-for-another-receiver"),
    pytest.param(_signed(claims={"iss": "https://other-issuer.example.test"}), 400, id="wrong-iss"),
    pytest.param(_signed(header={"alg": "none"}), 400, id="alg-none"),
    pytest.param(_hs256_with_public_key, 400, id="alg-hs256-with-public-key"),
    pytest.param(_signed(header={"alg": "RS256"}, key=rsa_key(SET_KID, "forger")), 400, id="alg-rs256"),
    pytest.param(_signed(header={"typ": "JWT"}), 400, id="typ-jwt"),
    pytest.param(_signed(header={"typ": None}), 400, id="typ-missing"),
    pytest.param(_genuine_id_token, 400, id="id-token-as-set"),
    pytest.param(lambda server, sid: "not-a-jwt", 400, id="garbage"),
    pytest.param(_signed(header={"kid": "nobody"}, key=ec_key("nobody", "forger")), 503, id="unknown-kid"),
    pytest.param(_signed(claims={"sub_id": {"format": "iss_sub", "sub": "x"}}), 400, id="sub-id-not-opaque"),
    pytest.param(_signed(claims={"sub_id": {"format": "opaque"}}), 400, id="sub-id-without-id"),
    pytest.param(_signed(claims={"sub_id": {"format": "opaque", "id": 7}}), 400, id="sub-id-not-string"),
]


def assert_rejected_without_effect(server, client, sid, res, status):
    assert res.status_code == status, res.text
    assert alive(client), "被拒絕的事件不能讓 session 失效"
    # 對照：同一個 sid 的合法事件有效，前面的存活才有意義
    assert deliver(revocation(server, sid)).status_code == 202
    assert not alive(client)


@pytest.mark.parametrize(("forge", "status"), FORGED_SETS)
def test_forged_or_malformed_set_is_rejected(server, forge, status):
    client, sid = login(server)

    res = deliver(forge(server, sid))

    assert_rejected_without_effect(server, client, sid, res, status)


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({"Content-Type": SET_CONTENT_TYPE}, id="no-token"),
        pytest.param(event_headers("wrong-token"), id="wrong-token"),
        pytest.param(event_headers(EVENT_TOKEN[:-1]), id="token-prefix"),
        pytest.param(event_headers() | {"Authorization": f"Basic {EVENT_TOKEN}"}, id="not-bearer"),
    ],
)
def test_delivery_without_the_shared_token_is_unauthorized(server, headers):
    client, sid = login(server)

    res = deliver(revocation(server, sid), headers)

    assert_rejected_without_effect(server, client, sid, res, 401)


@pytest.mark.parametrize("configured", [None, ""], ids=["unset", "empty"])
def test_every_delivery_is_unauthorized_until_the_token_is_configured(server, monkeypatch, configured):
    client, sid = login(server)
    point_settings_at(monkeypatch, server, event_token=configured)

    results = [
        deliver(revocation(server, sid), headers).status_code
        for headers in (event_headers(), event_headers(""), event_headers("None"), {"Content-Type": SET_CONTENT_TYPE})
    ]

    assert results == [401, 401, 401, 401]
    assert alive(client)


def test_wrong_content_type_is_rejected(server):
    client, sid = login(server)

    res = deliver(revocation(server, sid), event_headers() | {"Content-Type": "application/json"})

    assert_rejected_without_effect(server, client, sid, res, 400)


def test_unreachable_jwks_asks_for_redelivery(server):
    client, sid = login(server)
    server.set_jwks_fail = True
    token = sign(set_header(kid="not-cached"), set_claims(server, sid), ec_key("not-cached", "other"))

    res = deliver(token)

    server.set_jwks_fail = False
    assert_rejected_without_effect(server, client, sid, res, 503)


def test_rejected_event_does_not_block_a_login_in_progress(server):
    link(server)
    client = new_client()

    res = deliver(sign(set_header(), set_claims(server, server.sid), ec_key(SET_KID, "forger")))

    assert res.status_code == 400, res.text
    callback(client, server)
    assert alive(client)


@pytest.mark.parametrize(
    "event_type",
    [
        "https://schemas.openid.net/secevent/risc/event-type/account-disabled",
        "https://example.test/secevent/event-type/unknown",
    ],
)
def test_unrecognised_event_is_accepted_and_ignored(server, event_type):
    client, sid = login(server)

    res = deliver(revocation(server, sid, events={event_type: {}}))

    assert res.status_code == 202, res.text
    assert alive(client)


# ====== 資料庫失敗 ======
@contextmanager
def session_deletes_fail():
    """讓資料庫拒絕刪除 session，不論受測程式用什麼方式刪。"""
    with sqldb.engine.begin() as conn:
        conn.execute(
            text(
                "CREATE FUNCTION credentials.fail_session_delete() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'database unavailable'; END $$"
            )
        )
        conn.execute(
            text(
                "CREATE TRIGGER fail_session_delete BEFORE DELETE ON credentials.dashboard_session "
                "FOR EACH STATEMENT EXECUTE FUNCTION credentials.fail_session_delete()"
            )
        )
    try:
        yield
    finally:
        with sqldb.engine.begin() as conn:
            conn.execute(text("DROP TRIGGER fail_session_delete ON credentials.dashboard_session"))
            conn.execute(text("DROP FUNCTION credentials.fail_session_delete()"))


def test_database_failure_is_not_acknowledged_and_redelivery_succeeds(server):
    client, sid = login(server)
    token = revocation(server, sid)

    with session_deletes_fail():
        failed = deliver(token)

    assert failed.status_code == 500, failed.text
    assert alive(client)
    assert deliver(token).status_code == 202
    assert not alive(client)


# ====== 外洩 ======
def test_sid_and_event_token_never_reach_responses_or_logs(server, caplog):
    caplog.set_level(logging.INFO)
    sids = [str(uuid4()) for _ in range(3)]
    exposed = []

    def record(res):
        exposed.append(f"{res.status_code} {dict(res.headers)} {res.headers.get_list('set-cookie')} {res.text}")
        return res

    single, _ = login(server, sid=sids[0])
    record(single.get("/dashboard/me"))
    link(server, "multi")
    server.sid = sids[1]
    picker = new_client()
    record(callback(picker, server))
    record(picker.get("/dashboard/login/candidates"))
    record(select_discord(picker))
    record(picker.get("/dashboard/me"))

    token = revocation(server, sids[0])
    record(deliver(token, event_headers("wrong-token")))
    record(deliver(sign(set_header(), set_claims(server, sids[0]), ec_key(SET_KID, "forger"))))
    record(deliver(revocation(server, sids[0], events={"https://example.test/unknown": {}})))
    record(deliver(revocation(server, sids[0], aud="domalyze-api")))
    with session_deletes_fail():
        assert record(deliver(token)).status_code == 500
    assert record(deliver(token)).status_code == 202
    assert record(deliver(revocation(server, sids[1]))).status_code == 202
    link(server, "multi")
    server.sid = sids[2]
    late = new_client()
    record(callback(late, server))
    record(deliver(revocation(server, sids[2])))
    record(select_discord(late))
    record(single.get("/dashboard/me"))

    logs = caplog.text + "".join(str(r.exc_info[1]) for r in caplog.records if r.exc_info)
    for name, secret in [("event token", EVENT_TOKEN), *((f"sid[{i}]", s) for i, s in enumerate(sids))]:
        assert [r for r in exposed if secret in r] == [], f"{name} 出現在回應"
        assert secret not in logs, f"{name} 出現在 log"
