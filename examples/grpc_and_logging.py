"""gRPC retries with deadline propagation, request context in logs, and starter policies.

`GrpcClientInterceptor` is duck-typed (no ``grpc`` import): it retries ``UNAVAILABLE`` and
clamps each attempt's timeout to the remaining deadline. `structlog_processor` and
`loguru_patcher` add `log_context` fields to log events and mask secrets, and
`init_policies_toml` prints a ``pyproject.toml`` starting point.
"""

from collections import namedtuple

from python_wrap import deadline
from python_wrap.doctor import init_policies_toml
from python_wrap.grpc import GrpcClientInterceptor
from python_wrap.logs import log_context, loguru_patcher, structlog_processor

Details = namedtuple("Details", "method timeout metadata credentials wait_for_ready compression")


class Unavailable(Exception):
    def code(self):
        return "UNAVAILABLE"  # grpc.RpcError exposes the status via code()


seen: list[Details] = []


def continuation(details, request):
    seen.append(details)
    if len(seen) < 3:
        raise Unavailable()
    return f"reply to {request}"


interceptor = GrpcClientInterceptor(max_attempts=3, delay=0)
call = Details("/pkg.Svc/Get", 30.0, (), None, None, None)
with deadline(5):
    reply = interceptor.intercept_unary_unary(continuation, call, "req")
print(reply, "after", len(seen), "attempts; timeouts:", [round(d.timeout, 1) for d in seen])
assert reply == "reply to req" and len(seen) == 3
assert all(d.timeout <= 5 for d in seen)  # the caller's 5 s deadline beats the 30 s default

# --- logging ----------------------------------------------------------------------------
event = {"event": "charge", "password": "hunter2"}
with log_context(order="o-1"):
    structlog_processor(include_run_id=False)(None, "info", event)
    record: dict = {}
    loguru_patcher(include_run_id=False)(record)
print("structlog:", event)
assert event["order"] == "o-1" and event["password"] != "hunter2"
assert record["extra"]["order"] == "o-1"

# --- starter policies -------------------------------------------------------------------
toml = init_policies_toml("web")
print(toml.splitlines()[0])
assert "[tool.python-wrap.policies" in toml
