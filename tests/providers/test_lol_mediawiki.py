"""/lol progame 使用的 LOLMediaWikiAPI：mwrogue 改為使用時才載入，路徑仍要能呼叫到它。"""

from datetime import date

from mwrogue import esports_client

from starlib.providers.game.platforms import LOLMediaWikiAPI


def test_get_date_games_calls_mwrogue_cargo_query_for_the_given_day(monkeypatch):
    queries = []

    class FakeCargo:
        def query(self, **kwargs):
            queries.append(kwargs)
            return [{"Team1": "A", "Team2": "B"}]

    class FakeClient:
        def __init__(self, wiki):
            self.wiki = wiki
            self.cargo_client = FakeCargo()

    monkeypatch.setattr(esports_client, "EsportsClient", FakeClient)

    games = LOLMediaWikiAPI().get_date_games(date(2026, 1, 2))

    assert games == [{"Team1": "A", "Team2": "B"}]
    assert "2026-01-02 00:00:00" in queries[0]["where"]
    assert "2026-01-03 00:00:00" in queries[0]["where"]
