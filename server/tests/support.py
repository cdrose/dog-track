"""Helpers shared by the tests (this directory is on sys.path through pyproject's pytest `pythonpath`)."""
from dogtrack.settings import Settings

# The real default stays 127.0.0.1, localhost, [::1]; TestClient sends "Host: testserver".
TEST_HOSTS = Settings.allowed_hosts + ("testserver",)
# What the page sends with every request that changes something (guard.py).
API_HEADERS = {"X-Requested-With": "dogtrack-test"}


def make_settings(tmp_path, **kw) -> Settings:
    return Settings(db_path=str(tmp_path / "t.db"), allowed_hosts=TEST_HOSTS, **kw)
