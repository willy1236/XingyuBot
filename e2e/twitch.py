"""Twitch 情境共用的假憑證、頻道與獨立子行程。"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete
from sqlmodel import Session

from e2e.fake_twitch import BOT_ID, BOT_TOKEN, CLIENT_ID, Chatter, FakeTwitch
from starlib.database import (
    APIType,
    Credential,
    CredentialType,
    OAuthClient,
    OAuthToken,
    TwitchBotJoinChannel,
    TwitchChatCommand,
)
from starlib.database.postgresql.client import SQLRepository
from tests.helpers.temp_db import assert_test_database
from tests.runtime.harness import child_env

CHANNEL = Chatter(920000111, "e2e_streamer", "broadcaster")


@contextmanager
def chat_bot(db: SQLRepository, *commands: TwitchChatCommand) -> Iterator[FakeTwitch]:
    url = db.engine.url
    assert_test_database(url.database)
    if url.host not in {"127.0.0.1", "localhost"}:
        raise ValueError("Twitch E2E 需要本機測試資料庫")
    env = child_env(
        DB_HOST="127.0.0.1",
        DB_PORT=str(url.port or 5432),
        DB_USER=url.username,
        DB_PASSWORD=url.password,
        DB_NAME=url.database,
    )
    with Session(db.engine) as session:
        credential = Credential(type=CredentialType.Oauth2, source=APIType.Twitch, source_seq=2, client_name="E2E bot")
        session.add(credential)
        session.flush()
        client_id = credential.id
        session.add(
            OAuthClient(
                credential_id=client_id,
                client_id=CLIENT_ID,
                client_secret="e2e-twitch-bot-secret",
                redirect_uri="https://127.0.0.1/oauth/twitch",
                callback_uri="https://127.0.0.1",
                default_scopes=[],
            )
        )
        session.flush()
        session.add(
            OAuthToken(
                user_id=str(BOT_ID),
                client_credential_id=client_id,
                access_token=BOT_TOKEN,
                refresh_token="e2e-twitch-bot-refresh",
                scope=[],
                expires_at=datetime.now(UTC) + timedelta(hours=2),
            )
        )
        session.add(TwitchBotJoinChannel(twitch_id=CHANNEL.id, state="enabled", login=CHANNEL.login))
        session.add_all(commands)
        session.commit()

    try:
        with FakeTwitch(CHANNEL).run(env) as twitch:
            yield twitch
    finally:
        with Session(db.engine) as session:
            session.execute(delete(TwitchChatCommand).where(TwitchChatCommand.twitch_id == CHANNEL.id))
            session.execute(delete(TwitchBotJoinChannel).where(TwitchBotJoinChannel.twitch_id == CHANNEL.id))
            session.execute(delete(OAuthToken).where(OAuthToken.client_credential_id == client_id))
            session.execute(delete(OAuthClient).where(OAuthClient.credential_id == client_id))
            session.execute(delete(Credential).where(Credential.id == client_id))
            session.commit()
