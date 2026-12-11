from fastapi import FastAPI
from fastapi.testclient import TestClient

from starlib.database import APIType
from starlib.exceptions import FeatureNotConfiguredError
from starServer.dashboard.errors import install_error_handlers


def test_not_configured_under_dashboard_path_uses_the_same_503():
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/dashboard/x")
    def x():
        raise FeatureNotConfiguredError(APIType.Discord, 4)

    response = TestClient(app).get("/dashboard/x")

    assert response.status_code == 503
    assert response.json() == {"error": "feature_not_configured"}
