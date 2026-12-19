import pytest
from app.core.config import settings
from app.utilities import redis


@pytest.fixture(scope="session", autouse=True)
def setup_database() -> None:
    """Overrides the suite-wide fixture: these tests never touch Postgres."""


@pytest.mark.parametrize(
    ("environment", "override", "expected"),
    [
        ("production", None, ""),
        ("prod", None, ""),
        ("development", None, "development"),
        ("Staging ", None, "staging"),
        ("production", "blue", "blue"),
        ("development", "", ""),
        ("development", " dev: ", "dev"),
    ],
)
def test_redis_key_namespace(monkeypatch, environment, override, expected):
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    monkeypatch.setattr(settings, "REDIS_KEY_PREFIX", override)
    assert settings.redis_key_namespace == expected


def test_ns_prefixes_keys(monkeypatch):
    monkeypatch.setattr(redis, "_KEY_NAMESPACE", "development")
    assert redis.namespaced_key("places_analytics:1:overview:all") == "development:places_analytics:1:overview:all"


def test_ns_without_namespace_keeps_key(monkeypatch):
    monkeypatch.setattr(redis, "_KEY_NAMESPACE", "")
    assert redis.namespaced_key("places_analytics:1:overview:all") == "places_analytics:1:overview:all"


class _RecordingRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, key, value, ex=None):
        self.values[key] = value
        return True

    async def get(self, key):
        return self.values.get(key)


@pytest.mark.asyncio
async def test_environments_sharing_a_redis_do_not_read_each_others_cache(monkeypatch):
    shared = _RecordingRedis()
    monkeypatch.setattr(redis, "r", shared)
    monkeypatch.setattr(redis, "_KEY_NAMESPACE", "")
    assert await redis.store_cached("places_analytics", 1, "overview", "all", {"places": 16})
    monkeypatch.setattr(redis, "_KEY_NAMESPACE", "development")
    assert await redis.get_cached("places_analytics", 1, "overview", "all") is None
    assert await redis.store_cached("places_analytics", 1, "overview", "all", {"places": 1})
    assert await redis.get_cached("places_analytics", 1, "overview", "all") == {"places": 1}
    assert set(shared.values) == {"places_analytics:1:overview:all", "development:places_analytics:1:overview:all"}
