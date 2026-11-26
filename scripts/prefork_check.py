"""Prefork check: a policy watch started before os.fork keeps working in every worker.

The parent starts a FileSource watch at import time (a preloading server), then forks
two workers. Each worker resolves a policy once, which starts its own poll thread, and
reports "ready". After every worker is ready the parent rewrites the policy file, and
each worker must report "applied" with the new generation within two poll intervals
(plus a small grace period for loaded CI runners). Exit status 0 means every worker
applied the change in time. Standard library only; POSIX only.
"""

from __future__ import annotations

import json
import os
import select
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from python_wrap.policies import PolicyRegistry, Watch

INTERVAL = 0.2  # seconds between polls
GRACE = 1.0  # extra seconds allowed on a loaded runner
WORKERS = 2
TIMEOUT = 15.0  # overall bound for each phase


def _write_policy(path: Path, max_attempts: int) -> None:
    path.write_text(json.dumps({"db": {"retry": {"max_attempts": max_attempts, "delay": 0}}}))


def _emit(fd: int, message: dict[str, object]) -> None:
    os.write(fd, json.dumps(message).encode() + b"\n")


def _worker(registry: PolicyRegistry, watch: Watch, fd: int) -> None:
    """Runs in the forked child: start its own poll thread, then wait for a new generation."""
    ok = False
    try:
        resolve = registry.resilient("db")(lambda: None)
        resolve()  # the first resolution starts this process's poll thread
        start = registry.describe("db")["db"]["generation"]
        _emit(fd, {"event": "ready", "pid": os.getpid(), "alive": watch.alive, "generation": start})
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            generation = registry.describe("db")["db"]["generation"]
            if generation > start:
                _emit(fd, {"event": "applied", "pid": os.getpid(), "generation": generation})
                ok = True
                break
            time.sleep(0.01)
    except Exception as exc:  # reported on stderr; the parent exits nonzero
        sys.stderr.write(f"worker {os.getpid()} failed: {type(exc).__name__}: {exc}\n")
    finally:
        os.close(fd)
        os._exit(0 if ok else 1)


def _messages(fds: list[int], timeout: float) -> Iterator[tuple[float, dict[str, object]]]:
    """Yield (monotonic receive time, message) for each JSON line until timeout or EOF."""
    buffers = dict.fromkeys(fds, b"")
    deadline = time.monotonic() + timeout
    while buffers:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        readable, _, _ = select.select(list(buffers), [], [], remaining)
        for fd in readable:
            chunk = os.read(fd, 4096)
            if not chunk:
                del buffers[fd]
                continue
            *lines, rest = (buffers[fd] + chunk).split(b"\n")
            buffers[fd] = rest
            for line in lines:
                yield time.monotonic(), json.loads(line)


def main() -> int:
    if not hasattr(os, "fork"):
        print("prefork check needs os.fork (POSIX only)", file=sys.stderr)
        return 2

    from python_wrap.policies import FileSource, PolicyRegistry

    with tempfile.TemporaryDirectory(prefix="pw-prefork-") as tmp:
        path = Path(tmp) / "policies.json"
        _write_policy(path, max_attempts=1)

        # Preload: the watch and its poll thread exist before any worker is forked.
        registry = PolicyRegistry()
        watch = registry.watch(FileSource(path), interval=INTERVAL)
        before = registry.describe("db")["db"]["generation"]

        read_ends: list[int] = []
        pids: list[int] = []
        for _ in range(WORKERS):
            read_fd, write_fd = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(read_fd)
                _worker(registry, watch, write_fd)
            os.close(write_fd)
            read_ends.append(read_fd)
            pids.append(pid)

        failures: list[str] = []
        ready = []
        for _at, message in _messages(read_ends, TIMEOUT):
            if message.get("event") == "ready":
                ready.append(message)
            if len(ready) == WORKERS:
                break
        if len(ready) != WORKERS:
            failures.append(f"only {len(ready)} of {WORKERS} workers became ready")
        elif not all(m["alive"] is True for m in ready):
            failures.append("a worker reports its watch is not alive after first use")

        _write_policy(path, max_attempts=3)
        changed_at = time.monotonic()
        applied = []
        for at, message in _messages(read_ends, TIMEOUT):
            if message.get("event") == "applied":
                applied.append((at - changed_at, message))
            if len(applied) == WORKERS:
                break

        limit = 2 * INTERVAL + GRACE
        if len(applied) != WORKERS:
            failures.append(f"only {len(applied)} of {WORKERS} workers applied the change")
        for latency, message in applied:
            if latency > limit:
                failures.append(f"pid {message['pid']} took {latency:.2f}s (limit {limit:.2f}s)")
            if message["generation"] != before + 1:
                failures.append(f"pid {message['pid']} applied generation {message['generation']}")

        for fd in read_ends:
            os.close(fd)
        for pid in pids:
            _, status = os.waitpid(pid, 0)
            if os.waitstatus_to_exitcode(status) != 0:
                failures.append(f"worker {pid} exited with status {status}")
        watch.stop()

    summary = {
        "workers": WORKERS,
        "interval": INTERVAL,
        "applied_seconds": sorted(round(latency, 3) for latency, _ in applied),
        "failures": failures,
    }
    print(json.dumps(summary, sort_keys=True))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
