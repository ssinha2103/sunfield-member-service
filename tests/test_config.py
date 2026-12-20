import pytest

from sunfield.api import create_app


@pytest.mark.parametrize("url", [None, "", "sqlite:///state/local.db"])
def test_service_requires_postgres_when_guard_enabled(monkeypatch, url):
    monkeypatch.setenv("REQUIRE_POSTGRES", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="PostgreSQL DATABASE_URL required"):
        create_app(url)


@pytest.mark.parametrize(
    "config", ["{}", '{"a":"x","b":"x"}', '{"a":"x","a":"y"}', "bad"]
)
def test_bad_auth_config_fails_closed(monkeypatch, config):
    monkeypatch.setenv("TENANT_TOKENS", config)
    with pytest.raises(ValueError, match="Invalid TENANT_TOKENS"):
        create_app("sqlite://")
