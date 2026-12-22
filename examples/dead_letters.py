"""Keep what failed for good, then replay it once the cause is fixed.

`retry` saves a call that ran out of attempts, and `process_batches` saves each item that
failed, into one `DeadLetterStore`. Later an operator replays them.
"""

import contextlib

from python_wrap import retry
from python_wrap.deadletter import DeadLetterStore
from python_wrap.processing import process_batches

store = DeadLetterStore()  # DeadLetterStore("dead_letters.db") survives restarts
service_up = False
delivered: list[str] = []


@retry(max_attempts=2, delay=0, on=ConnectionError, dead_letter=store)
def send_receipt(order: str) -> None:
    if not service_up:
        raise ConnectionError("mail service is down")
    delivered.append(order)


with contextlib.suppress(ConnectionError):
    send_receipt("order-1")


def import_row(row: dict[str, int]) -> int:
    if row["qty"] < 0:
        raise ValueError("negative quantity")
    return row["qty"]


report = process_batches(
    [{"id": 1, "qty": 2}, {"id": 2, "qty": -1}], import_row, dead_letter=store, name="import_rows"
)
print("failed rows:", [o.item["id"] for o in report.failed])

for entry in store.entries():
    print(f"{entry.source}: {entry.error}, {len(entry.attempts)} attempt(s) recorded")
assert store.count() == 2

service_up = True  # the cause is fixed: replay the retry failures
done = store.replay(
    lambda item: send_receipt(*item["args"], **item["kwargs"]), source="send_receipt"
)
print("replayed:", done)
assert delivered == ["order-1"] and done.succeeded == 1
assert store.count() == 1 and store.entries()[0].source == "import_rows"
