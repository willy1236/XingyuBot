"""`.env.example` 照抄就能載入：範例檔不能讓設定驗證失敗。"""

from pathlib import Path

from dotenv import dotenv_values

from starlib.settings import AppSettings

ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def test_env_example_loads_into_app_settings(monkeypatch):
    for key in dotenv_values(ENV_EXAMPLE):
        monkeypatch.delenv(key, raising=False)

    settings = AppSettings(_env_file=ENV_EXAMPLE)

    assert settings.TWITCH_WHISPER_CHANNEL_ID is None
    assert settings.EASTER_EGG_BOT_ID is None
