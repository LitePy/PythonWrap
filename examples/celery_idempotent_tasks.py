"""Idempotent Celery tasks: one run per delivery, redelivery and periodic work, offline.

The broker is simulated with a fake task object that carries a request id, the way a
delivered Celery task does. Real code decorates a bound ``@app.task(bind=True)`` the same way.
Run with ``python examples/celery_idempotent_tasks.py``.
"""

from __future__ import annotations

from types import SimpleNamespace

from python_wrap.celery import idempotent_task


class FakeTask:
    """Stands in for a bound Celery task: a name and a request with the delivery's id."""

    name = "examples.sync_orders"

    def __init__(self, task_id: str) -> None:
        self.request = SimpleNamespace(id=task_id, retries=0)


runs: list[str] = []


@idempotent_task(scope="delivery", ttl="10m")
def sync_orders(self: FakeTask, account_id: int) -> str:
    runs.append(f"{self.request.id}:{account_id}")
    return f"synced account {account_id}"


def main() -> None:
    # 1. Two messages, one task id (the broker delivers twice): the body runs once.
    print("delivery 1:", sync_orders(FakeTask("task-a"), 42))
    print("delivery 2:", sync_orders(FakeTask("task-a"), 42))
    print("runs so far:", runs)

    # 2. A periodic job with the same arguments but a new task id: it runs again.
    print("hourly run:", sync_orders(FakeTask("task-b"), 42))
    print("runs so far:", runs)

    # 3. A direct call has no id: pass key= (or scope="arguments") instead.
    try:
        sync_orders(SimpleNamespace(name="examples.sync_orders", request=SimpleNamespace()), 42)
    except TypeError as exc:
        print("direct call:", exc)


if __name__ == "__main__":
    main()
