"""Guard a LangChain chat model: one retry owner, one budget, one token limit, safe streams.

LangChain models retry by themselves (``max_retries``, ``with_retry``) on top of the
provider SDK, so a python-wrap retry around them multiplies attempts and ignores the
`RetryBudget`. `guard_chat_model` rebuilds the model with ``max_retries=0`` and runs
``invoke``/``ainvoke`` through the same layers as `guard_openai`: tracing (optional), the
`Budget` (charged once with the final ``usage_metadata``), python-wrap's retry loop, your
per-attempt ``policy`` and the `TokenRateLimiter` (lowered to the provider's
rate-limit headers when ``response_metadata["headers"]`` carries them).
``stream``/``astream`` return a `ResumableStream`: reopened only before any output.

`PythonWrapCallback` emits the ``genai.llm_call`` event and can optionally account for
usage on code paths where the model cannot be wrapped.

LangChain is imported lazily when constructing a guard.
"""

from __future__ import annotations

import contextvars
import functools
import importlib
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from python_wrap import _core, _fork
from python_wrap.adapters._sdk import GuardedClient, ResumableStream
from python_wrap.llm import (
    Budget,
    TokenRateLimiter,
    _langchain_message,
    estimate_tokens,
    read_usage,
)

__all__ = [
    "GuardedChatModel",
    "GuardedEmbeddings",
    "PythonWrapCallback",
    "guard_chat_model",
    "guard_embeddings",
    "without_retries",
]

_guard_active: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "python_wrap_langchain_guard_active", default=False
)


def without_retries(model: Any) -> Any:
    """A copy of a LangChain chat model (or a binding around one) that never retries.

    The model is rebuilt from the fields you set plus ``max_retries=0``, so the
    provider client inside it is created again without its own retries. A
    ``with_retry()`` wrapper is refused: unwrap it and let python-wrap retry.

    Raises:
        ValueError: For a ``RunnableRetry`` (``model.with_retry(...)``).
        TypeError: If a retrying model cannot be rebuilt.
    """
    if (getattr(model, "max_attempt_number", 0) or 0) > 1:
        raise ValueError("unwrap .with_retry(): python-wrap owns the retries")
    bound = getattr(model, "bound", None)
    if bound is not None and hasattr(model, "model_copy"):  # bind_tools() and friends
        return model.model_copy(update={"bound": without_retries(bound)})
    if getattr(model, "max_retries", 0) == 0:
        return model
    fields = {name: getattr(model, name) for name in getattr(model, "model_fields_set", ())}
    # Some provider validators add their SDK clients to model_fields_set. Reusing those
    # clients would keep the old retry settings. Keep the underlying HTTP transports.
    if any(
        cls.__module__.split(".")[0] in {"langchain_openai", "langchain_anthropic"}
        for cls in type(model).__mro__
    ):
        for name in ("client", "async_client", "root_client", "root_async_client"):
            fields.pop(name, None)
    try:
        return type(model)(**{**fields, "max_retries": 0})
    except Exception as exc:
        raise TypeError(
            f"cannot rebuild {type(model).__name__} with max_retries=0; "
            "construct it with max_retries=0 yourself"
        ) from exc


class _NoSdk:
    """Stands in for an SDK client: the model's own retries were removed already."""

    max_retries = 0


def _text(value: Any) -> str:
    """The prompt text of a LangChain input, for the token estimate."""
    if isinstance(value, str):
        return value
    to_string = getattr(value, "to_string", None)  # a PromptValue
    if callable(to_string):
        return str(to_string())
    if isinstance(value, (list, tuple)):
        return "\n".join(_text(getattr(item, "content", item)) for item in value)
    if isinstance(value, Mapping):
        return _text(value.get("content", ""))
    return str(value)


def _stream_config(config: Any) -> dict[str, Any]:
    settings = dict(config or {})
    settings["metadata"] = {
        **(settings.get("metadata") or {}),
        "python_wrap_langchain_guarded": True,
    }
    return settings


def _headers(result: Any) -> Any:
    meta = getattr(_langchain_message(result), "response_metadata", None)
    return meta.get("headers") if isinstance(meta, Mapping) else None


@dataclass(frozen=True)
class _EstimatedChatReply:
    value: Any
    usage: dict[str, int]


class GuardedChatModel:
    """The wrapper `guard_chat_model` returns.

    Invocation, streaming, and bindings retain the same guard settings.

    Attributes:
        raw: The model you passed.
        model: The copy calls go through (``max_retries=0``).
    """

    def __init__(
        self, model: Any, *, _shared: GuardedChatModel | None = None, **options: Any
    ) -> None:
        self.raw = model
        self.model = without_retries(model) if _shared is None else model
        if _shared is None:
            self._sync = GuardedClient(_NoSdk(), system="langchain", is_async=False, **options)
            self._async = GuardedClient(_NoSdk(), system="langchain", is_async=True, **options)
        else:
            self._sync, self._async = _shared._sync, _shared._async
        self._invoke = self._sync._compose("langchain.invoke", self._attempt)
        self._ainvoke = self._async._compose("langchain.ainvoke", self._aattempt)

    def bind(self, **kwargs: Any) -> GuardedChatModel:
        return type(self)(self.model.bind(**kwargs), _shared=self)

    def bind_tools(self, *args: Any, **kwargs: Any) -> GuardedChatModel:
        return type(self)(self.model.bind_tools(*args, **kwargs), _shared=self)

    def with_config(self, *args: Any, **kwargs: Any) -> GuardedChatModel:
        return type(self)(self.model.with_config(*args, **kwargs), _shared=self)

    def with_structured_output(self, *args: Any, **kwargs: Any) -> GuardedChatModel:
        return type(self)(self.model.with_structured_output(*args, **kwargs), _shared=self)

    def with_fallbacks(self, fallbacks: Any, **kwargs: Any) -> GuardedChatModel:
        guarded = [without_retries(getattr(model, "model", model)) for model in fallbacks]
        return type(self)(self.model.with_fallbacks(guarded, **kwargs), _shared=self)

    def with_retry(self, *args: Any, **kwargs: Any) -> Any:
        raise ValueError("python-wrap owns the retries")

    def _chargeable_reply(self, result: Any, request: dict[str, str]) -> Any:
        budget = self._sync.budget
        if budget is None or budget.usage is not None or read_usage(result) is not None:
            return result
        return _EstimatedChatReply(result, {"input_tokens": estimate_tokens(**request)})

    def _attempt(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        request = {"input": _text(input)}
        cost = self._sync._reserve((), request, "langchain.invoke")
        token = _guard_active.set(True)
        try:
            result = self.model.invoke(input, config, **kwargs)
        except BaseException as exc:
            self._sync._failed(cost, exc, request)
            raise
        finally:
            _guard_active.reset(token)
        self._sync._settled(cost, result, _headers(result), request)
        return self._chargeable_reply(result, request)

    async def _aattempt(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        request = {"input": _text(input)}
        cost = await self._async._areserve((), request, "langchain.ainvoke")
        token = _guard_active.set(True)
        try:
            result = await self.model.ainvoke(input, config, **kwargs)
        except BaseException as exc:
            self._async._failed(cost, exc, request)
            raise
        finally:
            _guard_active.reset(token)
        self._async._settled(cost, result, _headers(result), request)
        return self._chargeable_reply(result, request)

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        result = self._invoke(input, config, **kwargs)
        return result.value if isinstance(result, _EstimatedChatReply) else result

    async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        result = await self._ainvoke(input, config, **kwargs)
        return result.value if isinstance(result, _EstimatedChatReply) else result

    def stream(self, input: Any, config: Any = None, **kwargs: Any) -> ResumableStream[Any]:
        """Chunks of the model's stream; reopened on a transient error before output."""
        request = {"input": _text(input)}
        admission = self._sync._admit((input,), request, "langchain.stream")
        return self._sync._resumable(
            "langchain.stream",
            lambda: self.model.stream(input, _stream_config(config), **kwargs),
            admission,
            request,
        )

    async def astream(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        """Async `stream`: iterate the result with ``async for``."""
        request = {"input": _text(input)}
        admission = await self._async._aadmit((input,), request, "langchain.astream")
        stream = self._async._resumable(
            "langchain.astream",
            lambda: self.model.astream(input, _stream_config(config), **kwargs),
            admission,
            request,
        )
        async for chunk in stream:
            yield chunk

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        value = getattr(self.model, name)
        if callable(value):
            raise AttributeError(f"{name} is not a guarded operation; use invoke, batch or stream")
        return value

    def __repr__(self) -> str:
        return f"GuardedChatModel({type(self.raw).__name__}, attempts={self._sync.attempts})"


@functools.lru_cache(maxsize=1)
def _runnable_class() -> type[GuardedChatModel]:
    try:
        runnable = importlib.import_module("langchain_core.runnables").Runnable
    except ModuleNotFoundError as exc:
        if exc.name != "langchain_core":
            raise
        return GuardedChatModel

    class _GuardedRunnable(GuardedChatModel, runnable):  # type: ignore[misc, valid-type]
        pass

    return _GuardedRunnable


def guard_chat_model(
    model: Any,
    *,
    budget: Budget | None = None,
    limiter: TokenRateLimiter | None = None,
    policy: Callable[[Callable[..., Any]], Callable[..., Any]] | None = None,
    attempts: int = 4,
    retry: Mapping[str, Any] | None = None,
    trace: bool | Mapping[str, Any] = False,
    first_token: float | None = None,
    chunk_gap: float | None = None,
    total: float | None = None,
) -> GuardedChatModel:
    """Wrap a LangChain chat model so each call is retried, budgeted and limited once.

    Args:
        model: A LangChain chat model (``ChatOpenAI``, ``ChatAnthropic``...) or a binding
            around one (``model.bind_tools(...)``).
        budget: Checked before each call, charged once with the final ``usage_metadata``.
        limiter: Reserves an estimate per attempt and settles with the real usage.
        policy: A per-attempt decorator (a timeout, a breaker); no retry in it.
        attempts: Total attempts per call (python-wrap's `llm_retry`).
        retry: Extra `llm_retry` options (``delay``, ``max_delay``, ``retry_if``...).
        trace: Wrap calls in `traced_llm` (True, or its options).
        first_token: Seconds to wait for a stream's first chunk.
        chunk_gap: Longest pause between stream chunks.
        total: Longest whole stream.

    Returns:
        A `GuardedChatModel`.

    Example:
        ```python
        from python_wrap.adapters.langchain import guard_chat_model


        class FakeModel:  # stands in for ChatOpenAI(...)
            max_retries = 0

            def invoke(self, input, config=None):
                return {"content": "hi", "usage": {"input_tokens": 3, "output_tokens": 1}}


        assert guard_chat_model(FakeModel()).invoke("hello")["content"] == "hi"
        ```
    """
    return _runnable_class()(
        model,
        budget=budget,
        limiter=limiter,
        policy=policy,
        attempts=attempts,
        retry=retry,
        trace=trace,
        first_token=first_token,
        chunk_gap=chunk_gap,
        total=total,
    )


class GuardedEmbeddings:
    """Apply retry, budget and token limits to a LangChain embeddings model."""

    def __init__(self, model: Any, **options: Any) -> None:
        self.raw = model
        self.model = without_retries(model)
        self._sync = GuardedClient(_NoSdk(), system="langchain", is_async=False, **options)
        self._async = GuardedClient(_NoSdk(), system="langchain", is_async=True, **options)
        self._embed = self._sync._compose("langchain.embed", self._attempt)
        self._aembed = self._async._compose("langchain.aembed", self._aattempt)

    @staticmethod
    def _response(value: Any, tokens: int) -> dict[str, Any]:
        return {"value": value, "usage": {"input_tokens": tokens, "output_tokens": 0}}

    def _attempt(self, text: Any, method: str, **kwargs: Any) -> Any:
        request = {"input": text}
        reserved = self._sync._reserve((), request, "langchain.embed")
        try:
            value = getattr(self.model, method)(text, **kwargs)
        except BaseException as exc:
            self._sync._failed(reserved, exc, request)
            raise
        tokens = (
            reserved if self._sync._limiting(request) is not None else estimate_tokens(**request)
        )
        return self._response(value, tokens)

    async def _aattempt(self, text: Any, method: str, **kwargs: Any) -> Any:
        request = {"input": text}
        reserved = await self._async._areserve((), request, "langchain.aembed")
        limiter = self._async._limiting(request)
        try:
            value = await getattr(self.model, method)(text, **kwargs)
        except BaseException:
            if limiter is not None:
                await limiter._asettle(reserved, 0)
            raise
        tokens = reserved if limiter is not None else estimate_tokens(**request)
        return self._response(value, tokens)

    def embed_documents(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        result: list[list[float]] = self._embed(texts, "embed_documents", **kwargs)["value"]
        return result

    def embed_query(self, text: str, **kwargs: Any) -> list[float]:
        result: list[float] = self._embed(text, "embed_query", **kwargs)["value"]
        return result

    async def aembed_documents(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        result: list[list[float]] = (await self._aembed(texts, "aembed_documents", **kwargs))[
            "value"
        ]
        return result

    async def aembed_query(self, text: str, **kwargs: Any) -> list[float]:
        result: list[float] = (await self._aembed(text, "aembed_query", **kwargs))["value"]
        return result


def guard_embeddings(
    model: Any,
    *,
    budget: Budget | None = None,
    limiter: TokenRateLimiter | None = None,
    policy: Callable[[Callable[..., Any]], Callable[..., Any]] | None = None,
    attempts: int = 4,
    retry: Mapping[str, Any] | None = None,
) -> GuardedEmbeddings:
    """Guard embedding calls and charge estimated input tokens."""
    return GuardedEmbeddings(
        model, budget=budget, limiter=limiter, policy=policy, attempts=attempts, retry=retry
    )


class PythonWrapCallback:
    """A LangChain callback handler that observes calls and emits ``genai.llm_call``.

    Use it where a model cannot be wrapped (inside a chain built elsewhere):
    ``model.invoke(prompt, config={"callbacks": [PythonWrapCallback()]})``. It records
    tokens, latency, model and errors. Pass a budget or limiter to account for usage
    on unguarded calls. It captures no content.
    Duck-typed: LangChain need not be importable when it is created.
    """

    # Attributes LangChain's callback manager reads on every handler.
    ignore_llm = ignore_chat_model = ignore_retry = False
    ignore_chain = ignore_agent = ignore_retriever = ignore_custom_event = True
    raise_error = False
    run_inline = True

    def __init__(
        self,
        name: str = "langchain",
        *,
        budget: Budget | None = None,
        limiter: TokenRateLimiter | None = None,
    ) -> None:
        self.name, self.budget, self.limiter = name, budget, limiter
        self._started: dict[Any, tuple[float, float, bool]] = {}
        self._lock = _fork.ForkSafeLock()

    def _start(self, run_id: Any, metadata: Any) -> None:
        guarded = _guard_active.get() or bool((metadata or {}).get("python_wrap_langchain_guarded"))
        with self._lock:
            self._started[run_id] = (time.monotonic(), time.time(), guarded)
            if len(self._started) > 10_000:
                del self._started[next(iter(self._started))]

    def on_llm_start(self, serialized: Any, prompts: Any, *, run_id: Any = None, **_: Any) -> None:
        self._start(run_id, _.get("metadata"))

    def on_chat_model_start(
        self, serialized: Any, messages: Any, *, run_id: Any = None, **_: Any
    ) -> None:
        self._start(run_id, _.get("metadata"))

    def _emit(self, run_id: Any, status: str, **fields: Any) -> None:
        with self._lock:
            began, wall, _ = self._started.pop(run_id, (time.monotonic(), time.time(), False))
        _core.emit(
            "genai.llm_call",
            self.name,
            kind="llm",
            run_id=str(run_id or uuid.uuid4()),
            step=None,
            tool=None,
            system="langchain",
            cost=None,
            latency=time.monotonic() - began,
            started=wall,
            status=status,
            attempts=None,
            **{"model": None, "input_tokens": None, "output_tokens": None, "error_type": None}
            | fields,
        )

    def on_llm_end(self, response: Any, *, run_id: Any = None, **_: Any) -> None:
        output = getattr(response, "llm_output", None) or {}
        usage = read_usage({"usage": output.get("token_usage") or output.get("usage")})
        if usage is None:  # chat models put usage_metadata on the message
            for batch in getattr(response, "generations", None) or ():
                for generation in batch:
                    usage = read_usage(getattr(generation, "message", None)) or usage
        model = output.get("model_name") or (usage.model if usage else None)
        with self._lock:
            started = self._started.get(run_id)
        if usage is not None and not (started[2] if started else _guard_active.get()):
            if self.budget is not None:
                self.budget.record(usage)
            if self.limiter is not None:
                self.limiter.settle(0, usage.total_tokens)
        self._emit(
            run_id,
            "ok",
            model=model,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
        )

    def on_llm_error(self, error: BaseException, *, run_id: Any = None, **_: Any) -> None:
        self._emit(run_id, "error", error_type=type(error).__name__)
