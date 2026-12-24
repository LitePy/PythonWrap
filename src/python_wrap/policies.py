"""Named, inspectable resilience policies loaded from mappings, JSON env vars or sources.

Mappings may refer to objects by name: ``"on": ["builtins.ConnectionError"]``,
``"retry_if": "db_transient"`` and ``"backend": "@default"``. Names resolve only
through explicit registries (`PolicyRegistry.register_exception`,
`register_predicate`, `register_backend`); builtin exception names and the predicates
in `python_wrap.predicates` are registered already. No dotted path is ever imported.
"""

from __future__ import annotations

import builtins
import json
import math
import os
import random
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast

from python_wrap import _core, _fork
from python_wrap.policy import Policy, policy

__all__ = [
    "EnvSource",
    "FileSource",
    "PolicyRegistry",
    "PolicySource",
    "RedisSource",
    "Watch",
    "policies",
    "resilient",
]
F = TypeVar("F", bound=Callable[..., Any])

_EXCEPTION_KEYS = frozenset({"on", "exclude"})
_PREDICATE_KEYS = frozenset({"retry_if", "retry_if_result"})


class PolicySource(Protocol):
    """Where `PolicyRegistry.watch` reads a whole mapping of named policies from."""

    def read(self) -> Mapping[str, Mapping[str, Any]]: ...


class EnvSource:
    """``PW_POLICY_<NAME>={JSON}`` environment variables (re-read on every poll)."""

    def __init__(self, prefix: str = "PW_POLICY_") -> None:
        self.prefix = prefix

    def read(self) -> dict[str, Any]:
        return {
            key[len(self.prefix) :]: json.loads(value)
            for key, value in os.environ.items()
            if key.startswith(self.prefix)
        }


class FileSource:
    """A JSON file holding ``{"name": {settings}, ...}``."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)

    def read(self) -> Any:
        return json.loads(self.path.read_text(encoding="utf-8"))


class RedisSource:
    """One Redis string key holding the JSON mapping, shared by every replica."""

    def __init__(self, client: Any, key: str = "python-wrap:policies") -> None:
        self.client, self.key = client, key

    def read(self) -> Any:
        raw = self.client.get(self.key)
        if raw is None:
            return {}
        return json.loads(raw.decode() if isinstance(raw, bytes) else raw)


class _DocSource:
    """Parse a stored JSON (else TOML) document; a missing document is an empty mapping."""

    def __init__(self, fetch: Callable[[], Any]) -> None:
        self.fetch = fetch

    def read(self) -> Any:
        raw = self.fetch()
        if raw is None:
            return {}
        text = raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)
        try:
            return json.loads(text)
        except ValueError:
            return _load_toml_module().loads(text)


def _sql_scalar(engine: Any, query: str) -> Any:
    if hasattr(engine, "cursor"):  # DB-API connection
        cur = engine.cursor()
        try:
            cur.execute(query)
            row = cur.fetchone()
        finally:
            cur.close()
        return None if row is None else row[0]
    if hasattr(engine, "connect"):  # SQLAlchemy engine
        with engine.connect() as conn:
            row = conn.execute(_sa_text(query)).fetchone()
    else:  # SQLAlchemy connection
        row = engine.execute(_sa_text(query)).fetchone()
    return None if row is None else row[0]


def _sa_text(query: str) -> Any:
    try:
        from sqlalchemy import text
    except ImportError:  # duck-typed engines accept plain strings
        return query
    return text(query)


class Watch:
    """A running `PolicyRegistry.watch`; ``stop()`` ends it.

    The poll thread is not inherited by a forked child. The child starts its own on
    first policy resolution (`ensure_running`); `alive` reports False until then.
    """

    def __init__(
        self,
        registry: PolicyRegistry,
        source: PolicySource,
        interval: float,
        *,
        strict: bool = True,
        jitter: float = 0,
        on_error: Callable[[Exception], None] | None = None,
    ):
        self.registry, self.source, self.interval = registry, source, interval
        self.jitter = jitter
        self.on_error = on_error
        self._last_error: tuple[type[Exception], str] | None = None
        self._stop = threading.Event()
        self._last: str | None = None
        self._last_ok: float | None = None
        self._pid = os.getpid()
        self._thread: threading.Thread | None = None
        if strict:
            self._read_and_apply()
        else:
            self.poll()
        self._start()

    def _start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, args=(self._stop,), daemon=True, name="python-wrap-policies"
        )
        self._thread.start()

    @property
    def alive(self) -> bool:
        """True when this process has a running poll thread for this watch."""
        thread = self._thread
        return thread is not None and self._pid == os.getpid() and thread.is_alive()

    @property
    def pid(self) -> int:
        """The process that owns the current poll thread."""
        return self._pid

    @property
    def seconds_since_poll(self) -> float | None:
        """Seconds since the last successful read of the source, None before one."""
        if self._last_ok is None:
            return None
        return time.monotonic() - self._last_ok

    def ensure_running(self) -> None:
        """Start a fresh poll thread when called from a process that did not create it."""
        if os.getpid() == self._pid or self._stop.is_set():
            return
        self._stop = threading.Event()
        self._last = None
        self._pid = os.getpid()
        self._start()

    def _read_and_apply(self) -> bool:
        mapping = self.source.read()
        text = json.dumps(mapping, sort_keys=True, default=repr)
        changed = text != self._last
        if changed:
            self.registry.load_from_mapping(mapping)
            self._last = text
        self._last_ok = time.monotonic()
        self._last_error = None
        return changed

    def poll(self) -> bool:
        """Read the source once; apply it if it changed. True when a change was applied."""
        try:
            return self._read_and_apply()
        except Exception as exc:
            kind = type(exc).__name__
            message = "Policy source read or validation failed"
            _core.emit("config.rejected", "policies", error=kind, message=message)
            if self.on_error is not None:
                try:
                    self.on_error(exc)
                except Exception:  # a broken callback must not kill the poll thread
                    _core.get_logger(None).warning("policy on_error callback failed")
            error = (type(exc), str(exc))
            if error != self._last_error:
                _core.get_logger(None).warning("%s (%s)", message, kind)
                self._last_error = error
            return False

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(
            self.interval * (1 + random.uniform(-self.jitter, self.jitter))  # nosec B311
        ):
            self.poll()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and self._pid == os.getpid():
            thread.join(timeout=self.interval + 1)


class PolicyRegistry:
    """A registry whose decorator resolves the named policy at each call.

    Configuration updates are atomic: each in-flight call retains its resolved stack.
    Each registered configuration compiles one shared policy, so named breaker,
    bulkhead and limiter state is shared across its decorated functions. A replacement
    starts a new policy generation.
    """

    def __init__(self) -> None:
        self._lock = _fork.ForkSafeRLock()
        self._settings: dict[str, dict[str, Any]] = {}
        self._versions: dict[str, int] = {}
        self._compiled: dict[str, Policy] = {}
        self._watches: list[Watch] = []
        self._watch_pid = os.getpid()
        self._exceptions: dict[str, type[BaseException]] = {
            f"builtins.{name}": value
            for name, value in vars(builtins).items()
            if isinstance(value, type) and issubclass(value, BaseException)
        }
        from python_wrap import predicates

        self._predicates: dict[str, Callable[..., Any]] = {
            name: getattr(predicates, name)
            for name in predicates.__all__
            if name.endswith("_transient")
        }
        self._backends: dict[str, Any] = {}

    # -- names a mapping may refer to ------------------------------------------------
    def register_exception(self, name: str, exception: type[BaseException]) -> None:
        """Allow ``name`` (e.g. ``"requests.exceptions.Timeout"``) in ``on``/``exclude``."""
        if not (isinstance(exception, type) and issubclass(exception, BaseException)):
            raise TypeError("register_exception needs an exception class")
        self._exceptions[name] = exception

    def register_predicate(self, name: str, predicate: Callable[..., Any]) -> None:
        """Allow ``name`` as a ``retry_if``/``retry_if_result`` value."""
        if not callable(predicate):
            raise TypeError("register_predicate needs a callable")
        self._predicates[name] = predicate

    def register_backend(self, name: str, backend: Any) -> None:
        """Allow ``"@name"`` wherever a mapping needs a backend object."""
        self._backends[name] = backend

    def _resolve(self, key: str | None, value: Any) -> Any:
        """Turn names in a JSON-shaped mapping into the registered objects."""
        if isinstance(value, Mapping):
            return {k: self._resolve(k, v) for k, v in value.items()}
        if key in _EXCEPTION_KEYS and isinstance(value, (str, list, tuple)):
            names = [value] if isinstance(value, str) else list(value)
            found = []
            for name in names:
                if not isinstance(name, str):
                    found.append(name)
                elif name in self._exceptions:
                    found.append(self._exceptions[name])
                else:
                    raise ValueError(f"unknown exception name {name!r}; register_exception it")
            return tuple(found)
        if key in _PREDICATE_KEYS and isinstance(value, str):
            if value not in self._predicates:
                raise ValueError(f"unknown predicate {value!r}; register_predicate it")
            return self._predicates[value]
        if isinstance(value, str) and value.startswith("@"):
            if value[1:] not in self._backends:
                raise ValueError(f"unknown backend {value!r}; register_backend it")
            return self._backends[value[1:]]
        if isinstance(value, list):
            return [self._resolve(None, item) for item in value]
        return value

    def _restart_watches(self) -> None:
        """Let each watch restart its poll thread in a forked child (once per child)."""
        self._watch_pid = os.getpid()
        for watch in list(self._watches):
            watch.ensure_running()

    def watch(
        self,
        source: PolicySource,
        interval: float = 30,
        *,
        strict: bool = True,
        jitter: float = 0,
        on_error: Callable[[Exception], None] | None = None,
    ) -> Watch:
        """Poll ``source`` every ``interval`` seconds and apply each changed mapping.

        A whole mapping is validated before it is applied; a bad one keeps the current
        policies and emits ``config.rejected``. Each applied policy emits
        ``config.changed``. Runtime state carries over when a policy keeps its name: an
        open in-process breaker stays open under the new thresholds (shared breakers
        keep their state in the backend anyway).

        Startup raises if the first poll fails. Pass ``strict=False`` to keep polling
        after a failed initial load.
        """
        if interval <= 0:
            raise ValueError("interval must be positive")
        if not 0 <= jitter < 1:
            raise ValueError("jitter must be in [0, 1)")
        watch = Watch(self, source, interval, strict=strict, jitter=jitter, on_error=on_error)
        self._watches.append(watch)
        return watch

    def watch_redis(
        self,
        redis_client: Any,
        key: str,
        *,
        interval: float = 5.0,
        jitter: float = 0.0,
        strict: bool = True,
        on_error: Callable[[Exception], None] | None = None,
    ) -> Watch:
        """`watch` a JSON or TOML policy document stored in one Redis string key."""
        return self.watch(
            _DocSource(lambda: redis_client.get(key)),
            interval,
            strict=strict,
            jitter=jitter,
            on_error=on_error,
        )

    def watch_sql(
        self,
        engine: Any,
        query: str,
        *,
        interval: float = 5.0,
        jitter: float = 0.0,
        strict: bool = True,
        on_error: Callable[[Exception], None] | None = None,
    ) -> Watch:
        """`watch` a JSON/TOML document read from column one of row one of ``query``.

        ``engine`` is a SQLAlchemy engine/connection (``connect()``/``execute``) or a DB-API
        connection (``cursor()``). The query is trusted application code, never user input.
        """
        return self.watch(
            _DocSource(lambda: _sql_scalar(engine, query)),
            interval,
            strict=strict,
            jitter=jitter,
            on_error=on_error,
        )

    def register(self, name: str, **settings: Any) -> None:
        """Atomically replace one named policy after validating its full configuration."""
        self.load_from_mapping({name: settings})

    def load_from_mapping(self, mapping: Mapping[str, Mapping[str, Any]]) -> None:
        """Validate an entire mapping before atomically applying it.

        Configuration containers are copied without copying live clients or callbacks.
        Named breaker/limiter/bulkhead instances are shared across decorated functions.
        """

        def snapshot(value: Any) -> Any:
            if isinstance(value, Mapping):
                return {key: snapshot(item) for key, item in value.items()}
            if isinstance(value, list):
                return [snapshot(item) for item in value]
            if isinstance(value, tuple):
                return tuple(snapshot(item) for item in value)
            return value

        staged: dict[str, dict[str, Any]] = {}
        compiled: dict[str, Policy] = {}
        for name, settings in mapping.items():
            if not isinstance(name, str) or not name or not isinstance(settings, Mapping):
                raise ValueError("policies need nonempty names and mapping configurations")
            staged[name] = snapshot(settings)
            compiled[name] = self._compile(name, staged[name])
        changed = []
        with self._lock:
            for name, settings in staged.items():
                if self._settings.get(name) == settings and name in self._compiled:
                    continue  # unchanged: keep the generation and its live state
                old = self._compiled.get(name)
                if old is not None:
                    _carry_state(old, compiled[name])
                self._settings[name] = settings
                self._compiled[name] = compiled[name]
                self._versions[name] = self._versions.get(name, 0) + 1
                changed.append((name, self._versions[name]))
            if changed and self is policies and not _health_registered:
                _register_health()
        for name, generation in changed:
            _core.emit("config.changed", name, generation=generation)

    def load_from_toml(
        self,
        path: str | Path,
        *,
        section: Sequence[str] = ("tool", "python-wrap", "policies"),
        strict: bool = True,
    ) -> dict[str, Policy]:
        """Load named policies from a TOML file (e.g. ``pyproject.toml`` or ``policies.toml``).

        Navigates ``section`` (use ``section=()`` for a top-level policies table). When
        the section is absent, raises ``KeyError`` if ``strict=True`` or returns ``{}``
        if ``strict=False``.
        """
        toml_mod = _load_toml_module()
        with Path(path).open("rb") as fh:
            data: Any = toml_mod.load(fh)
        current: Any = data
        for key in section:
            if not isinstance(current, Mapping) or key not in current:
                if strict:
                    dotted = ".".join(section)
                    raise KeyError(f"TOML section {dotted!r} not found in {path}")
                return {}
            current = current[key]
        if not isinstance(current, Mapping):
            dotted = ".".join(section)
            raise ValueError(f"TOML section {dotted!r} must be a mapping")
        self.load_from_mapping(current)
        with self._lock:
            return {name: self._compiled[name] for name in current}

    def load_from_env(
        self,
        prefix: str = "PW_",
        environ: Mapping[str, str] | None = None,
        *,
        base: Mapping[str, Any] | None = None,
    ) -> dict[str, Policy]:
        """Load named policies from prefixed environment variables using ``__`` nesting.

        For example, ``PW_PAYMENTS__RETRY__MAX_ATTEMPTS=5`` maps to
        ``{"payments": {"retry": {"max_attempts": 5}}}``. Policy names, layer names,
        and option keys are lowercased. When ``base`` is provided, environment
        overrides are deep-merged on top of ``base``.
        """
        if not isinstance(prefix, str) or not prefix:
            raise ValueError("prefix must be a non-empty string")
        source = os.environ if environ is None else environ
        parsed_entries: list[tuple[list[str], str, Any]] = []
        for key, raw_value in source.items():
            if not key.startswith(prefix):
                continue
            remainder = key[len(prefix) :]
            parts = [part.lower() for part in remainder.split("__")]
            if not remainder or any(not part for part in parts):
                raise ValueError(f"invalid policy environment variable {key!r}")
            parsed_entries.append((parts, key, _coerce_env_value(raw_value)))
        parsed_entries.sort(key=lambda item: (len(item[0]), item[1]))

        env_mapping: dict[str, Any] = {}
        for parts, key, value in parsed_entries:
            cursor: dict[str, Any] = env_mapping
            for part in parts[:-1]:
                existing = cursor.get(part)
                if existing is None:
                    nxt: dict[str, Any] = {}
                    cursor[part] = nxt
                    cursor = nxt
                elif isinstance(existing, dict):
                    cursor = existing
                else:
                    raise ValueError(f"conflicting policy environment variables for {key!r}")
            leaf = parts[-1]
            existing_leaf = cursor.get(leaf)
            if isinstance(existing_leaf, dict) and isinstance(value, dict):
                cursor[leaf] = _deep_merge(existing_leaf, value)
            elif leaf in cursor and isinstance(existing_leaf, dict) != isinstance(value, dict):
                raise ValueError(f"conflicting policy environment variables for {key!r}")
            else:
                cursor[leaf] = value

        mapping: dict[str, Any] = (
            _deep_merge(base, env_mapping) if base is not None else env_mapping
        )
        self.load_from_mapping(mapping)
        with self._lock:
            return {name: self._compiled[name] for name in mapping}

    def describe(self, name: str | None = None) -> dict[str, Any]:
        """Return effective layer names and settings; do not include object reprs/secrets."""
        with self._lock:
            selected = self._settings if name is None else {name: self._settings[name]}
            return {
                key: {
                    "order": self._compiled[key].order,
                    "roles": tuple(value),
                    "generation": self._versions[key],
                }
                for key, value in selected.items()
            }

    def _compile(self, name: str, settings: Mapping[str, Any]) -> Policy:
        from python_wrap.bulkhead import Bulkhead
        from python_wrap.caching import memoize
        from python_wrap.circuit import CircuitBreaker
        from python_wrap.concurrency import RateLimiter, timeout
        from python_wrap.quotas import shared_rate_limit
        from python_wrap.retry import fallback, retry
        from python_wrap.shared import resolve_shared

        sb = resolve_shared(None)
        settings = self._resolve(None, settings)
        allowed = {"timeout", "retry", "breaker", "limiter", "bulkhead", "fallback", "cache"}
        unknown = set(settings) - allowed
        if unknown:
            raise ValueError(f"unknown policy roles: {sorted(unknown)}")
        roles: dict[str, Any] = {}
        for role, value in settings.items():
            if value is None:
                continue
            options = dict(value) if isinstance(value, Mapping) else value
            if role == "timeout":
                roles[role] = timeout(**options) if isinstance(options, dict) else timeout(options)
            elif role == "retry":
                roles[role] = retry(**options)
            elif role == "breaker":
                options.setdefault("name", name)
                if sb is not None and "backend" not in options and sb.breaker() is not None:
                    options["backend"] = sb.breaker()
                roles[role] = CircuitBreaker(**options)
            elif role == "limiter":
                if "backend" in options:
                    backend = options.pop("backend")
                    roles[role] = shared_rate_limit(backend, **options)
                else:
                    if "rate" in options:
                        options["calls"] = options.pop("rate")
                    if "per" in options:
                        options["period"] = options.pop("per")
                    window = (
                        None
                        if sb is None or "calls" not in options
                        else sb.rate_window(
                            options.get("name", name), options["calls"], options.get("period", 1.0)
                        )
                    )
                    roles[role] = RateLimiter(**options, backend=window)
            elif role == "bulkhead":
                options.setdefault("name", name)
                if sb is not None and "backend" not in options:
                    options["backend"] = sb.lease_backend()
                roles[role] = Bulkhead(**options)
            elif role == "cache":
                roles[role] = memoize(**options)
            else:
                roles[role] = (
                    fallback(**options) if isinstance(options, dict) else fallback(options)
                )
        return policy(name=name, **roles)

    def resilient(self, name: str) -> Callable[[F], F]:
        """Decorate with a named policy, resolving configuration at call time."""
        import functools

        from python_wrap import _core

        def decorate(func: F) -> F:
            version = -1
            compiled: Any = None
            lock = _fork.ForkSafeLock()

            def resolve() -> Any:
                nonlocal version, compiled
                if self._watch_pid != os.getpid():
                    self._restart_watches()
                with self._lock:
                    if name not in self._settings:
                        raise KeyError(f"policy {name!r} is not registered")
                    current = self._versions[name]
                    selected = self._compiled[name]
                with lock:
                    if current != version:
                        compiled = selected(func)
                        version = current
                    return compiled

            if _core.is_async(func):

                @functools.wraps(func)
                async def aw(*args: Any, **kw: Any) -> Any:
                    return await resolve()(*args, **kw)

                return cast(F, aw)

            @functools.wraps(func)
            def sw(*args: Any, **kw: Any) -> Any:
                return resolve()(*args, **kw)

            return cast(F, sw)

        return decorate


def _load_toml_module() -> Any:
    """Import stdlib ``tomllib`` (3.11+) or fallback ``tomli`` (3.10)."""
    if sys.version_info >= (3, 11):
        import tomllib

        return tomllib
    try:
        import tomli  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Loading TOML policies on Python 3.10 requires 'tomli' (pip install tomli)"
        ) from exc
    return tomli


def _coerce_env_value(raw: str) -> Any:
    """Coerce an environment variable string into bool, None, int, float, JSON, or str."""
    stripped = raw.strip()
    if not stripped:
        return raw
    lower = stripped.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in ("null", "none"):
        return None
    if stripped.startswith(("[", "{")):
        return json.loads(stripped)
    try:
        return int(stripped)
    except ValueError:
        pass
    try:
        number = float(stripped)
    except ValueError:
        return raw
    return number if math.isfinite(number) else raw


def _deep_copy_mapping(mapping: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: _deep_copy_mapping(val) if isinstance(val, Mapping) else val
        for key, val in mapping.items()
    }


def _deep_merge(base: Mapping[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    merged = _deep_copy_mapping(base)
    for key, value in overrides.items():
        existing = merged.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            merged[key] = _deep_merge(existing, value)
        elif isinstance(value, Mapping):
            merged[key] = _deep_copy_mapping(value)
        else:
            merged[key] = value
    return merged


def _carry_state(old: Policy, new: Policy) -> None:
    """Keep an in-process breaker's state across a reload of the same policy name."""
    from python_wrap.circuit import CircuitBreaker

    before = old._roles.get("breaker", ())
    after = new._roles.get("breaker", ())
    if (
        before
        and after
        and isinstance(before[0], CircuitBreaker)
        and isinstance(after[0], CircuitBreaker)
    ):
        after[0]._adopt(before[0])


policies = PolicyRegistry()
resilient = policies.resilient
_health_registered = False


def _health_report() -> dict[str, Any]:
    watches = [
        {
            "alive": watch.alive,
            "pid": watch.pid,
            "interval": watch.interval,
            "seconds_since_poll": watch.seconds_since_poll,
        }
        for watch in list(policies._watches)
    ]
    return {"healthy": True, "generations": dict(policies._versions), "watches": watches}


def _register_health() -> None:
    """Report policy generations and watches in `python_wrap.health.health.report()`."""
    global _health_registered
    from python_wrap.health import health

    _health_registered = True
    health.register_check("policies", _health_report)
