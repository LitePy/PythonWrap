"""Keep the work that failed for good, and replay it later.

When `retry` gives up or `process_batches` fails an item, the payload usually ends up only
in a log line. A `DeadLetterStore` keeps it (with the exception type and the retry
timeline) in SQLite so an operator can inspect it and `replay` it once the cause is fixed.

Payloads are stored as JSON. An item that is not JSON-serialisable is still recorded, but
marked not replayable and its value is not stored (a ``repr`` could leak secrets).
Exception messages are never stored, only the exception's type name.
"""

from __future__ import annotations

import argparse
import builtins
import contextlib
import importlib
import json
import os
import sqlite3
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, NoReturn

from python_wrap import _core, _fork

__all__ = [
    "DeadLetter",
    "DeadLetterStore",
    "JsonlDeadLetterStore",
    "RedisDeadLetterStore",
    "ReplayResult",
    "dlq_cli",
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS dead_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    payload TEXT,
    error TEXT NOT NULL,
    attempts TEXT NOT NULL,
    created REAL NOT NULL,
    replays INTEGER NOT NULL DEFAULT 0
)
"""


@dataclass(frozen=True)
class DeadLetter:
    """One captured failure.

    Attributes:
        id: Store-unique id; pass it to `DeadLetterStore.remove`.
        source: Where it came from: the decorated function's name, or the ``name`` given
            to `process_batches`.
        item: The payload as it was stored (``None`` when `replayable` is false).
        replayable: False if the payload was not JSON-serialisable and was not kept.
        error: The exception's qualified type name (never its message).
        attempts: The retry timeline, one dict per attempt (number, duration, exception,
            next_delay); empty when the failure did not come from `retry`.
        created: Unix time the entry was added.
        replays: How many replays of this entry have failed.
    """

    id: int
    source: str
    item: Any
    replayable: bool
    error: str
    attempts: tuple[dict[str, Any], ...]
    created: float
    replays: int


@dataclass(frozen=True)
class ReplayResult:
    """Outcome of `DeadLetterStore.replay`: entries replayed, still failing, or skipped."""

    succeeded: int
    failed: int
    skipped: int


def _type_name(exc: BaseException | None) -> str:
    if exc is None:
        return "unknown"
    kind = type(exc)
    return f"{kind.__module__}.{kind.__qualname__}"


class _StoreBase:
    """What every store shares: aliases, context manager, pickle refusal, replay."""

    def __reduce__(self) -> NoReturn:
        _core.refuse_pickle(self)

    def __enter__(self) -> Any:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Release resources; a no-op for stores that hold none."""

    # Subclasses supply these.
    def entries(
        self, source: str | None = None, *, limit: int | None = None
    ) -> builtins.list[DeadLetter]:
        raise NotImplementedError

    def remove(self, entry_id: int) -> bool:
        raise NotImplementedError

    def _failed_again(self, entry_id: int) -> None:
        raise NotImplementedError

    def add(
        self,
        source: str,
        item: Any,
        exc: BaseException | None = None,
        attempts: Sequence[Any] = (),
    ) -> int:
        raise NotImplementedError

    def list(
        self, source: str | None = None, *, limit: int | None = None
    ) -> builtins.list[DeadLetter]:
        """Alias of ``entries``."""
        return self.entries(source, limit=limit)

    def delete(self, entry_id: int) -> bool:
        """Alias of ``remove``."""
        return self.remove(entry_id)

    def replay(
        self,
        handler: Callable[[Any], Any],
        *,
        source: str | None = None,
        limit: int | None = None,
    ) -> ReplayResult:
        """Call ``handler(item)`` for each replayable entry, oldest first.

        An entry whose handler returns is deleted; one whose handler raises is kept (its
        ``replays`` count goes up) and replay continues with the next. Entries that were
        not JSON-serialisable are skipped. For entries captured by `retry`, the item is
        ``{"args": [...], "kwargs": {...}}``.

        Args:
            handler: Called with the stored item.
            source: Replay only entries from this source.
            limit: Replay at most this many entries.

        Returns:
            How many entries succeeded, failed again, or were skipped.
        """
        succeeded = failed = skipped = 0
        for entry in self.entries(source, limit=limit):
            if not entry.replayable:
                skipped += 1
                continue
            try:
                handler(entry.item)
            except Exception:
                self._failed_again(entry.id)
                failed += 1
            else:
                self.remove(entry.id)
                succeeded += 1
        return ReplayResult(succeeded, failed, skipped)

    async def areplay(
        self,
        handler: Callable[[Any], Awaitable[Any]],
        *,
        source: str | None = None,
        limit: int | None = None,
    ) -> ReplayResult:
        """`replay` with an ``async def`` handler (store calls are short and blocking)."""
        succeeded = failed = skipped = 0
        for entry in self.entries(source, limit=limit):
            if not entry.replayable:
                skipped += 1
                continue
            try:
                await handler(entry.item)
            except Exception:
                self._failed_again(entry.id)
                failed += 1
            else:
                self.remove(entry.id)
                succeeded += 1
        return ReplayResult(succeeded, failed, skipped)


class DeadLetterStore(_StoreBase):
    """A durable (SQLite) list of failed items with a ``replay`` helper.

    ``path=None`` keeps the entries in memory (tests, short-lived scripts). A file path
    survives restarts and may be shared by threads and processes; every operation opens
    its own short connection.

    Args:
        path: SQLite file, or ``None`` for an in-memory store.
        max_items: Oldest entries are dropped beyond this many (``None`` for no limit).

    Raises:
        ValueError: If ``max_items`` is not a positive integer.

    Example:
        ```python
        from python_wrap.deadletter import DeadLetterStore

        store = DeadLetterStore()
        store.add("import_rows", {"row": 7}, ValueError("bad"))
        assert store.count() == 1
        done = store.replay(lambda item: item["row"])
        assert (done.succeeded, store.count()) == (1, 0)
        ```
    """

    def __init__(self, path: str | None = None, *, max_items: int | None = None) -> None:
        if max_items is not None and (
            isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1
        ):
            raise ValueError(f"max_items must be a positive integer or None, got {max_items!r}")
        self.path = path
        self.max_items = max_items
        self._lock = _fork.ForkSafeLock()
        # shortcut: one shared connection for memory stores, so they are not fork-safe;
        # use a file path for multi-process use.
        self._memory = (
            sqlite3.connect(":memory:", check_same_thread=False) if path is None else None
        )
        with self._connect() as db:
            db.execute(_SCHEMA)

    def __repr__(self) -> str:
        return f"DeadLetterStore(path={self.path!r}, items={self.count()})"

    def close(self) -> None:
        """Close the in-memory connection (file stores open one per call)."""
        if self._memory is not None:
            self._memory.close()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._memory is not None:
                with self._memory:
                    yield self._memory
                return
            assert self.path is not None
            db = sqlite3.connect(self.path, timeout=30)
            try:
                with db:
                    yield db
            finally:
                db.close()

    def add(
        self,
        source: str,
        item: Any,
        exc: BaseException | None = None,
        attempts: Sequence[Any] = (),
    ) -> int:
        """Record a failed ``item`` and return its id.

        Args:
            source: Where the failure came from (a function or pipeline name).
            item: The payload to replay later; stored as JSON.
            exc: The exception that ended the work; only its type name is stored.
            attempts: ``AttemptRecord`` objects (from `attempt_history`) or equivalent dicts.

        Returns:
            The new entry's id.
        """
        try:
            payload: str | None = json.dumps(item)
        except (TypeError, ValueError):
            payload = None
        rows = [a if isinstance(a, dict) else vars(a) for a in attempts]
        error = _type_name(exc)
        with self._connect() as db:
            cursor = db.execute(
                "INSERT INTO dead_letters (source, payload, error, attempts, created) "
                "VALUES (?, ?, ?, ?, ?)",
                (source, payload, error, json.dumps(rows), time.time()),
            )
            new_id = int(cursor.lastrowid or 0)
            if self.max_items is not None:
                db.execute(
                    "DELETE FROM dead_letters WHERE id IN (SELECT id FROM dead_letters "
                    "ORDER BY id DESC LIMIT -1 OFFSET ?)",
                    (self.max_items,),
                )
        _core.emit("dead_letter.added", source, error=error)
        return new_id

    @staticmethod
    def _row(row: tuple[Any, ...]) -> DeadLetter:
        id_, source, payload, error, attempts, created, replays = row
        return DeadLetter(
            id_,
            source,
            None if payload is None else json.loads(payload),
            payload is not None,
            error,
            tuple(json.loads(attempts)),
            created,
            replays,
        )

    def entries(self, source: str | None = None, *, limit: int | None = None) -> list[DeadLetter]:
        """Entries, oldest first, optionally only those from ``source``."""
        query = "SELECT id, source, payload, error, attempts, created, replays FROM dead_letters"
        args: list[Any] = []
        if source is not None:
            query += " WHERE source = ?"
            args.append(source)
        query += " ORDER BY id"
        if limit is not None:
            query += " LIMIT ?"
            args.append(limit)
        with self._connect() as db:
            return [self._row(row) for row in db.execute(query, args).fetchall()]

    def count(self, source: str | None = None) -> int:
        """Number of entries, optionally only those from ``source``."""
        with self._connect() as db:
            if source is None:
                row = db.execute("SELECT COUNT(*) FROM dead_letters").fetchone()
            else:
                row = db.execute(
                    "SELECT COUNT(*) FROM dead_letters WHERE source = ?", (source,)
                ).fetchone()
        return int(row[0])

    def remove(self, entry_id: int) -> bool:
        """Delete one entry; False if it did not exist."""
        with self._connect() as db:
            return db.execute("DELETE FROM dead_letters WHERE id = ?", (entry_id,)).rowcount > 0

    def get(self, entry_id: int) -> DeadLetter | None:
        """One entry by id, or ``None``."""
        with self._connect() as db:
            row = db.execute(
                "SELECT id, source, payload, error, attempts, created, replays "
                "FROM dead_letters WHERE id = ?",
                (entry_id,),
            ).fetchone()
        return None if row is None else self._row(row)

    def purge(self, source: str | None = None, *, before: float | None = None) -> int:
        """Delete entries from ``source`` and/or created before unix time ``before``.

        Returns:
            How many entries were deleted (every entry when no filter is given).
        """
        clauses: list[str] = []
        args: list[Any] = []
        if source is not None:
            clauses.append("source = ?")
            args.append(source)
        if before is not None:
            clauses.append("created < ?")
            args.append(before)
        query = "DELETE FROM dead_letters" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        with self._connect() as db:
            return db.execute(query, args).rowcount

    def clear(self) -> None:
        """Delete every entry."""
        with self._connect() as db:
            db.execute("DELETE FROM dead_letters")

    def _failed_again(self, entry_id: int) -> None:
        with self._connect() as db:
            db.execute("UPDATE dead_letters SET replays = replays + 1 WHERE id = ?", (entry_id,))


def _record(
    source: str, item: Any, exc: BaseException | None, attempts: Sequence[Any]
) -> dict[str, Any]:
    try:
        payload = json.loads(json.dumps(item))
        replayable = True
    except (TypeError, ValueError):
        payload, replayable = None, False
    return {
        "source": source,
        "payload": payload,
        "replayable": replayable,
        "error": _type_name(exc),
        "attempts": [a if isinstance(a, dict) else vars(a) for a in attempts],
        "created": time.time(),
        "replays": 0,
    }


def _entry(rec: dict[str, Any]) -> DeadLetter:
    return DeadLetter(
        rec["id"],
        rec["source"],
        rec["payload"] if rec["replayable"] else None,
        rec["replayable"],
        rec["error"],
        tuple(rec["attempts"]),
        rec["created"],
        rec["replays"],
    )


class _RecordStore(_StoreBase):
    """Shared logic for stores that keep dict records; subclasses do the raw I/O.

    The primitives run with ``self._lock`` held.
    """

    def __init__(self) -> None:
        self._lock = _fork.ForkSafeLock()

    def _load(self) -> builtins.list[dict[str, Any]]:
        raise NotImplementedError

    def _append(self, rec: dict[str, Any]) -> int:
        """Store ``rec`` under a new id and return it."""
        raise NotImplementedError

    def _drop(self, ids: set[int]) -> int:
        raise NotImplementedError

    def _bump(self, entry_id: int) -> None:
        raise NotImplementedError

    def add(
        self,
        source: str,
        item: Any,
        exc: BaseException | None = None,
        attempts: Sequence[Any] = (),
    ) -> int:
        """Record a failed ``item`` and return its id (same contract as `DeadLetterStore.add`)."""
        rec = _record(source, item, exc, attempts)
        with self._lock:
            new_id = self._append(rec)
        _core.emit("dead_letter.added", source, error=rec["error"])
        return new_id

    def _recs(self, source: str | None) -> builtins.list[dict[str, Any]]:
        with self._lock:
            recs = self._load()
        recs = [r for r in recs if source is None or r["source"] == source]
        return sorted(recs, key=lambda r: (r["created"], r["id"]))

    def entries(self, source: str | None = None, *, limit: int | None = None) -> list[DeadLetter]:
        """Entries, oldest first, optionally only those from ``source``."""
        return [_entry(r) for r in self._recs(source)[:limit]]

    def count(self, source: str | None = None) -> int:
        """Number of entries, optionally only those from ``source``."""
        return len(self._recs(source))

    def get(self, entry_id: int) -> DeadLetter | None:
        """One entry by id, or ``None``."""
        return next((_entry(r) for r in self._recs(None) if r["id"] == entry_id), None)

    def remove(self, entry_id: int) -> bool:
        """Delete one entry; False if it did not exist."""
        with self._lock:
            return self._drop({entry_id}) > 0

    def purge(self, source: str | None = None, *, before: float | None = None) -> int:
        """Delete entries from ``source`` and/or created before ``before``; returns the count."""
        with self._lock:
            ids = {
                r["id"]
                for r in self._load()
                if (source is None or r["source"] == source)
                and (before is None or r["created"] < before)
            }
            return self._drop(ids)

    def clear(self) -> None:
        """Delete every entry."""
        self.purge()

    def _failed_again(self, entry_id: int) -> None:
        with self._lock:
            self._bump(entry_id)


class JsonlDeadLetterStore(_RecordStore):
    """Dead letters in a newline-delimited JSON file; no dependencies.

    Adds append one line; deletes and replays rewrite the file atomically (temp file plus
    ``os.replace``). Same API as `DeadLetterStore`.

    shortcut: the whole file is read per call and only threads are locked, so use one
    process per file and a few thousand entries at most; upgrade to `DeadLetterStore`.
    A line that does not parse (a crash mid-append) is ignored and dropped on the next rewrite.

    Args:
        path: The ``.jsonl`` file; created on the first add.
    """

    def __init__(self, path: str | Path) -> None:
        super().__init__()
        self.path = Path(path)

    def __repr__(self) -> str:
        return f"JsonlDeadLetterStore(path={str(self.path)!r}, items={self.count()})"

    def _load(self) -> builtins.list[dict[str, Any]]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        recs: builtins.list[dict[str, Any]] = []
        for line in lines:
            with contextlib.suppress(ValueError):
                recs.append(json.loads(line))
        return recs

    def _rewrite(self, recs: builtins.list[dict[str, Any]]) -> None:
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(r) + "\n" for r in recs)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def _append(self, rec: dict[str, Any]) -> int:
        rec["id"] = max((r["id"] for r in self._load()), default=0) + 1
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return int(rec["id"])

    def _drop(self, ids: set[int]) -> int:
        recs = self._load()
        kept = [r for r in recs if r["id"] not in ids]
        if len(kept) != len(recs):
            self._rewrite(kept)
        return len(recs) - len(kept)

    def _bump(self, entry_id: int) -> None:
        recs = self._load()
        for r in recs:
            if r["id"] == entry_id:
                r["replays"] += 1
        self._rewrite(recs)


class RedisDeadLetterStore(_RecordStore):
    """Dead letters in a Redis hash; works with any sync client, imports nothing.

    The client needs ``hset``, ``hget``, ``hgetall``, ``hdel``, ``hlen`` and ``delete``.
    Entries are JSON values keyed by id; ids are nanosecond timestamps, so they sort by age.
    Same API as `DeadLetterStore`.

    Args:
        client: A synchronous Redis client (for example ``redis.Redis()``).
        key: Name of the hash.
        max_entries: Oldest entries are dropped beyond this many (``None`` for no limit).

    Raises:
        ValueError: If ``max_entries`` is not a positive integer.
    """

    def __init__(
        self, client: Any, *, key: str = "python-wrap:dlq", max_entries: int | None = None
    ) -> None:
        if max_entries is not None and (
            isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1
        ):
            raise ValueError(f"max_entries must be a positive integer or None, got {max_entries!r}")
        super().__init__()
        self._client = client
        self.key = key
        self.max_entries = max_entries
        self._last_id = 0

    def __repr__(self) -> str:
        return f"RedisDeadLetterStore(key={self.key!r}, items={self.count()})"

    def _load(self) -> builtins.list[dict[str, Any]]:
        return [json.loads(v) for v in self._client.hgetall(self.key).values()]

    def _append(self, rec: dict[str, Any]) -> int:
        # shortcut: ids are time-based, so two processes adding in the same nanosecond could
        # collide; use one store per process per key or accept that risk.
        self._last_id = rec["id"] = max(time.time_ns(), self._last_id + 1)
        self._client.hset(self.key, str(rec["id"]), json.dumps(rec))
        if self.max_entries is not None and self._client.hlen(self.key) > self.max_entries:
            old = sorted(self._load(), key=lambda r: (r["created"], r["id"]))
            self._drop({r["id"] for r in old[: len(old) - self.max_entries]})
        return int(rec["id"])

    def _drop(self, ids: set[int]) -> int:
        if not ids:
            return 0
        return int(self._client.hdel(self.key, *(str(i) for i in ids)))

    def _bump(self, entry_id: int) -> None:
        raw = self._client.hget(self.key, str(entry_id))
        if raw is not None:
            rec = json.loads(raw)
            rec["replays"] += 1
            self._client.hset(self.key, str(entry_id), json.dumps(rec))

    def count(self, source: str | None = None) -> int:
        """Number of entries, optionally only those from ``source``."""
        return int(self._client.hlen(self.key)) if source is None else super().count(source)

    def get(self, entry_id: int) -> DeadLetter | None:
        """One entry by id, or ``None``."""
        raw = self._client.hget(self.key, str(entry_id))
        return None if raw is None else _entry(json.loads(raw))

    def clear(self) -> None:
        """Delete every entry."""
        self._client.delete(self.key)


def capture(
    store: _StoreBase | None,
    source: str,
    item: Any,
    exc: BaseException | None,
    attempts: Sequence[Any] = (),
) -> None:
    """Add to ``store`` if there is one; a store failure is logged, never raised."""
    if store is None:
        return
    try:
        store.add(source, item, exc, attempts)
    except Exception:
        _core.get_logger(None).exception("dead letter store failed; entry for %s lost", source)


def _summary(item: Any, replayable: bool, width: int = 60) -> str:
    text = json.dumps(item) if replayable else "<not stored>"
    return text if len(text) <= width else text[: width - 3] + "..."


def _as_dict(entry: DeadLetter) -> dict[str, Any]:
    return {
        "id": entry.id,
        "name": entry.source,
        "created_at": entry.created,
        "error_type": entry.error,
        "replayable": entry.replayable,
        "replays": entry.replays,
        "payload": entry.item,
        "attempts": list(entry.attempts),
    }


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _load_handler(spec: str) -> Callable[[Any], Any]:
    module, sep, attr = spec.partition(":")
    if not sep or not module or not attr:
        raise ValueError(f"handler must look like module:callable, got {spec!r}")
    target: Any = importlib.import_module(module)
    for part in attr.split("."):
        target = getattr(target, part)
    if not callable(target):
        raise ValueError(f"{spec!r} is not callable")
    return target  # type: ignore[no-any-return]


def dlq_cli(argv: Sequence[str] | None = None) -> int:
    """``python -m python_wrap dlq {list,inspect,replay,purge} DB ...``; returns the exit status.

    ``replay`` imports and runs ``module:callable`` from the current environment, so only
    point it at code you trust.
    """
    parser = argparse.ArgumentParser(prog="python -m python_wrap dlq")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name: str, *, flags: Sequence[str]) -> argparse.ArgumentParser:
        p = sub.add_parser(name)
        p.add_argument("db_path")
        if name == "inspect":
            p.add_argument("entry_id", type=int)
        if name == "replay":
            p.add_argument("handler")
        if "name" in flags:
            p.add_argument("--name", default=None, help="only entries from this source")
        if "limit" in flags:
            p.add_argument("--limit", type=int, default=None)
        if "json" in flags:
            p.add_argument("--json", action="store_true")
        if "days" in flags:
            p.add_argument("--before-days", type=float, default=None)
        return p

    add("list", flags=("name", "limit", "json"))
    add("inspect", flags=("json",))
    add("replay", flags=("name", "limit", "json"))
    add("purge", flags=("name", "days"))
    args = parser.parse_args(argv)
    if not os.path.isfile(args.db_path):
        print(f"error: no such database: {args.db_path}", file=sys.stderr)
        return 2
    store = DeadLetterStore(args.db_path)

    if args.cmd == "list":
        entries = store.entries(args.name, limit=args.limit)
        if args.json:
            print(json.dumps([_as_dict(e) for e in entries]))
        for e in entries if not args.json else ():
            print(
                f"{e.id}\t{e.source}\t{_iso(e.created)}\t{e.error}\t"
                f"{_summary(e.item, e.replayable)}"
            )
        return 0
    if args.cmd == "inspect":
        entry = store.get(args.entry_id)
        if entry is None:
            print(f"error: no entry {args.entry_id}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(_as_dict(entry), indent=2))
            return 0
        print(f"id: {entry.id}\nname: {entry.source}\ncreated_at: {_iso(entry.created)}")
        print(f"error_type: {entry.error}\nreplays: {entry.replays}")
        print(
            "payload: " + (json.dumps(entry.item, indent=2) if entry.replayable else "<not stored>")
        )
        print(f"attempts: {len(entry.attempts)}")
        for a in entry.attempts:
            print("  " + json.dumps(a))
        return 0
    if args.cmd == "replay":
        try:
            handler = _load_handler(args.handler)
        except (ImportError, AttributeError, ValueError) as exc:
            print(f"error: cannot load handler: {exc}", file=sys.stderr)
            return 2
        result = store.replay(handler, source=args.name, limit=args.limit)
        if args.json:
            print(
                json.dumps(
                    {
                        "succeeded": result.succeeded,
                        "failed": result.failed,
                        "skipped": result.skipped,
                    }
                )
            )
        else:
            print(
                f"replayed: {result.succeeded} succeeded, {result.failed} failed, "
                f"{result.skipped} skipped"
            )
        return 1 if result.failed else 0
    before = None if args.before_days is None else time.time() - args.before_days * 86400
    print(f"removed {store.purge(args.name, before=before)}")
    return 0
