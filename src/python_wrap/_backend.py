"""One failure rule for every shared backend: ``on_backend_error``.

``"raise"`` propagates the store error, ``"local"`` falls back to the in-process
implementation and ``"allow"`` admits the call and skips accounting. After an error the
store is skipped for ``retry_backend_after`` seconds so a dead store does not add its
connect timeout to every call. Emits ``backend.error`` and ``backend.recovered`` and
reports ``degraded`` through `python_wrap.health.health` while a fallback is active.
"""

from __future__ import annotations

import time
import warnings
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from python_wrap import _core, _fork

__all__ = ["BACKEND_ERROR_MODES", "BackendMonitor"]

T = TypeVar("T")
BACKEND_ERROR_MODES = ("raise", "local", "allow")


_NOT_GIVEN: Any = object()
"""Sentinel for an argument that was not passed (so ``None`` stays a valid value)."""

_project_default: str | None = None
"""Mirror of ``configure(backend_errors=)``; kept in step by `python_wrap.config`."""


def _set_default(value: str | None) -> None:
    """Called by `python_wrap.config` whenever the configuration changes."""
    global _project_default
    _project_default = value


def default_mode() -> str:
    """The mode used when a backend was built with no explicit mode."""
    return _project_default or "raise"


def resolve_mode(on_backend_error: str | None, fail_open: Any, owner: str, default: str) -> str:
    """Resolve a backend's mode: explicit argument, deprecated ``fail_open``, project default.

    ``default`` applies when neither is given and nothing is configured. ``fail_open`` is
    deprecated (removed in 0.6.0): ``True`` maps to ``allow``, ``False`` to ``raise``, and
    it is ignored when ``on_backend_error`` is given (but still warns).
    Call it directly from the constructor so the warning points at the caller.
    """
    if fail_open is not _NOT_GIVEN:
        warnings.warn(
            f"{owner}(fail_open=) is deprecated and is removed in 0.6.0; "
            "pass on_backend_error='allow' or on_backend_error='raise' instead",
            DeprecationWarning,
            stacklevel=3,
        )
    if on_backend_error is not None:
        if on_backend_error not in BACKEND_ERROR_MODES:
            raise ValueError(f"on_backend_error must be one of {BACKEND_ERROR_MODES}")
        return on_backend_error
    if fail_open is not _NOT_GIVEN:
        return "allow" if fail_open else "raise"
    return _project_default or default


class BackendMonitor:
    """Tracks one shared backend's health and applies its ``on_backend_error`` mode."""

    def __init__(
        self,
        kind: str,
        name: str,
        on_backend_error: str | None = None,
        retry_backend_after: float = 1.0,
        *,
        register: bool = True,
    ) -> None:
        if on_backend_error is not None and on_backend_error not in BACKEND_ERROR_MODES:
            raise ValueError(f"on_backend_error must be one of {BACKEND_ERROR_MODES}")
        if retry_backend_after < 0:
            raise ValueError("retry_backend_after must be >= 0")
        if on_backend_error is None and _project_default is None:
            warnings.warn(
                "the shared backend error default changes from 'raise' to 'local' in 0.5.0; "
                "pass on_backend_error= or configure(backend_errors=...) to pick a mode",
                FutureWarning,
                stacklevel=1,
            )
        self.kind, self.name = kind, name
        self._mode = on_backend_error
        self.retry_backend_after = retry_backend_after
        self._until = 0.0
        self._logged_until = 0.0
        self._down = False
        self._lock = _fork.ForkSafeLock()
        _fork.register(self)
        if register:
            from python_wrap.health import health

            health.register(f"backend:{kind}:{name}", self)

    def _reset_after_fork(self) -> None:
        self._until, self._logged_until, self._down = 0.0, 0.0, False

    @property
    def mode(self) -> str:
        return self._mode or default_mode()

    @property
    def degraded(self) -> bool:
        return self._down

    def _skipping(self) -> bool:
        return self.mode != "raise" and time.monotonic() < self._until

    def failed(self, exc: BaseException, operation: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._down = True
            self._until = now + self.retry_backend_after
            # A dead store fails every call; one warning per interval is enough.
            log = now >= self._logged_until
            if log:
                self._logged_until = now + max(self.retry_backend_after, 1.0)
        if log:
            _core.get_logger(None).warning(
                "%s backend %r: %s failed (%s); on_backend_error=%s",
                self.kind,
                self.name,
                operation,
                type(exc).__name__,
                self.mode,
            )
        _core.emit(
            "backend.error",
            self.name,
            backend=self.kind,
            operation=operation,
            error=type(exc).__name__,
        )

    def succeeded(self) -> None:
        if self._down:
            with self._lock:
                recovered, self._down = self._down, False
            if recovered:
                _core.emit("backend.recovered", self.name, backend=self.kind)

    def call(self, operation: str, fn: Callable[[], T], fallback: Callable[[], T]) -> T:
        """Run ``fn``; on a store error apply the mode (``fallback`` serves local/allow)."""
        if self._skipping():
            return fallback()
        try:
            result = fn()
        except Exception as exc:
            self.failed(exc, operation)
            if self.mode == "raise":
                raise
            return fallback()
        self.succeeded()
        return result

    async def acall(
        self, operation: str, fn: Callable[[], Awaitable[T]], fallback: Callable[[], Any]
    ) -> T:
        """`call` for awaitable store operations; ``fallback`` may be sync or async."""
        import inspect

        async def fall() -> Any:
            value = fallback()
            return await value if inspect.isawaitable(value) else value

        if self._skipping():
            return await fall()  # type: ignore[no-any-return]
        try:
            result = await fn()
        except Exception as exc:
            self.failed(exc, operation)
            if self.mode == "raise":
                raise
            return await fall()  # type: ignore[no-any-return]
        self.succeeded()
        return result
