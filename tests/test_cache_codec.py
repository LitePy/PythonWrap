"""Cache codec selection: the configured shortcuts, the visible implicit-pickle warning."""

from __future__ import annotations

import pickle
import warnings

import pytest

from python_wrap import configure
from python_wrap.async_cache import AsyncRedisStore
from python_wrap.config import reset_config
from python_wrap.stores import RedisStore, json_codec, resolve_codec

SECRET_ENV = "PW_TEST_CACHE_SECRET_041"


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    def get(self, name):
        return self.data.get(name)

    def set(self, name, payload, **options):
        self.data[name] = payload
        return True

    def delete(self, *names):
        return sum(self.data.pop(name, None) is not None for name in names)

    def scan_iter(self, match=None, count=None):
        return iter(list(self.data))


@pytest.fixture(autouse=True)
def clean_config():
    reset_config()
    yield
    reset_config()


def test_cache_codec_json_shortcut():
    configure(cache_codec="json")
    store = RedisStore(FakeRedis(), "j:")
    store.set("k", {"a": [1, 2]}, None)
    assert store.get("k") == {"a": [1, 2]}
    assert store.implicit_pickle is False
    assert store.dumps is not pickle.dumps


def test_cache_codec_signed_pickle_reads_env(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, "x" * 16)
    configure(cache_codec=("signed-pickle", SECRET_ENV))
    client = FakeRedis()
    store = RedisStore(client, "s:")
    store.set("k", ("value", 3), None)
    assert store.get("k") == ("value", 3)
    assert store.implicit_pickle is False
    # the entry is authenticated: a forged payload is rejected, not unpickled
    name = next(iter(client.data))
    client.data[name] = b"\x00" * 32 + pickle.dumps(("evil",))
    assert store.get("k") is None


def test_signed_pickle_missing_secret_raises(monkeypatch):
    monkeypatch.delenv(SECRET_ENV, raising=False)
    with pytest.raises(ValueError, match=SECRET_ENV):
        resolve_codec(("signed-pickle", SECRET_ENV))
    configure(cache_codec=("signed-pickle", SECRET_ENV))
    with pytest.raises(ValueError, match=SECRET_ENV):
        RedisStore(FakeRedis(), "m:")


def test_short_secret_rejected(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, "short")
    with pytest.raises(ValueError, match="16 bytes"):
        resolve_codec(("signed-pickle", SECRET_ENV))


def test_resolve_codec_passes_pairs_and_json_through():
    pair = json_codec()
    assert resolve_codec(pair) == pair
    assert resolve_codec("json")[0](["x"]) == b'["x"]'
    with pytest.raises(ValueError, match="unknown cache codec"):
        resolve_codec("yaml")


def test_configure_rejects_unknown_codec_values():
    with pytest.raises(TypeError, match="cache_codec"):
        configure(cache_codec="yaml")
    with pytest.raises(TypeError, match="cache_codec"):
        configure(cache_codec=("signed-pickle", ""))
    with pytest.raises(TypeError, match="cache_codec"):
        configure(cache_codec=("signed-pickle", 5))


@pytest.mark.parametrize("store_type", [RedisStore, AsyncRedisStore])
def test_shared_cache_defaults_to_json(store_type):
    store = store_type(FakeRedis(), "json:")
    assert store.dumps([1, 2]) == b"[1,2]"
    assert store.loads(b"[1,2]") == [1, 2]
    assert not store.implicit_pickle


def test_json_stores_refuse_exception_caching():
    from python_wrap import amemoize, memoize
    from python_wrap.async_cache import ThreadedStore

    store = RedisStore(FakeRedis(), "json:")
    for decorator, backend in (
        (memoize, store),
        (amemoize, AsyncRedisStore(FakeRedis(), "json-async:")),
        (amemoize, ThreadedStore(store)),
    ):
        with pytest.raises(TypeError, match="serialize exceptions"):
            decorator(store=backend, cache_exceptions=LookupError)


def test_explicit_codec_does_not_warn():
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        RedisStore(FakeRedis(), "e:", dumps=json_codec()[0], loads=json_codec()[1])
    assert not [w for w in record if issubclass(w.category, FutureWarning)]
