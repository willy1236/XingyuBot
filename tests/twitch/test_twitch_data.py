"""Twitch 頻道功能資料（指令、計時訊息、事件回應、擋下紀錄）的 sqldb 存取函式。用綁在外層交易的 repo，測完 rollback。"""

from sqlmodel import select

from starlib.database import (
    TwitchAutomodBlock,
    TwitchChannelAudit,
    TwitchChatCommand,
    TwitchEventResponse,
    TwitchPoint,
    TwitchTimer,
)

TWITCH_ID = 2000000011
OTHER_ID = 2000000012


def test_依_twitch_id_刪除頻道資料_不碰修改紀錄與其他頻道(repo):
    for tid in (TWITCH_ID, OTHER_ID):
        repo.save_twitch_chat_command(TwitchChatCommand(twitch_id=tid, name="hi", response="a"))
        repo.save_twitch_timer(TwitchTimer(twitch_id=tid, message="m", interval_minutes=5))
        repo.save_twitch_event_response(TwitchEventResponse(twitch_id=tid, event_kind="raid", template="t"))
        repo.add_twitch_automod_block(tid, "command", "hi", "x", "automod")
        repo.session.add(TwitchPoint(twitch_id=1, broadcaster_id=tid, point=3))
        repo.session.add(
            TwitchChannelAudit(
                twitch_id=tid,
                actor_platform="twitch",
                actor_id="1",
                actor_name="a",
                source="dashboard",
                target_kind="command",
                target_key="hi",
                action="create",
            )
        )
    repo.session.flush()

    repo.delete_twitch_channel_data(TWITCH_ID)

    def counts(tid: int) -> list[int]:
        models = (TwitchChatCommand, TwitchTimer, TwitchEventResponse, TwitchAutomodBlock, TwitchChannelAudit)
        result = [len(repo.session.exec(select(m).where(m.twitch_id == tid)).all()) for m in models]
        result.append(len(repo.session.exec(select(TwitchPoint).where(TwitchPoint.broadcaster_id == tid)).all()))
        return result

    assert counts(TWITCH_ID) == [0, 0, 0, 0, 1, 0]
    assert counts(OTHER_ID) == [1, 1, 1, 1, 1, 1]


def test_新表的_twitch_id_都是_64_位元(repo):
    big = 3_000_000_000  # 超過 int32
    repo.save_twitch_timer(TwitchTimer(twitch_id=big, message="m", interval_minutes=5))
    repo.add_twitch_automod_block(big, "command", "hi", "x", "automod")
    repo.session.add(
        TwitchChannelAudit(
            twitch_id=big,
            actor_platform="twitch",
            actor_id="1",
            actor_name="a",
            source="dashboard",
            target_kind="command",
            target_key="hi",
            action="create",
        )
    )
    repo.session.flush()
    assert len(repo.list_twitch_timers(big)) == 1
    assert len(repo.list_twitch_automod_blocks(big)) == 1
    repo.save_twitch_event_response(TwitchEventResponse(twitch_id=big, event_kind="raid", template="t"))
    assert len(repo.list_twitch_event_responses(big)) == 1
