from starlib.providers.general.others import McsManagerAPI


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


def test_daemon_id_comes_from_visible_auth_instances(monkeypatch):
    api = McsManagerAPI.__new__(McsManagerAPI)
    api.apikey = "test-key"
    api._daemon_id = None
    requests = []

    def fake_get(endpoint, params):
        requests.append((endpoint, params))
        return FakeResponse(
            {
                "data": {
                    "instances": [
                        {"instanceUuid": "instance-a", "daemonId": "daemon-1"},
                        {"instanceUuid": "instance-b", "daemonId": "daemon-1"},
                    ]
                }
            }
        )

    monkeypatch.setattr(api, "get", fake_get)

    assert api.daemon_id == "daemon-1"
    assert api.daemon_id == "daemon-1"
    assert requests == [("auth", {"apikey": "test-key"})]


def _auth_api(monkeypatch, advanced: list[dict], plain: list[dict]):
    api = McsManagerAPI.__new__(McsManagerAPI)
    api.apikey = "test-key"
    requests = []

    def fake_get(endpoint, params):
        requests.append((endpoint, params))
        instances = advanced if params.get("advanced") == "true" else plain
        return FakeResponse({"data": {"instances": instances}})

    monkeypatch.setattr(api, "get", fake_get)
    return api, requests


def test_get_servers_uses_advanced_auth_instances(monkeypatch):
    api, requests = _auth_api(
        monkeypatch,
        advanced=[{"instanceUuid": "instance-a", "daemonId": "daemon-1", "nickname": "Server A", "status": 0}],
        plain=[{"instanceUuid": "instance-a", "daemonId": "daemon-1"}],
    )

    servers = api.get_servers()

    assert [(server.server_id, server.daemon_id, server.name) for server in servers] == [
        ("instance-a", "daemon-1", "Server A")
    ]
    assert requests == [
        ("auth", {"apikey": "test-key", "advanced": "true"}),
        ("auth", {"apikey": "test-key"}),
    ]


def test_get_servers_lists_instances_skipped_by_slow_daemon_as_placeholders(monkeypatch):
    """advanced 清單會略過節點沒回應的實例；用不問節點的清單補成佔位項目，不讓它看起來像不存在。"""
    from starlib.database import McsmInstanceStatus
    from starlib.providers.general.models import MCSM_PLACEHOLDER_NAME

    api, _ = _auth_api(
        monkeypatch,
        advanced=[{"instanceUuid": "instance-a", "daemonId": "daemon-1", "nickname": "Server A", "status": 3}],
        plain=[
            {"instanceUuid": "instance-a", "daemonId": "daemon-1"},
            {"instanceUuid": "instance-b", "daemonId": "daemon-1"},
        ],
    )

    servers = api.get_servers()

    assert [(s.server_id, s.name, s.status) for s in servers] == [
        ("instance-a", "Server A", McsmInstanceStatus.Running),
        ("instance-b", MCSM_PLACEHOLDER_NAME, McsmInstanceStatus.Busy),
    ]
