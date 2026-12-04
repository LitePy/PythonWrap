# Configuration

Repeating `retry(max_attempts=5, delay=0.5, ...)` or `redact=(...)` on every decorator is how defaults drift. `python_wrap.config` sets them once.

```python
import logging
from python_wrap.config import configure, get_config, reset_config

configure(
    logger=logging.getLogger("myapp"),
    retry={"max_attempts": 5, "delay": 0.5, "backoff": 2.0, "max_time": 30},
    redact_extra=["ssn", "iban"],
)
assert get_config()["retry"]["max_attempts"] == 5
reset_config()
```

## When to use it

- Project-wide retry policy, logger, or redaction list that every decorator should share.
- Not for one-off differences: pass the argument on that decorator, which always wins.

## When values are read

Call `configure` **once, at start-up, before you decorate anything**. Defaults are read when a decorator is *applied* (at import time for module-level functions), not on every call. A decorator applied earlier keeps the settings it saw. An explicit argument always beats a configured default.

```python
from python_wrap import retry
from python_wrap.config import configure, reset_config

@retry
def early() -> None: ...      # 3 attempts: applied before configure()

configure(retry={"max_attempts": 7})

@retry
def late() -> None: ...       # 7 attempts

@retry(max_attempts=2)
def explicit() -> None: ...   # 2 attempts: explicit wins

reset_config()
```

For settings that must change while the process runs, use a `PolicyRegistry` with `watch()`
for named policies. By default `configure()` sets retry defaults at decoration time.
Use `configure(live=True, retry={"max_attempts": 2})` to update omitted retry arguments
on already-decorated functions. Explicit arguments retain precedence, and each retry
call retains the settings it started with. A watched policy changes behaviour
on every replica without a restart, for example to lower a rate limit or stop retries for one
dependency during an incident. See [named policies](resilience/named-policies.md).

A policy watch raises on a failed first read or invalid mapping by default. Pass `strict=False`
to keep polling after a failed initial load. Use `jitter=0.1` to vary the poll interval by up
to 10 percent in either direction.

## Keys

| Key | Effect |
| --- | --- |
| `logger` | Logger (or name) used by every decorator that logs and was not given `logger=`. `None` restores the package logger. |
| `retry` | Dict of defaults for `retry` and `retrying`: `max_attempts`, `delay`, `backoff`, `max_delay`, `jitter`, `max_time`, `log_level`, `budget` (one shared `RetryBudget`). |
| `redact` | Replaces the built-in `DEFAULT_REDACT` list for `log_args` and `audit`. `None` restores it. |
| `redact_extra` | Names **added** to the redaction list (the built-ins stay), for `log_args` and `audit`. |
| `backend_errors` | Default `on_backend_error` for shared backends: `"raise"`, `"local"` or `"allow"`. Covers breakers, windows, quotas, bulkheads, budgets, caches and token windows. Caches and token windows keep their own built-in defaults (`"allow"` and `"local"`) when this is unset. |
| `shared` | Redis client or `SharedBackends` used by presets and `PolicyRegistry` when a policy names no backend. |
| `cache_codec` | Default codec for sync and async Redis stores built without `dumps=`/`loads=`: `"json"`, `("signed-pickle", ENV_NAME)` (secret read from that environment variable) or a `(dumps, loads)` pair. |

Each key you pass replaces that key as a whole (`retry={...}` replaces the previous retry defaults); keys you don't mention are untouched. Unknown keys raise `TypeError` with a hint:

```python
from python_wrap.config import configure

try:
    configure(retyr={"max_attempts": 3})
except TypeError as exc:
    assert "Did you mean 'retry'" in str(exc)
```

Retry defaults are validated immediately (`ValueError` for `max_attempts=0`, and so on). Because `redact=` on a decorator replaces the list, prefer `redact_extra` in project settings; it is also what `redact_extra=` does on `log_args` and `audit` themselves.

## Testing

`configured()` applies defaults for a block and restores the previous state on exit, even after an error. Apply the decorators inside the block.

```python
from python_wrap import retry
from python_wrap.config import configured, get_config

with configured(retry={"max_attempts": 1}):
    @retry
    def once() -> None: ...

assert get_config()["retry"] == {}
```

`reset_config()` forgets everything; `get_config()` returns a copy of what is in force.

## Gotchas

!!! warning "Configure before you decorate"
    Decorators applied before `configure()` runs keep the defaults they saw. Put the call at the top of your entry point, before importing modules that define decorated functions.

## See also

- [Retry](resilience/retry.md), [Logging](observability/logging.md)
- [Testing](../testing/index.md)
- [API reference](../api/config.md)
