# Dead letters

When `retry` gives up or `process_batches` fails an item, the payload usually survives only as a log line. A `DeadLetterStore` keeps it, with the exception type and the retry timeline, so you can look at it and replay it once the cause is fixed.

```python
from python_wrap import retry
from python_wrap.deadletter import DeadLetterStore

store = DeadLetterStore("dead_letters.db")  # no path: in memory

@retry(max_attempts=3, delay=0.5, on=ConnectionError, dead_letter=store)
def send_receipt(order: str) -> None: ...
```

When `send_receipt("order-1")` fails for good, the store holds `{"args": ["order-1"], "kwargs": {}}`, the exception's type name and one record per attempt. The original exception is still raised.

## Batches

```python
from python_wrap.processing import process_batches

process_batches(rows, import_row, dead_letter=store, name="import_rows")
```

Each item that ends `"failed"` is saved under `name`. Items classified as parked, skipped or conflict are not. `aprocess_batches` takes the same options.

## Looking and replaying

```python
for entry in store.entries(source="import_rows"):
    print(entry.id, entry.error, entry.item, entry.replays)

result = store.replay(lambda row: import_row(row), source="import_rows")
# ReplayResult(succeeded=1, failed=0, skipped=0)
```

`replay` calls the handler for each entry, oldest first. An entry whose handler returns is deleted. One that raises stays, its `replays` count goes up, and replay carries on. `areplay` takes an `async def` handler. To replay what `retry` saved, call the function again:

```python
store.replay(lambda item: send_receipt(*item["args"], **item["kwargs"]), source="send_receipt")
```

`count()`, `remove(id)` and `clear()` do what they say, and `max_items=` drops the oldest entries past a limit.

## What is stored

- **Payloads are JSON.** An item that is not JSON-serialisable is recorded as not replayable and its value is not kept (`replay` skips it).
- **No exception messages.** Only the exception's type name, as with [`attempt_history`](retry.md#the-attempt-timeline-on-the-final-error). Payloads can still hold personal data: protect the file like the data it came from.
- **A store failure never replaces the real error.** It is logged and the original exception is raised.

The `dead_letter.added` event fires for each entry (`function` is the source, `error` the type name).

## Gotchas

!!! note "What `retry` saves"
    Any exception `retry` re-raises: attempts or the retry budget exhausted, or an exception `retry_if` or `on` did not retry. A call that succeeds, or returns a rejected value under `retry_if_result`, is not saved.

!!! warning "Replay needs idempotent handlers"
    A replay that crashes after the work but before the entry is deleted runs it again. Use [idempotency keys](../concurrency/leases-and-idempotency.md) when the side effect matters.

!!! note "Memory stores and processes"
    `DeadLetterStore()` without a path lives in one process and is not fork-safe. Use a file path when several processes write.

## See also

- [Retry](retry.md), [Batch processing](../correctness/batch-processing.md)
- [API reference](../../api/deadletter.md)
