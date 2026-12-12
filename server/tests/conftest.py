import pytest
from fastapi.testclient import TestClient

from dogtrack import nodeadmin, notify
from dogtrack.app import create_app
from support import API_HEADERS, make_settings


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Nothing in the tests may reach a real ntfy server or node; a test that needs them patches in a fake."""
    def ntfy(*_):
        raise RuntimeError("network disabled in tests")

    def node(*_, **__):
        raise OSError("network disabled in tests")
    monkeypatch.setattr(notify, "_post", ntfy)
    monkeypatch.setattr(nodeadmin, "_request", node)


@pytest.fixture()
def client(tmp_path):
    """The full API with a fresh database and no MQTT, sending the page's headers."""
    app = create_app(make_settings(tmp_path), start_mqtt=False)
    with TestClient(app, headers=API_HEADERS) as c:
        yield c
