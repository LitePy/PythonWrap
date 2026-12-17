"""Gemini/Bedrock usage reading, `PriceTable`, and the duck-typed Google GenAI guard."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from python_wrap.adapters import GuardedGoogleGenAI, StreamInterrupted, guard_google_genai
from python_wrap.llm import (
    Budget,
    BudgetExceeded,
    PriceTable,
    StreamTimeout,
    default_prices,
    read_usage,
    register_prices,
    reset_prices,
)
from python_wrap.testing import FakeClock


class ServerError(Exception):
    status_code = 503


class BadRequest(Exception):
    status_code = 400


def meta(prompt: int = 10, out: int = 5, **extra: int) -> SimpleNamespace:
    return SimpleNamespace(
        prompt_token_count=prompt,
        candidates_token_count=out,
        total_token_count=prompt + out,
        **extra,
    )


def response(prompt: int = 10, out: int = 5, text: str = "hi") -> SimpleNamespace:
    return SimpleNamespace(model_version="g-1", text=text, usage_metadata=meta(prompt, out))


def chunk(text: str, usage: SimpleNamespace | None = None) -> SimpleNamespace:
    part = SimpleNamespace(text=text, thought=None, function_call=None)
    candidate = SimpleNamespace(content=SimpleNamespace(parts=[part]))
    return SimpleNamespace(candidates=[candidate], usage_metadata=usage, model_version="g-1")


class Models:
    """Scripted ``models``: each script item is an exception to raise or a value to return."""

    def __init__(self, script: list[Any]) -> None:
        self.script, self.calls = list(script), 0
        self.files = "files-resource"

    def count_tokens(self, **kwargs: Any) -> str:
        return "counted"

    def _next(self) -> Any:
        item = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(item, BaseException):
            raise item
        return item

    def generate_content(self, **kwargs: Any) -> Any:
        return self._next()

    def generate_content_stream(self, **kwargs: Any) -> Iterator[Any]:
        return iter(self._next())


class AsyncModels(Models):
    async def generate_content(self, **kwargs: Any) -> Any:
        return self._next()

    async def generate_content_stream(self, **kwargs: Any) -> AsyncIterator[Any]:  # type: ignore[override]
        items = self._next()

        async def gen() -> AsyncIterator[Any]:
            for item in items:
                yield item

        return gen()


class Client:
    def __init__(self, script: list[Any], async_script: list[Any] | None = None) -> None:
        self.models = Models(script)
        self.aio = SimpleNamespace(models=AsyncModels(async_script or script), extra="aio-extra")
        self.caches = "caches-resource"


# ------------------------------------------------------------------------- read_usage


def test_read_usage_gemini_object_and_dict() -> None:
    usage = read_usage(SimpleNamespace(model_version="g-1", usage_metadata=meta(12, 3)))
    assert usage is not None
    assert (usage.input_tokens, usage.output_tokens, usage.model) == (12, 3, "g-1")
    from_dict = read_usage(
        {"usage_metadata": {"prompt_token_count": 7, "candidates_token_count": 2}}
    )
    assert from_dict is not None and from_dict.total_tokens == 9


def test_read_usage_gemini_cached_is_inside_prompt_and_thoughts_are_output() -> None:
    raw = SimpleNamespace(
        usage_metadata=meta(100, 4, cached_content_token_count=60, thoughts_token_count=6)
    )
    usage = read_usage(raw)
    assert usage is not None and (usage.input_tokens, usage.output_tokens) == (100, 10)


def test_read_usage_bedrock_converse() -> None:
    usage = read_usage({"usage": {"inputTokens": 8, "outputTokens": 2, "totalTokens": 10}})
    assert usage is not None and (usage.input_tokens, usage.output_tokens) == (8, 2)


def test_read_usage_existing_shapes_unchanged() -> None:
    openai = read_usage({"model": "m", "usage": {"prompt_tokens": 12, "completion_tokens": 3}})
    assert openai is not None and openai.total_tokens == 15
    anthropic = read_usage(
        {"usage": {"input_tokens": 5, "output_tokens": 1, "cache_read_input_tokens": 4}}
    )
    assert anthropic is not None and anthropic.input_tokens == 9
    assert read_usage({"usage_metadata": {}}) is None


# ------------------------------------------------------------------------ PriceTable


def test_price_table_lookup_exact_prefix_and_fallback() -> None:
    table = PriceTable({"g-1": (1, 2), "g-1-pro": (3, 4), "*": (9, 9)})
    assert table.lookup("g-1") == (1.0, 2.0)
    assert table.lookup("g-1-pro-2026") == (3.0, 4.0)  # longest prefix
    assert table.lookup("other") == (9.0, 9.0)
    assert PriceTable({"g-1": (1, 2)}).lookup("other") is None
    assert dict(table) == {"g-1": (1.0, 2.0), "g-1-pro": (3.0, 4.0), "*": (9.0, 9.0)}


def test_price_table_from_json_string_and_file(tmp_path: Path) -> None:
    text = json.dumps({"a": [1, 2], "b": {"input": 3, "output": 4}})
    assert dict(PriceTable.from_json(text)) == {"a": (1.0, 2.0), "b": (3.0, 4.0)}
    path = tmp_path / "prices.json"
    path.write_text(text)
    assert PriceTable.from_json(path)["b"] == (3.0, 4.0)
    assert PriceTable.from_json(str(path))["a"] == (1.0, 2.0)


def test_price_table_with_overrides_returns_a_new_table() -> None:
    base = PriceTable({"a": (1, 2)})
    new = base.with_overrides({"a": (5, 6), "b": (7, 8)})
    assert base["a"] == (1.0, 2.0) and "b" not in base
    assert new["a"] == (5.0, 6.0) and new["b"] == (7.0, 8.0)


@pytest.mark.parametrize(
    "bad",
    [
        {"a": (-1, 2)},
        {"a": (1, float("nan"))},
        {"a": (float("inf"), 1)},
        {"a": (1,)},
        {"a": (True, 1)},
        {"": (1, 2)},
    ],
)
def test_price_table_validates(bad: Any) -> None:
    with pytest.raises(ValueError):
        PriceTable(bad)


def test_price_table_from_json_rejects_bad_documents() -> None:
    with pytest.raises(ValueError):
        PriceTable.from_json('{"a": {"input": 1}}')
    with pytest.raises(ValueError):
        PriceTable.from_json('{"a": [1, -2]}')


def test_price_table_works_as_budget_prices() -> None:
    spend = Budget(usd=100.0, prices=PriceTable({"g-1": (1_000_000, 0)}))
    guarded = guard_google_genai(Client([response(10, 5)]), budget=spend)
    guarded.models.generate_content(model="g-1", contents="hi")
    assert spend.spent().usd == pytest.approx(10.0)


def test_registered_default_prices_back_budget_and_reset_isolates() -> None:
    reset_prices()
    try:
        with pytest.raises(ValueError):
            Budget(usd=1.0)
        register_prices({"g-1": (2.0, 4.0)})
        assert default_prices()["g-1"] == (2.0, 4.0)
        spend = Budget(usd=1.0)
        assert spend.prices is not None and spend.prices["g-1"] == (2.0, 4.0)
        assert Budget(tokens=5).prices is None  # token-only budgets stay unpriced
        explicit = Budget(usd=1.0, prices={"x": (1, 1)})
        assert explicit.prices == {"x": (1, 1)}
    finally:
        reset_prices()
    assert len(default_prices()) == 0
    with pytest.raises(ValueError):
        Budget(usd=1.0)


# ------------------------------------------------------------ guard_google_genai: sync


def test_sync_generate_content_charges_usage_and_passes_through() -> None:
    spend = Budget(tokens=100)
    guarded = guard_google_genai(Client([response(20, 5)]), budget=spend)
    assert isinstance(guarded, GuardedGoogleGenAI)
    result = guarded.models.generate_content(model="g-1", contents="hi")
    assert result.text == "hi"
    assert spend.spent().tokens == 25
    assert guarded.models.count_tokens(model="g-1") == "counted"
    assert guarded.models.files == "files-resource"
    assert guarded.caches == "caches-resource"
    assert guarded.aio.extra == "aio-extra"


def test_sync_retries_transient_errors(fake_clock: FakeClock) -> None:
    client = Client([ServerError(), ServerError(), response()])
    guarded = guard_google_genai(client, attempts=4)
    assert guarded.models.generate_content(model="g-1", contents="hi").text == "hi"
    assert client.models.calls == 3


def test_sync_does_not_retry_bad_requests(fake_clock: FakeClock) -> None:
    client = Client([BadRequest()])
    with pytest.raises(BadRequest):
        guard_google_genai(client).models.generate_content(model="g-1", contents="hi")
    assert client.models.calls == 1


def test_sync_budget_is_enforced() -> None:
    spend = Budget(tokens=30)
    guarded = guard_google_genai(Client([response(20, 5)]), budget=spend)
    guarded.models.generate_content(model="g-1", contents="a")
    guarded.models.generate_content(model="g-1", contents="b")  # 50 spent: now over
    with pytest.raises(BudgetExceeded):
        guarded.models.generate_content(model="g-1", contents="c")


def test_sync_stream_charges_the_final_usage() -> None:
    spend = Budget(tokens=1_000)
    chunks = [chunk("Hel"), chunk("lo", meta(30, 4))]
    stream = guard_google_genai(Client([chunks]), budget=spend).models.generate_content_stream(
        model="g-1", contents="hi"
    )
    assert list(stream) == chunks  # the caller gets the SDK's own chunks
    assert stream.text == "Hello"
    assert spend.spent().tokens == 34


def test_sync_stream_reopens_before_output(fake_clock: FakeClock) -> None:
    client = Client([])
    calls = 0

    def flaky(**kwargs: Any) -> Iterator[Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ServerError()
        return iter([chunk("ok", meta(1, 1))])

    client.models.generate_content_stream = flaky  # type: ignore[method-assign]
    stream = guard_google_genai(client).models.generate_content_stream(model="g", contents="x")
    assert len(list(stream)) == 1 and calls == 2


def test_sync_stream_failing_after_output_is_interrupted(fake_clock: FakeClock) -> None:
    def broken(**kwargs: Any) -> Iterator[Any]:
        yield chunk("part")
        raise ServerError()

    client = Client([])
    client.models.generate_content_stream = broken  # type: ignore[method-assign]
    stream = guard_google_genai(client).models.generate_content_stream(model="g", contents="x")
    with pytest.raises(StreamInterrupted):
        list(stream)


def test_sync_stream_timeout_first_token() -> None:
    gate = threading.Event()

    def slow(**kwargs: Any) -> Iterator[Any]:
        gate.wait(2)
        yield chunk("late")

    client = Client([])
    client.models.generate_content_stream = slow  # type: ignore[method-assign]
    guarded = guard_google_genai(client, attempts=1, first_token=0.05)
    stream = guarded.models.generate_content_stream(model="g", contents="x")
    try:
        with pytest.raises(StreamTimeout):
            list(stream)
    finally:
        gate.set()


# ----------------------------------------------------------- guard_google_genai: async


def test_async_generate_content_and_stream() -> None:
    spend = Budget(tokens=1_000)
    client = Client([], [response(10, 2)])
    guarded = guard_google_genai(client, budget=spend)

    async def main() -> None:
        result = await guarded.aio.models.generate_content(model="g-1", contents="hi")
        assert result.text == "hi"
        client.aio.models.script = [[chunk("A"), chunk("B", meta(7, 3))]]
        client.aio.models.calls = 0
        stream = await guarded.aio.models.generate_content_stream(model="g-1", contents="hi")
        assert len([c async for c in stream]) == 2
        assert stream.text == "AB"

    asyncio.run(main())
    assert spend.spent().tokens == 12 + 10


def test_async_retries_and_budget(fake_clock: FakeClock) -> None:
    client = Client([], [ServerError(), response(10, 5)])
    spend = Budget(tokens=10)
    guarded = guard_google_genai(client, attempts=3, budget=spend)

    async def main() -> None:
        await guarded.aio.models.generate_content(model="g-1", contents="hi")
        with pytest.raises(BudgetExceeded):
            await guarded.aio.models.generate_content(model="g-1", contents="hi")

    asyncio.run(main())
    assert client.aio.models.calls == 2


def test_doctor_sees_the_layers() -> None:
    guarded = guard_google_genai(Client([response()]), budget=Budget(tokens=10), attempts=2)
    assert guarded.doctor() is not None
