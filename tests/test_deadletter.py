"""DeadLetterStore and its retry / process_batches hooks."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from python_wrap import retry
from python_wrap.deadletter import DeadLetterStore
from python_wrap.events import Event, listening
from python_wrap.processing import aprocess_batches, process_batches


def test_add_list_remove_and_event() -> None:
    store = DeadLetterStore()
    events: list[Event] = []
    with listening(events.append):
        first = store.add("a", {"n": 1}, ValueError("secret message"))
    store.add("b", [1, 2])
    entries = store.entries()
    assert [e.source for e in entries] == ["a", "b"]
    assert entries[0].item == {"n": 1} and entries[0].error == "builtins.ValueError"
    assert "secret message" not in repr(entries[0])
    assert [e.name for e in events] == ["dead_letter.added"]
    assert store.count("a") == 1 and store.count() == 2
    assert store.remove(first) and not store.remove(first)
    store.clear()
    assert store.count() == 0


def test_unserialisable_item_is_kept_but_not_replayable() -> None:
    store = DeadLetterStore()
    store.add("x", object())
    (entry,) = store.entries()
    assert not entry.replayable and entry.item is None
    seen: list[object] = []
    result = store.replay(seen.append)
    assert (result.succeeded, result.failed, result.skipped) == (0, 0, 1)
    assert seen == [] and store.count() == 1


def test_replay_deletes_successes_and_keeps_failures() -> None:
    store = DeadLetterStore()
    for n in (1, 2, 3):
        store.add("s", n)

    def handler(n: int) -> None:
        if n == 2:
            raise RuntimeError

    result = store.replay(handler)
    assert (result.succeeded, result.failed) == (2, 1)
    (left,) = store.entries()
    assert left.item == 2 and left.replays == 1


def test_areplay() -> None:
    store = DeadLetterStore()
    store.add("s", 1)

    async def handler(n: int) -> None:
        assert n == 1

    assert asyncio.run(store.areplay(handler)).succeeded == 1
    assert store.count() == 0


def test_max_items_drops_the_oldest() -> None:
    store = DeadLetterStore(max_items=2)
    for n in range(4):
        store.add("s", n)
    assert [e.item for e in store.entries()] == [2, 3]
    with pytest.raises(ValueError, match="max_items"):
        DeadLetterStore(max_items=0)


def test_file_store_survives_reopen(tmp_path: Path) -> None:
    path = str(tmp_path / "dlq.db")
    DeadLetterStore(path).add("s", {"k": "v"})
    assert [e.item for e in DeadLetterStore(path).entries()] == [{"k": "v"}]


def test_retry_saves_the_call_when_it_gives_up() -> None:
    store = DeadLetterStore()

    @retry(max_attempts=3, delay=0, on=ConnectionError, dead_letter=store)
    def send(order: str, *, urgent: bool = False) -> None:
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        send("o-1", urgent=True)
    (entry,) = store.entries()
    assert entry.item == {"args": ["o-1"], "kwargs": {"urgent": True}}
    assert entry.source.endswith("send")
    assert [a["number"] for a in entry.attempts] == [1, 2, 3]


def test_retry_does_not_save_a_success() -> None:
    store = DeadLetterStore()
    calls = []

    @retry(max_attempts=3, delay=0, on=ConnectionError, dead_letter=store)
    def flaky() -> str:
        calls.append(1)
        if len(calls) < 2:
            raise ConnectionError
        return "ok"

    assert flaky() == "ok"
    assert store.count() == 0


def test_retry_async_saves_the_call() -> None:
    store = DeadLetterStore()

    @retry(max_attempts=2, delay=0, on=ConnectionError, dead_letter=store)
    async def send(order: str) -> None:
        raise ConnectionError

    with pytest.raises(ConnectionError):
        asyncio.run(send("o-2"))
    assert [e.item for e in store.entries()] == [{"args": ["o-2"], "kwargs": {}}]


def test_a_broken_store_never_replaces_the_original_error() -> None:
    class Broken(DeadLetterStore):
        def add(self, *args: object, **kwargs: object) -> int:
            raise RuntimeError("disk full")

    @retry(max_attempts=1, delay=0, on=ConnectionError, dead_letter=Broken())
    def send() -> None:
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        send()


def handler(row: dict[str, int]) -> int:
    if row["qty"] < 0:
        raise ValueError("bad")
    return row["qty"]


def test_process_batches_saves_failed_items_only() -> None:
    store = DeadLetterStore()
    rows = [{"qty": 1}, {"qty": -1}, {"qty": 2}]
    process_batches(
        rows,
        handler,
        dead_letter=store,
        name="rows",
        classify=lambda exc: "failed" if isinstance(exc, ValueError) else "parked",
    )
    assert [(e.source, e.item) for e in store.entries()] == [("rows", {"qty": -1})]


def test_process_batches_does_not_save_parked_items() -> None:
    store = DeadLetterStore()
    process_batches([{"qty": -1}], handler, dead_letter=store, classify=lambda exc: "parked")
    assert store.count() == 0


def test_aprocess_batches_saves_failed_items() -> None:
    store = DeadLetterStore()

    async def ahandler(row: dict[str, int]) -> int:
        return handler(row)

    asyncio.run(aprocess_batches([{"qty": -3}], ahandler, dead_letter=store))
    assert [e.item for e in store.entries()] == [{"qty": -3}]
