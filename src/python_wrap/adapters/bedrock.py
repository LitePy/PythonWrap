"""Guard an AWS Bedrock Runtime client: one retry loop, a budget, a token limit, safe streams.

`guard_bedrock` wraps ``boto3.client("bedrock-runtime")`` (or anything shaped like it) in a
proxy with the same call surface:

- ``guarded.converse(modelId=..., messages=...)``;
- ``guarded.converse_stream(modelId=..., messages=...)``: the response's ``"stream"`` is
  wrapped with `stream_timeout` (``first_token`` / ``chunk_gap`` / ``total``) and the final
  ``metadata.usage`` event is charged to the `Budget` and the limiter.

Calls go through the same layers as `guard_openai`. Throttling, timeouts and
service-unavailable errors from botocore (``ThrottlingException``,
``ModelTimeoutException``, ``ServiceUnavailableException``...) are retried; every other
attribute (``invoke_model``, ``list_foundation_models``...) is the client's, unguarded.
botocore retries on its own: build the client with
``Config(retries={"max_attempts": 0})`` when python-wrap retries (``attempts``).

Neither ``boto3`` nor ``botocore`` is imported here.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from python_wrap.adapters._sdk import CacheGuard, GuardedClient, _Admission, _Endpoint
from python_wrap.llm import Budget, TokenRateLimiter, llm_retry, stream_timeout

__all__ = ["GuardedBedrock", "guard_bedrock"]

#: botocore error code -> the HTTP status `llm_transient` understands.
_CODE_STATUS = {
    "ThrottlingException": 429,
    "TooManyRequestsException": 429,
    "ModelNotReadyException": 429,
    "ServiceQuotaExceededException": 429,
    "ModelTimeoutException": 408,
    "ServiceUnavailableException": 503,
    "InternalServerException": 500,
}


def _annotate(exc: BaseException) -> None:
    """Give a botocore ``ClientError`` the ``status_code`` the retry classifier reads."""
    if getattr(exc, "status_code", None) is not None:
        return
    response = getattr(exc, "response", None)
    if not isinstance(response, Mapping):
        return
    error, meta = response.get("Error"), response.get("ResponseMetadata")
    code = error.get("Code") if isinstance(error, Mapping) else None
    status = _CODE_STATUS.get(code) if isinstance(code, str) else None
    if status is None and isinstance(meta, Mapping):
        found = meta.get("HTTPStatusCode")
        status = found if isinstance(found, int) and found >= 400 else None
    if status is not None:
        with contextlib.suppress(Exception):  # one that refuses attributes stays as it is
            exc.status_code = status  # type: ignore[attr-defined]


class _BedrockStream:
    """The ``response["stream"]`` iterator: time limits, and usage charged when it ends."""

    def __init__(
        self,
        source: Any,
        guard: GuardedClient,
        admission: _Admission,
        kwargs: Mapping[str, Any],
    ) -> None:
        self._source = source
        limits = {k: v for k, v in guard._limits.items() if v is not None}
        self._events: Iterator[Any] = iter(stream_timeout(source, **limits) if limits else source)
        self._guard, self._admission, self._kwargs = guard, admission, kwargs
        self._usage: Any = None
        self._seen = False
        self._done = False

    def __iter__(self) -> Iterator[Any]:
        return self

    def __next__(self) -> Any:
        try:
            event = next(self._events)
        except StopIteration:
            self._finish(None)
            raise
        except BaseException as exc:
            _annotate(exc)
            self._finish(exc)
            raise
        self._seen = True
        if isinstance(event, Mapping) and isinstance(event.get("metadata"), Mapping):
            self._usage = event["metadata"].get("usage")
        return event

    def _finish(self, error: BaseException | None) -> None:
        if self._done:
            return
        self._done = True
        guard = self._guard
        if self._usage is not None:
            model = self._kwargs.get("modelId")
            guard._account(self._admission, {"usage": self._usage, "model": model}, self._kwargs)
        elif not self._seen:  # nothing was produced: refund the reservation
            guard._release(self._admission, error)
        # output without reported usage: the estimate stands

    def close(self) -> None:
        self._finish(None)
        close = getattr(self._source, "close", None)
        if callable(close):
            close()

    def __enter__(self) -> _BedrockStream:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._source, name)


class _Converse(_Endpoint):
    """The client itself: ``converse`` and ``converse_stream`` guarded, the rest passed on."""

    def __init__(self, guard: GuardedClient) -> None:
        self._guard, self._path, self._kind = guard, (), "bedrock"
        self._label = "bedrock.converse"
        self._call = guard._compose(self._label, self._invoke)

        def converse(*args: Any, **kwargs: Any) -> Any:
            return self._call(*args, **kwargs)

        def converse_stream(*args: Any, **kwargs: Any) -> Any:
            return self._converse_stream(args, kwargs)

        converse.__wrapped__ = self._call  # type: ignore[attr-defined]  # so doctor() sees layers
        converse.__qualname__ = converse.__name__ = self._label
        converse_stream.__qualname__ = converse_stream.__name__ = "bedrock.converse_stream"
        self.create = self.converse = converse
        self.converse_stream = converse_stream
        self._opener = self._build_opener()

    def _send(self, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> tuple[Any, Any]:
        try:
            response = self._target().converse(*args, **kwargs)
        except BaseException as exc:
            _annotate(exc)
            raise
        if isinstance(response, dict) and "model" not in response and kwargs.get("modelId"):
            response["model"] = kwargs["modelId"]  # so a USD budget can price the call
        return response, None

    def _build_opener(self) -> Callable[..., Any]:
        guard = self._guard

        def bedrock_converse_stream(**kwargs: Any) -> Any:
            try:
                return self._target().converse_stream(**kwargs)
            except BaseException as exc:
                _annotate(exc)
                raise

        opener: Callable[..., Any] = bedrock_converse_stream
        if guard.policy is not None:
            opener = guard.policy(opener)
        if guard.owns_retries and guard.attempts > 1:
            opener = llm_retry(
                max_attempts=guard.attempts,
                owns_retries=True,
                client=guard.client,
                **guard._retry_options,
            )(opener)
        return opener

    def _converse_stream(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        guard = self._guard
        admission = guard._admit(args, kwargs, self._label)
        try:
            response = self._opener(*args, **kwargs)
        except BaseException as exc:
            guard._release(admission, exc)
            raise
        if not isinstance(response, Mapping) or response.get("stream") is None:
            return response
        return {**response, "stream": _BedrockStream(response["stream"], guard, admission, kwargs)}


class GuardedBedrock(GuardedClient):
    """The proxy `guard_bedrock` returns; see `GuardedClient` for the layers.

    Attributes:
        converse: Guarded ``converse``.
        converse_stream: Guarded ``converse_stream``; its ``"stream"`` is a time-limited,
            accounted iterator.
    """

    def __init__(self, client: Any, **options: Any) -> None:
        options.pop("is_async", None)  # boto3 clients are synchronous
        super().__init__(client, system="bedrock", is_async=False, read_headers=False, **options)
        self._endpoint = _Converse(self)
        self.converse = self._endpoint.converse
        self.converse_stream = self._endpoint.converse_stream

    def _primary(self) -> _Endpoint:
        return self._endpoint


def guard_bedrock(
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
) -> GuardedBedrock:
    """Wrap a ``bedrock-runtime`` client so every call is retried, budgeted and rate limited once.

    The arguments are those of `guard_openai` (there is no ``is_async``: boto3 clients are
    synchronous). Usage is read from the response's ``usage`` (``inputTokens`` /
    ``outputTokens``); a stream is charged with its ``metadata`` event.

    Returns:
        A `GuardedBedrock`.

    Example:
        ```python
        from python_wrap.adapters import guard_bedrock
        from python_wrap.llm import Budget


        class Client:  # the shape of boto3.client("bedrock-runtime")
            def converse(self, **kwargs: object) -> dict:
                return {"output": {}, "usage": {"inputTokens": 20, "outputTokens": 5}}


        spend = Budget(tokens=100)
        client = guard_bedrock(Client(), budget=spend)
        client.converse(modelId="m-1", messages=[])
        assert spend.spent().tokens == 25
        ```
    """
    return GuardedBedrock(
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
