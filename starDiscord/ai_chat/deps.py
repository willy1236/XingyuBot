"""`reply_agent` 與其 tools 共用的依賴型別。

獨立成模組是為了讓 tools 不必 import `agent.py`：`agent.py` 在 import 時就收集 tools，
tool 模組先被 import 時若反過來 import `agent.py`，收集到的會是還沒定義 `TOOLS` 的半成品模組。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import discord

from starDiscord.bot import DiscordBot

if TYPE_CHECKING:
    from .proposal import ChangeItem

#: 會收到成員訊息的頻道：文字頻道、語音與舞台頻道的文字聊天、討論串（含論壇貼文）
ChatChannel = discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread


@dataclass
class ChatDeps:
    bot: DiscordBot
    guild: discord.Guild
    channel: ChatChannel
    speaker: discord.Member
    trigger: discord.Message
    #: 這次對話用到與講到的發話者稱呼，寫進對話紀錄
    addresses: set[str] = field(default_factory=set)
    #: 這輪對話提出的設定變更，經 `proposal.propose` 加入；非空時 pipeline 把提案貼在回覆上
    proposal: list[ChangeItem] = field(default_factory=list)
    #: 這輪計入整把 key 的模型請求數，含失敗的、不含 503；由 `agent.py` 的 `_ModelRequests` 累加
    model_requests: int = 0
    #: 503 重試一次回覆只有一次
    retried_unavailable: bool = False
    #: 第一次組 instructions 時的記憶開關與相處方式；重送前比對
    member_state: tuple[bool, str | None] | None = None
    #: 實際送出的主模型請求次數，含 503；寫進對話紀錄。跟配額用的 `model_requests` 分開計
    sent_requests: int = 0
    #: 這次回覆的設定版本；組出 instructions 時填入
    config_version: str | None = None
