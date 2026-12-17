"""Carry request id, remaining deadline, run id, and budget across process boundaries.

Headers are configurable with `set_headers`: ``X-Request-ID``, ``X-Request-Deadline``
(remaining milliseconds), ``X-Run-ID``, ``X-Budget-Remaining-Tokens``, and
``X-Budget-Remaining-USD``. Inbound web middleware reads them
(`trust_deadline_header=True`), `python_wrap.http` sends them (`propagate=True`) and the
Celery integration copies them into task headers. Trace context is out of scope: leave
it to the OpenTelemetry instrumentations.
"""

from __future__ import annotations

import contextlib
import dataclasses
import math
import sys
from collections.abc import Iterator
from typing import Any

from python_wrap.deadline import deadline as _deadline
from python_wrap.deadline import remaining
from python_wrap.logs import current_log_context, log_context

__all__ = [
    "PropagatedContext",
    "all_header_names",
    "budget_headers",
    "deadline_budget",
    "header_names",
    "incoming_context",
    "outgoing_headers",
    "parse_headers",
    "run_id_header",
    "set_headers",
]

_names = {
    "request_id": "X-Request-ID",
    "deadline": "X-Request-Deadline",
    "run_id": "X-Run-ID",
    "budget_tokens": "X-Budget-Remaining-Tokens",
    "budget_usd": "X-Budget-Remaining-USD",
}


@dataclasses.dataclass(frozen=True)
class PropagatedContext:
    """Parsed propagation headers from an inbound request or message."""

    request_id: str | None = None
    deadline: float | None = None
    run_id: str | None = None
    budget_tokens: int | None = None
    budget_usd: float | None = None


def set_headers(
    *,
    request_id: str | None = None,
    deadline: str | None = None,
    run_id: str | None = None,
    budget_tokens: str | None = None,
    budget_usd: str | None = None,
) -> None:
    """Rename one or more propagation headers for this process."""
    if request_id:
        _names["request_id"] = request_id
    if deadline:
        _names["deadline"] = deadline
    if run_id:
        _names["run_id"] = run_id
    if budget_tokens:
        _names["budget_tokens"] = budget_tokens
    if budget_usd:
        _names["budget_usd"] = budget_usd


def header_names() -> tuple[str, str]:
    """The ``(request_id, deadline)`` header names in force."""
    return _names["request_id"], _names["deadline"]


def run_id_header() -> str:
    """The run-id header name in force."""
    return _names["run_id"]


def all_header_names() -> dict[str, str]:
    """A copy of all propagation header names currently in force."""
    return dict(_names)


def _active_run_id() -> str | None:
    """Read the active run id if ``genai`` or ``agents`` is already imported."""
    genai_mod = sys.modules.get("python_wrap.genai")
    if genai_mod is not None:
        current_ctx = getattr(genai_mod, "current_context", None)
        if callable(current_ctx):
            with contextlib.suppress(Exception):
                ctx = current_ctx()
                run_id = getattr(ctx, "run_id", None)
                if run_id:
                    return str(run_id)
    agents_mod = sys.modules.get("python_wrap.agents")
    if agents_mod is not None:
        var = getattr(agents_mod, "run_id_var", None)
        if var is not None:
            with contextlib.suppress(Exception):
                found = var.get(None)
                if found:
                    return str(found)
    return None


def outgoing_headers() -> dict[str, str]:
    """Headers for an outgoing call: request id, remaining deadline in ms, and run id."""
    headers: dict[str, str] = {}
    request_id = current_log_context().get("request_id")
    if request_id:
        headers[_names["request_id"]] = str(request_id)
    left = remaining()
    if left is not None:
        headers[_names["deadline"]] = str(math.floor(left * 1000))
    run_id = _active_run_id()
    if run_id:
        headers[_names["run_id"]] = run_id
    return headers


def budget_headers(
    budget: Any,
    *,
    key: str | None = None,
    run: str | None = None,
) -> dict[str, str]:
    """Build outgoing remaining-budget headers from a ``Budget`` instance.

    Reads the budget's remaining tokens and/or USD (clamped to ``>= 0``) and emits
    ``X-Budget-Remaining-Tokens`` and/or ``X-Budget-Remaining-USD`` when the
    corresponding limits are configured.
    """
    headers: dict[str, str] = {}
    limit_tokens = getattr(budget, "tokens", None)
    limit_usd = getattr(budget, "usd", None)

    remaining_fn = getattr(budget, "remaining", None)
    if callable(remaining_fn):
        rem = remaining_fn(key=key, run=run)
        rem_tokens = getattr(rem, "tokens", None)
        rem_usd = getattr(rem, "usd", None)
        if rem_tokens is not None and (limit_tokens is not None or limit_usd is None):
            headers[_names["budget_tokens"]] = str(max(0, int(rem_tokens)))
        if rem_usd is not None and (limit_usd is not None or limit_tokens is None):
            headers[_names["budget_usd"]] = f"{max(0.0, float(rem_usd)):.10g}"
        return headers

    if run is not None and hasattr(budget, "_read") and hasattr(budget, "_qualify"):
        spend = budget._read(budget._qualify(f"run:{run}"))
    else:
        spend = budget.spent(key=key)

    if limit_tokens is not None:
        rem_tokens = max(0, int(limit_tokens) - int(spend.tokens))
        headers[_names["budget_tokens"]] = str(rem_tokens)
    if limit_usd is not None:
        rem_usd = max(0.0, float(limit_usd) - float(spend.usd))
        headers[_names["budget_usd"]] = f"{rem_usd:.10g}"
    return headers


def deadline_budget(header: Any, budget: float | None, *, trust: bool) -> float | None:
    """The budget for an inbound request: the smaller of ``budget`` and the header, if trusted.

    ``header`` holds the remaining milliseconds; a missing, unparseable or negative value
    is ignored, so a client can shorten the budget but never extend it.
    """
    if not trust or header is None:
        return budget
    try:
        value = float(header) / 1000
    except (TypeError, ValueError):
        return budget
    if not math.isfinite(value) or value < 0:
        return budget
    return value if budget is None else min(budget, value)


def _decode_header(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return value.decode("latin1")
    return str(value)


def _normalize_headers(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    items = headers.items() if callable(getattr(headers, "items", None)) else headers
    normalized: dict[str, str] = {}
    for raw_key, raw_value in items:
        normalized[_decode_header(raw_key).casefold()] = _decode_header(raw_value)
    return normalized


def _nonempty_str(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = raw.strip()
    return text if text else None


def _parse_nonneg_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value >= 0 else None


def _parse_nonneg_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def parse_headers(
    headers: Any,
    *,
    budget: float | None = None,
    trust_deadline: bool = False,
) -> PropagatedContext:
    """Parse propagation headers from a mapping or ASGI-style header pairs."""
    lookup = _normalize_headers(headers)
    req_id = _nonempty_str(lookup.get(_names["request_id"].casefold()))
    eff_deadline = deadline_budget(
        lookup.get(_names["deadline"].casefold()),
        budget,
        trust=trust_deadline,
    )
    run_id = _nonempty_str(lookup.get(_names["run_id"].casefold()))
    budget_tokens = _parse_nonneg_int(lookup.get(_names["budget_tokens"].casefold()))
    budget_usd = _parse_nonneg_float(lookup.get(_names["budget_usd"].casefold()))
    return PropagatedContext(
        request_id=req_id,
        deadline=eff_deadline,
        run_id=run_id,
        budget_tokens=budget_tokens,
        budget_usd=budget_usd,
    )


@contextlib.contextmanager
def incoming_context(
    headers: Any,
    *,
    budget: float | None = None,
    trust_deadline: bool = False,
) -> Iterator[PropagatedContext]:
    """Parse inbound propagation headers and bind them for the duration of a block.

    Binds ``request_id`` into `log_context`, enters `deadline` if an effective deadline is
    present, and enters ``genai.context(run_id=...)`` if a ``run_id`` header is present.
    All bound contexts are cleanly restored on exit (including on exceptions).
    """
    ctx = parse_headers(headers, budget=budget, trust_deadline=trust_deadline)
    with contextlib.ExitStack() as stack:
        if ctx.request_id is not None:
            stack.enter_context(log_context(request_id=ctx.request_id))
        if ctx.deadline is not None:
            stack.enter_context(_deadline(ctx.deadline))
        if ctx.run_id is not None:
            from python_wrap import genai

            stack.enter_context(genai.context(run_id=ctx.run_id))
        yield ctx
