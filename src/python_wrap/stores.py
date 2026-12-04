"""Optional Redis cache adapter. The caller supplies a client; redis is not imported.

Provisional: may change in a minor release; target 0.5.0.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import pickle
import re
import warnings
from collections.abc import Callable, Hashable
from typing import Any

from python_wrap._backend import _NOT_GIVEN, BackendMonitor, resolve_mode
from python_wrap._runtime import stable_digest

KEY_FORMAT = "k2:"  # key encoding version: entries written by 0.4.0b1 expire unread

__all__ = ["RedisStore", "json_codec", "resolve_codec", "signed_pickle_codec"]

SIGNED_PICKLE = "signed-pickle"
"""Codec name used in ``cache_codec=("signed-pickle", ENV_NAME)``."""

IMPLICIT_PICKLE_WARNING = (
    "implicit pickle cache codec is deprecated and becomes JSON in 0.5.0; pass dumps=/loads= "
    "(for example json_codec()) or configure(cache_codec='json')"
)


class InvalidSignature(ValueError):
    """A cache entry failed authentication."""


def signed_pickle_codec(secret: bytes) -> tuple[Callable[[Any], bytes], Callable[[bytes], Any]]:
    """Authenticate pickle bytes before loading them; keep the signing key private."""
    if not isinstance(secret, bytes) or len(secret) < 16:
        raise ValueError("secret must be at least 16 bytes")

    def dumps(value: Any) -> bytes:
        payload = pickle.dumps(value)
        return hmac.digest(secret, payload, hashlib.sha256) + payload

    def loads(data: bytes) -> Any:
        signature, payload = data[:32], data[32:]
        if not hmac.compare_digest(signature, hmac.digest(secret, payload, hashlib.sha256)):
            raise InvalidSignature("cache entry signature is invalid")
        return pickle.loads(payload)  # nosec B301 - payload authenticated by the HMAC above

    return dumps, loads


def json_codec() -> tuple[Callable[[Any], bytes], Callable[[bytes], Any]]:
    """Return a JSON codec for cache entries with JSON-compatible values."""
    import json

    return lambda value: json.dumps(value, separators=(",", ":")).encode(), json.loads


def resolve_codec(value: Any) -> tuple[Callable[[Any], bytes], Callable[[bytes], Any]]:
    """Turn a configured codec into a ``(dumps, loads)`` pair.

    Accepts ``"json"`` (`json_codec`), ``("signed-pickle", ENV_NAME)`` (`signed_pickle_codec`
    with the secret read from that environment variable, at call time) or a ``(dumps, loads)``
    pair, returned unchanged.

    Raises:
        ValueError: If the environment variable is unset or its value is shorter than 16 bytes,
            or if ``value`` is an unknown codec name.
        TypeError: If ``value`` has no supported shape.
    """
    if value == "json":
        return json_codec()
    if isinstance(value, tuple) and len(value) == 2 and value[0] == SIGNED_PICKLE:
        env_name = value[1]
        if not isinstance(env_name, str) or not env_name:
            raise ValueError("signed-pickle codec needs the name of an environment variable")
        configured_secret = os.getenv(env_name)
        if configured_secret is None:
            raise ValueError(
                f"signed-pickle cache codec: environment variable {env_name} is not set"
            )
        secret = os.fsencode(configured_secret)
        if len(secret) < 16:
            raise ValueError(
                f"signed-pickle cache codec: secret in {env_name} must be at least 16 bytes"
            )
        return signed_pickle_codec(secret)
    if isinstance(value, str):
        raise ValueError(f"unknown cache codec {value!r}; use 'json' or a codec pair")
    if isinstance(value, tuple) and len(value) == 2 and all(callable(p) for p in value):
        return value
    raise TypeError(
        "cache codec must be 'json', ('signed-pickle', ENV_NAME) or a (dumps, loads) pair"
    )


class RedisStore:
    """A namespaced `CacheStore` with opaque hashed keys and configurable serialization.

    Args:
        client: A synchronous Redis-compatible client.
        prefix: A nonempty namespace unique to one cached function.
        dumps: Serializer for entries; defaults to pickle (trusted Redis data only).
        loads: Deserializer matching dumps.
        key_format: Optional function turning a cache key into a stable external key.
        on_backend_error: ``"allow"`` (a miss; writes are dropped), ``"raise"`` or ``"local"``
            (same as ``"allow"`` for a cache). Defaults to ``configure(backend_errors=)``, then
            ``"allow"``. Every error emits ``backend.error``.
        fail_open: Deprecated alias (removed in 0.6.0): ``True`` is ``"allow"``, ``False``
            is ``"raise"``. Ignored when ``on_backend_error`` is given.

    `size()` is unknown (None); `cache_info()` never scans Redis. `clear()` scans only
    this namespace, escaping glob metacharacters, and deletes in bounded batches.
    `memoize` on an ``async def`` function calls CacheStore methods synchronously, so
    every Redis round trip would block the event loop. For async code use
    ``amemoize(store=ThreadedStore(RedisStore(...)))`` (round trips in worker threads)
    or `python_wrap.async_cache.AsyncRedisStore` with a ``redis.asyncio`` client.
    """

    def __init__(
        self,
        client: Any,
        prefix: str,
        *,
        dumps: Callable[[Any], bytes] | None = None,
        loads: Callable[[bytes], Any] | None = None,
        key_format: Callable[[Hashable], str] | None = None,
        on_backend_error: str | None = None,
        fail_open: Any = _NOT_GIVEN,
        retry_backend_after: float = 1.0,
        version: int | None = None,
    ) -> None:
        if not prefix:
            raise ValueError("RedisStore needs a nonempty per-function prefix")
        if version is not None and (
            isinstance(version, bool) or not isinstance(version, int) or version < 1
        ):
            raise ValueError("version must be a positive integer")
        if dumps is None and loads is None:
            from python_wrap.config import get_config

            codec = get_config().get("cache_codec")
            if codec is None:
                warnings.warn(IMPLICIT_PICKLE_WARNING, FutureWarning, stacklevel=2)
                codec = (pickle.dumps, pickle.loads)
            dumps, loads = resolve_codec(codec)
        self.client, self.prefix = client, prefix + (f"v{version}:" if version else "")
        self.dumps, self.loads = dumps or pickle.dumps, loads or pickle.loads
        # Plain pickle on a shared store lets anyone who can write the namespace run code
        # in every reader; doctor reports it (PW026).
        self.implicit_pickle = self.dumps is pickle.dumps
        mode = resolve_mode(on_backend_error, fail_open, type(self).__name__, "allow")
        mode = "allow" if mode == "local" else mode  # a miss is already the local answer
        self.key_format, self.on_backend_error = key_format, mode
        self.fail_open = mode != "raise"  # derived; idempotency and web read it
        self._monitor = BackendMonitor("cache", prefix, mode, retry_backend_after)

    def _key(self, key: Hashable) -> str:
        if self.key_format:
            return self.prefix + self.key_format(key)
        return self.prefix + KEY_FORMAT + stable_digest(key)

    def _run(self, action: Callable[[], Any], default: Any = None) -> Any:
        return self._monitor.call("cache", action, lambda: default)

    def get(self, key: Hashable, /) -> Any:
        """Return a decoded entry, or None on a miss."""

        # Key building and codec work stay outside the backend monitor: a bad key or
        # a value that cannot be encoded is a caller error, not a store outage.
        name = self._key(key)
        value = self._run(lambda: self.client.get(name))
        if value is None:
            return None
        from python_wrap import _core

        try:
            return self.loads(value)
        except InvalidSignature:
            _core.emit("cache.rejected", self.prefix, reason="signature")
        except Exception:
            _core.emit("cache.rejected", self.prefix, reason="decode")
        return None

    def set(self, key: Hashable, entry: Any, ttl: float | None, /) -> None:
        """Store an entry with millisecond TTL precision."""
        if ttl is not None and ttl <= 0:
            self.delete(key)
            return
        name = self._key(key)
        payload = self.dumps(entry)
        options = {} if ttl is None else {"px": max(1, math.ceil(ttl * 1000))}
        self._run(lambda: self.client.set(name, payload, **options))

    def delete(self, key: Hashable, /) -> bool:
        """Delete one entry; report whether it existed."""
        name = self._key(key)
        return bool(self._run(lambda: self.client.delete(name), False))

    def clear(self) -> None:
        """Delete this namespace, in batches, using UNLINK where supported."""

        def clear() -> None:
            pattern = re.sub(r"([\\*?\[\]])", r"\\\1", self.prefix) + "*"
            batch = []
            delete = getattr(self.client, "unlink", None) or self.client.delete
            for key in self.client.scan_iter(match=pattern, count=200):
                batch.append(key)
                if len(batch) == 200:
                    delete(*batch)
                    batch.clear()
            if batch:
                delete(*batch)

        self._run(clear)

    def size(self) -> None:
        """Return None: an exact distributed entry count is intentionally not scanned."""
        return None

    def __len__(self) -> int:
        """Return zero for compatibility; use size() for the unknown-size contract."""
        return 0
