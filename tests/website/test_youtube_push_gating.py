from fastapi.testclient import TestClient

from starlib.database import APIType
from starServer import bot_website
from tests.runtime.feature_env import Missing, start, template_db  # noqa: F401  (fixture)


def test_youtube_push_delivery_answers_503_without_google_api_key_but_verification_still_works(start):
    start(Missing(APIType.Google, 1))
    web = TestClient(bot_website.app, base_url="https://testserver", raise_server_exceptions=False)

    delivery = web.post("/youtube_push", content="<feed/>")
    verification = web.get("/youtube_push", params={"hub.challenge": "x"})

    assert (delivery.status_code, delivery.json()) == (503, {"error": "feature_not_configured"})
    assert (verification.status_code, verification.text) == (200, "x")
