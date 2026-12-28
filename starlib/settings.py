import logging
import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    APP_ENV: str = "development"
    # BOT_CODE 與 DB_* 缺值時由 starlib.runtime.init() 回報；import 時只讀設定，不能因此失敗
    BOT_CODE: str | None = None

    LOG_LEVEL: str | int = "INFO"
    API_WEBSITE: bool = False

    DB_HOST: str | None = None
    DB_PORT: int | None = None
    DB_USER: str | None = None
    DB_PASSWORD: str | None = None
    DB_NAME: str | None = None

    ZEROTIER_NETWORK_ID: str
    NETBIRD_API_URL: str = "https://api.netbird.io"

    TASK_REPORT: int
    FEEDBACK_CHANNEL: int
    ERROR_REPORT: int
    REPORT_CHANNEL: int
    DM_CHANNEL: int
    MENTIONED_CHANNEL: int
    MENTION_EVERYONE_CHANNEL: int
    VIP_ADMIN_CHANNEL: int

    HAPPYCAMP_GUILD: list[int] = Field(default_factory=list)
    DEBUG_GUILDS: list[int] = Field(default_factory=list)

    DEBUG_MODE: bool = True

    # 載入設定時不必填（Twitch process、腳本與測試沒有擁有者）；只有 Discord 進入點由 runtime.init() 要求非空。
    # 空的時候 py-cord 會悄悄改用 Discord 應用程式的擁有者或團隊成員，所以不能放行
    OWNER_IDS: list[int] = Field(default_factory=list)
    MAINTAINER_NAME: str | None = None
    TWITCH_WHISPER_CHANNEL_ID: int | None = None
    USER_COUNT_RECORDING: bool = False
    # 彩蛋：兩個鍵同有或同無
    EASTER_EGG_BOT_ID: int | None = None
    EASTER_EGG_FOOTER: str | None = None

    AUTH_INTERNAL_URL: str = "http://127.0.0.1:8002"
    AUTH_SERVICE_KEY: str
    # auth server 對外網址，提示使用者去註冊、連結帳號用
    AUTH_PUBLIC_URL: str = "https://auth.domalyze.net"
    IDENTITY_TTL_SECONDS: int = 3600
    # auth server 管理頁的 Twitch、Minecraft 登入方式代號（login_provider.slug）
    AUTH_TWITCH_PROVIDER: str = "twitch"
    AUTH_MINECRAFT_PROVIDER: str = "minecraft"

    CUP_SITE_URL: str | None = None
    CUP_SITE_TOKEN: str | None = None
    CUP_GUILD_ID: int | None = None

    # 跨 process 訊息（starlib.messaging）用的 Redis，含密碼的 URL；沒設定時視為連不上
    REDIS_URL: str | None = None

    # 伺服器管理後台：前端網址（登入後導回、取消授權回首頁）與 CORS／CSRF 允許的 origin（JSON 陣列）。
    # AppSettings 也被 twitch_main.py 與本機 .env 共用，所以只在 API_WEBSITE=true 時要求必填
    DASHBOARD_FRONTEND_URL: str | None = None
    DASHBOARD_ALLOWED_ORIGINS: list[str] = Field(default_factory=list)
    # 析域登入：auth server（Hydra）的 OIDC client，client 設定在 domalyze-identity 的 identity-clients.toml（xingyu-website）
    DASHBOARD_OIDC_CLIENT_ID: str | None = None
    DASHBOARD_OIDC_CLIENT_SECRET: str | None = None
    DASHBOARD_OIDC_REDIRECT_URI: str | None = None
    DASHBOARD_OIDC_ISSUER: str = "https://auth.domalyze.net"
    # auth server 投遞帳號事件（POST /security-events）用的 Bearer token；沒設定一律回 401，auth server 會持續重試
    DASHBOARD_SECURITY_EVENT_TOKEN: SecretStr | None = None

    # SENTRY_* 由 sentry_bootstrap 在載入設定前直接讀環境變數，不放在這裡

    @field_validator("CUP_GUILD_ID", mode="before")
    @classmethod
    def _optional_cup_guild(cls, value: int | str | None) -> int | str | None:
        return None if value == "" else value

    @field_validator("LOG_LEVEL")
    @classmethod
    def _require_known_log_level(cls, value: str | int) -> int | str:
        # 環境變數一律是字串，而 logging 只認大寫名稱與整數
        if isinstance(value, int) or value.isdigit():
            return int(value)
        if value.upper() not in logging.getLevelNamesMapping():
            raise ValueError(f"不認得的 log 等級 {value!r}")
        return value.upper()

    @field_validator("DASHBOARD_FRONTEND_URL")
    @classmethod
    def _strip_frontend_url_slash(cls, value: str | None) -> str | None:
        return value.rstrip("/") if value else value

    @field_validator("DASHBOARD_ALLOWED_ORIGINS")
    @classmethod
    def _strip_origins_slash(cls, value: list[str]) -> list[str]:
        # Origin header 不帶尾斜線，設定寫了尾斜線會讓 CORS 與 CSRF 比對全部失敗
        return [origin.rstrip("/") for origin in value]

    @model_validator(mode="after")
    def _require_dashboard_settings(self) -> AppSettings:
        if self.API_WEBSITE:
            missing = [
                name
                for name in (
                    "DASHBOARD_FRONTEND_URL",
                    "DASHBOARD_ALLOWED_ORIGINS",
                    "DASHBOARD_OIDC_CLIENT_ID",
                    "DASHBOARD_OIDC_CLIENT_SECRET",
                    "DASHBOARD_OIDC_REDIRECT_URI",
                )
                if not getattr(self, name)
            ]
            if missing:
                raise ValueError(f"API_WEBSITE=true 時必須設定：{', '.join(missing)}")
        return self

    @model_validator(mode="after")
    def _require_easter_egg_pair(self) -> AppSettings:
        given = {"EASTER_EGG_BOT_ID": self.EASTER_EGG_BOT_ID, "EASTER_EGG_FOOTER": self.EASTER_EGG_FOOTER}
        missing = [name for name, value in given.items() if value in (None, "")]
        if len(missing) == 1:
            raise ValueError(f"EASTER_EGG_BOT_ID 與 EASTER_EGG_FOOTER 要同時設定，缺：{missing[0]}")
        return self

    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache(maxsize=1)
def _resolve_env_file() -> Path | None:
    """Resolve .env.{APP_ENV} first, fallback to .env."""
    project_root = Path(__file__).resolve().parent.parent
    app_env = os.getenv("APP_ENV", "development").strip()

    env_file = project_root / f".env.{app_env}"
    if env_file.exists():
        return env_file

    fallback_file = project_root / ".env"
    if fallback_file.exists():
        return fallback_file

    return None


@lru_cache(maxsize=1)
def get_settings() -> AppSettings:
    """讀設定的唯一入口。任何來源解析或驗證失敗都拋 RuntimeError，訊息不含設定值。"""
    env_file = _resolve_env_file()
    kwargs: dict[str, str] = {}
    if env_file is not None:
        kwargs["_env_file"] = str(env_file)

    try:
        return AppSettings(**kwargs)
    except ValidationError as exc:
        # pydantic 的預設訊息會帶出輸入值，model validator 的錯誤更會帶出整份設定
        errors = "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}".removeprefix(": ")
            for e in exc.errors(include_url=False, include_input=False)
        )
        # 不串接原例外，否則 traceback 與 Sentry 仍看得到輸入值
        raise RuntimeError(f"Invalid environment settings: {errors}") from None
    except (ValueError, OSError) as exc:
        # SettingsError（清單欄位不是合法 JSON）與 env 檔讀不到、解不開
        raise RuntimeError(f"Invalid environment settings: {exc}") from exc


def is_production() -> bool:
    """正式環境只由 `APP_ENV=production` 決定；資料庫建表或檢查版本、之後依環境分流的行為都用這一個判斷。"""
    return get_settings().APP_ENV == "production"
