"""為本輪 Twitch 聊天室情境準備假憑證、獨立頻道與共用子行程。"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete
from sqlmodel import Session

from e2e.fake_twitch import BOT_ID, BOT_TOKEN, CLIENT_ID, Chatter, FakeTwitch, broadcaster_token
from starlib.database import (
    APIType,
    Credential,
    CredentialType,
    OAuthClient,
    OAuthToken,
    TwitchAutomodBlock,
    TwitchBotJoinChannel,
    TwitchChannelAudit,
    TwitchChatCommand,
    TwitchEnforcementLog,
    TwitchEventResponse,
    TwitchModerationFilter,
)
from starlib.database.postgresql.client import SQLRepository
from starlib.twitch_tokens import BROADCASTER_CLIENT_SEQ, ENABLE_SCOPES, STREAM_INFO_SCOPES
from tests.helpers.temp_db import assert_test_database
from tests.runtime.harness import child_env


@contextmanager
def chat_bot(
    db: SQLRepository,
    channels: tuple[Chatter, ...],
    settings: tuple[TwitchChatCommand | TwitchModerationFilter | TwitchEventResponse, ...],
    topics: dict[int, str],
) -> Iterator[FakeTwitch]:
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
        REDIS_URL=os.environ["REDIS_URL"],
    )
    try:
        broadcaster = db.get_oauth_client(APIType.Twitch, BROADCASTER_CLIENT_SEQ)
        broadcaster_client_id, broadcaster_credential_id = broadcaster.client_id, broadcaster.credential_id
    finally:
        db.release_session()
    expires = datetime.now(UTC) + timedelta(hours=2)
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
                expires_at=expires,
            )
        )
        for channel in channels:
            session.add(TwitchBotJoinChannel(twitch_id=channel.id, state="enabled", login=channel.login))
            session.add(
                OAuthToken(
                    user_id=str(channel.id),
                    client_credential_id=broadcaster_credential_id,
                    access_token=broadcaster_token(channel.id),
                    refresh_token="e2e-broadcaster-refresh",
                    scope=ENABLE_SCOPES + STREAM_INFO_SCOPES,
                    expires_at=expires,
                )
            )
        session.add_all(settings)
        session.commit()

    try:
        with FakeTwitch(channels, broadcaster_client_id, topics).run(env) as twitch:
            yield twitch
    finally:
        with Session(db.engine) as session:
            channel_ids = [channel.id for channel in channels]
            for model in (
                TwitchChatCommand,
                TwitchModerationFilter,
                TwitchEnforcementLog,
                TwitchEventResponse,
                TwitchChannelAudit,
                TwitchAutomodBlock,
                TwitchBotJoinChannel,
            ):
                session.execute(delete(model).where(model.twitch_id.in_(channel_ids)))
            session.execute(
                delete(OAuthToken).where(
                    OAuthToken.client_credential_id == broadcaster_credential_id,
                    OAuthToken.user_id.in_([str(channel_id) for channel_id in channel_ids]),
                )
            )
            session.execute(delete(OAuthToken).where(OAuthToken.client_credential_id == client_id))
            session.execute(delete(OAuthClient).where(OAuthClient.credential_id == client_id))
            session.execute(delete(Credential).where(Credential.id == client_id))
            session.commit()
