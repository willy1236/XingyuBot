# twitch_oauth.py
import logging

from starlib.database import PlatformType
from starlib.providers.social.models import TwitchUser

from .oauth_lib import OAuth2Base

log = logging.getLogger(__name__)


class TwitchOAuth(OAuth2Base):
    auth_url = "https://id.twitch.tv/oauth2/authorize"
    token_url = "https://id.twitch.tv/oauth2/token"  # noqa: S105  公開的 token 端點網址
    api_url = "https://api.twitch.tv/helix"
    platform_type = PlatformType.Twitch

    async def get_me(self) -> TwitchUser:
        data = await self.api_get("/users")
        return TwitchUser(**data["data"][0])
