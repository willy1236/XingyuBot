"""非必須外部憑證的對照表：哪組憑證開啟哪些功能。

啟動時的關閉清單、`runtime.is_configured` 與 README 的對照表都從這裡整理。
必須元件（Discord bot token、Twitch bot 應用程式）不在這裡，缺少時進入點直接結束。
Notion、Virustotal、Tavily、TRN 目前沒有功能使用，有呼叫端時再加。
只 import `.enums`：`client.py` 與 `runtime.py` 都會用到，不能反過來依賴它們。
"""

from dataclasses import dataclass

from .enums import APIType

__all__ = ["CREDENTIAL_MAP", "REQUIRED_FIELDS", "CredentialEntry"]

#: 讀取方法 -> 必要欄位；欄位是空字串視同未設定。`hub_secret` 是可選欄位，不列
REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "get_access_token": ("access_token",),
    "get_identifier_secret": ("client_id", "client_secret"),
    "get_oauth_client": ("client_id", "client_secret"),
    "get_websub_config": ("callback_uri",),
}


@dataclass(frozen=True)
class CredentialEntry:
    api_type: APIType
    seq: int
    #: 要能讀到的讀取方法；全部讀得到才算設定
    readers: tuple[str, ...]
    name: str
    #: 缺少時關閉的功能（指令類別、排程、AI 工具、web 端點）
    features: str
    #: Twitch bot 啟動時要列出的，只有 `tw_api` 用到的那組
    twitch_bot: bool = False


def _token(api_type: APIType, name: str, features: str, seq: int = 1) -> CredentialEntry:
    return CredentialEntry(api_type, seq, ("get_access_token",), name, features)


CREDENTIAL_MAP: tuple[CredentialEntry, ...] = (
    _token(APIType.CWA, "CWA", "天氣與地震指令、地震／天氣／天氣警特報／預報排程"),
    CredentialEntry(APIType.Osu, 1, ("get_identifier_secret",), "Osu", "Osu 指令"),
    _token(APIType.ApexStatue, "Apex", "Apex 指令、Apex 地圖輪替排程"),
    _token(APIType.Steam, "Steam", "Steam 指令"),
    _token(APIType.Riot, "Riot", "Riot 指令"),
    _token(APIType.ZeroTier, "ZeroTier", "ZeroTier 指令"),
    _token(APIType.NetBird, "NetBird", "NetBird 指令"),
    _token(APIType.MCSMANAGER, "MCSManager", "Minecraft 面板與伺服器指令、Minecraft AI 工具"),
    _token(APIType.MCSS, "MCSS", "MCSS 伺服器管理"),
    CredentialEntry(
        APIType.Twitch,
        1,
        ("get_identifier_secret",),
        "Twitch API",
        "Twitch 指令、Twitch 通知排程、社群通知 AI 工具的 Twitch 選項",
        twitch_bot=True,
    ),
    _token(
        APIType.Google,
        "Google API",
        "YouTube 指令、YouTube 通知排程、社群通知 AI 工具的 YouTube 選項、web 端點 /youtube_push 的推播處理",
    ),
    CredentialEntry(
        APIType.Google,
        4,
        ("get_websub_config",),
        "Google WebSub",
        "YouTube 推播訂閱排程、web 端點 /youtube_push",
    ),
    _token(APIType.Google, "Google AI（LINE）", "web 端點 /callback/linebot", seq=5),
    _token(APIType.Google, "Google AI（對話）", "Discord AI 對話、AI 話題分析排程", seq=6),
    CredentialEntry(
        APIType.Google, 2, ("get_oauth_client",), "Google Drive OAuth（個人）", "Google Drive 指令與個人雲端硬碟後台"
    ),
    CredentialEntry(
        APIType.Google,
        3,
        ("get_oauth_client",),
        "Google Drive OAuth（重新授權）",
        "Google Drive 指令與個人雲端硬碟後台",
    ),
    _token(APIType.Twitter, "Twitter API", "Twitter API client"),
    _token(APIType.Rettiwt, "Rettiwt", "Twitter 指令與通知排程"),
    CredentialEntry(
        APIType.Line,
        1,
        ("get_access_token", "get_identifier_secret"),
        "LINE",
        "web 端點 /callback/linebot",
    ),
    CredentialEntry(APIType.DocAccount, 1, ("get_identifier_secret",), "DocAccount", "web 文件端點"),
    CredentialEntry(APIType.Discord, 4, ("get_oauth_client",), "Discord OAuth", "web 後台 Discord 登入"),
    CredentialEntry(APIType.Twitch, 3, ("get_oauth_client",), "Twitch OAuth", "web 後台 Twitch 登入與實況主授權"),
)
