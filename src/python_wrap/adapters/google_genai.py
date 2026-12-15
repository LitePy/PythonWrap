"""Guard a Google GenAI (``google-genai``) client: one retry loop, a budget, safe streams.

`guard_google_genai` wraps a ``google.genai.Client`` (or anything shaped like one) in a
proxy with the same call surface:

- ``guarded.models.generate_content(model=..., contents=...)``
- ``guarded.models.generate_content_stream(model=..., contents=...)``
- the same two calls, awaited, on ``guarded.aio.models``.

Calls go through the same layers as `guard_openai`. Usage is read from
``response.usage_metadata``; a stream is charged with its last chunk's usage. Every
other attribute (``files``, ``caches``, ``chats``, ``models.count_tokens``...) is the
original client's, unguarded. The Gemini API sends no rate-limit headers, so the limiter
runs on estimates and real usage only.

The ``google-genai`` package is never imported here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from python_wrap.adapters._sdk import CacheGuard, GuardedClient, _Endpoint, _Namespace
from python_wrap.llm import Budget, TokenRateLimiter, _maybe_await

__all__ = ["GuardedGoogleGenAI", "guard_google_genai"]


class _GenerateEndpoint(_Endpoint):
    """``models`` / ``aio.models``: ``generate_content[_stream]`` guarded, the rest passed on."""

    def __init__(self, guard: GuardedClient, path: tuple[str, ...]) -> None:
        self._guard, self._path, self._kind = guard, path, "genai"
        self._label = f"{guard.system}.{'.'.join(path)}"
        self._call = guard._compose(self._label, self._ainvoke if guard.is_async else self._invoke)
        if guard.is_async:

            async def agenerate(*args: Any, **kwargs: Any) -> Any:
                return await self._call(*args, **kwargs)

            async def astream(*args: Any, **kwargs: Any) -> Any:
                return await self._astream(args, kwargs)

            generate: Any = agenerate
            stream: Any = astream
        else:

            def sgenerate(*args: Any, **kwargs: Any) -> Any:
                return self._call(*args, **kwargs)

            def sstream(*args: Any, **kwargs: Any) -> Any:
                return self._stream(args, kwargs)

            generate, stream = sgenerate, sstream
        generate.__wrapped__ = self._call  # so doctor() sees the layers
        generate.__qualname__ = generate.__name__ = f"{self._label}.generate_content"
        stream.__qualname__ = stream.__name__ = f"{self._label}.generate_content_stream"
        self.generate_content = self.create = generate
        self.generate_content_stream = stream

    def _send(self, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> tuple[Any, Any]:
        return self._target().generate_content(*args, **kwargs), None

    async def _asend(self, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> tuple[Any, Any]:
        return await _maybe_await(self._target().generate_content(*args, **kwargs)), None

    def _open(self, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> Any:
        try:
            return self._target().generate_content_stream(*args, **kwargs)
        except BaseException as exc:
            self._guard._seed_error(exc, kwargs)
            raise

    async def _aopen(self, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> Any:
        try:
            return await _maybe_await(self._target().generate_content_stream(*args, **kwargs))
        except BaseException as exc:
            self._guard._seed_error(exc, kwargs)
            raise


class GuardedGoogleGenAI(GuardedClient):
    """The proxy `guard_google_genai` returns; see `GuardedClient` for the layers.

    Attributes:
        models: ``generate_content`` and ``generate_content_stream`` are guarded;
            ``count_tokens``... pass through.
        aio: ``aio.models`` has the same two calls, awaited; the rest passes through.
    """

    def __init__(self, client: Any, **options: Any) -> None:
        options.pop("is_async", None)  # one client has both surfaces
        super().__init__(
            client, system="google_genai", is_async=False, read_headers=False, **options
        )
        twin = GuardedClient(
            client, system="google_genai", is_async=True, read_headers=False, **options
        )
        twin._limiters, twin._limiter_lock = self._limiters, self._limiter_lock  # one window
        self.models = _GenerateEndpoint(self, ("models",))
        self.aio = _Namespace(twin, ("aio",), models=_GenerateEndpoint(twin, ("aio", "models")))

    def _primary(self) -> _Endpoint:
        return self.models


def guard_google_genai(
    client: Any,
    *,
    budget: Budget | None = None,
    limiter: TokenRateLimiter | None = None,
    policy: Callable[[Callable[..., Any]], Callable[..., Any]] | None = None,
    attempts: int = 4,
    retry: Mapping[str, Any] | None = None,
    owns_retries: bool = True,
    trace: bool | Mapping[str, Any] = False,
    cache_guard: CacheGuard | None = None,
    first_token: float | None = None,
    chunk_gap: float | None = None,
    total: float | None = None,
    limiter_key: Callable[[Mapping[str, Any]], str] | None = None,
) -> GuardedGoogleGenAI:
    """Wrap a ``google.genai.Client`` so every call is retried, budgeted and rate limited once.

    The arguments are those of `guard_openai` (there is no ``is_async``: one client has
    a sync ``models`` and an async ``aio.models``, both guarded). The ``google-genai``
    client has no ``with_options``; its own HTTP retries are configured through
    ``HttpOptions(retry_options=...)`` and are left as you set them, so build the client
    without them when python-wrap retries (``attempts``).

    Returns:
        A `GuardedGoogleGenAI`.

    Example:
        ```python
        from types import SimpleNamespace

        from python_wrap.adapters import guard_google_genai
        from python_wrap.llm import Budget


        class Models:
            def generate_content(self, **kwargs: object) -> SimpleNamespace:
                usage = SimpleNamespace(prompt_token_count=20, candidates_token_count=5)
                return SimpleNamespace(model_version="m-1", usage_metadata=usage)


        class Client:  # the shape of google.genai.Client
            models = Models()


        spend = Budget(tokens=100)
        client = guard_google_genai(Client(), budget=spend)
        client.models.generate_content(model="m-1", contents="hi")
        assert spend.spent().tokens == 25
        ```
    """
    return GuardedGoogleGenAI(
        client,
        budget=budget,
        limiter=limiter,
        limiter_key=limiter_key,
        policy=policy,
        attempts=attempts,
        retry=retry,
        owns_retries=owns_retries,
        trace=trace,
        cache_guard=cache_guard,
        first_token=first_token,
        chunk_gap=chunk_gap,
        total=total,
    )
