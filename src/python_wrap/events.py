"""Observe what python-wrap decorators do: retries, cache hits, circuit changes, ...

Decorators publish `Event` objects to a process-wide list of listeners. With no
listener registered, publishing costs a single list check. Use `subscribe` (or the
`listening` context manager) to feed Prometheus, OpenTelemetry, statsd or your logs.
`EVENT_NAMES` is the catalogue of every event and its fields.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from types import MappingProxyType

from python_wrap import _core
from python_wrap._core import Event

__all__ = ["EVENT_NAMES", "Event", "Listener", "filter_events", "listening", "subscribe"]

Listener = Callable[[Event], None]

#: Event name -> description of its ``fields`` (``Event.function`` is the decorated
#: function's qualified name unless noted). The docs page renders this mapping.
EVENT_NAMES: Mapping[str, str] = MappingProxyType(
    {
        "timing.slow": "A call exceeded its slow-call threshold. Fields: seconds (float).",
        "retry.attempt_failed": (
            "An attempt failed and another will follow. Fields: attempt (int, 1-based), "
            "exception (BaseException, or None for a value rejected by retry_if_result), "
            "next_delay (float seconds before the next attempt), attempt_seconds (float or None, "
            "how long the attempt ran)."
        ),
        "retry.succeeded": (
            "The call finally succeeded. Fields: attempts (int, total made), "
            "attempt_seconds (float or None, the last attempt's duration)."
        ),
        "retry.budget_exhausted": (
            "A shared RetryBudget refused another retry; the call stops (retry.gave_up "
            "follows). Fields: attempts (int), exception (BaseException, or None when "
            "the last attempt returned a value rejected by retry_if_result)."
        ),
        "retry.gave_up": (
            "Attempts were exhausted. Fields: attempts (int), exception (BaseException, or "
            "None when the last attempt returned a value rejected by retry_if_result), "
            "attempt_seconds (float or None, the last attempt's duration)."
        ),
        "dead_letter.added": (
            "A failed item was saved to a DeadLetterStore. function is its source. "
            "Fields: error (str, the exception's type name)."
        ),
        "timeout.expired": "A call exceeded its time limit. Fields: seconds (float, the limit).",
        "circuit.state_changed": (
            "A circuit breaker moved between states. function is the breaker name. "
            "Fields: old (str), new (str): 'closed', 'open' or 'half_open'; a breaker "
            "with failure_rate or slow_call_rate adds failure_rate and slow_rate (float)."
        ),
        "circuit.rejected": (
            "A call was refused because the circuit is open. Fields: retry_after (float seconds)."
        ),
        "circuit.would_reject": (
            "Shadow mode: an open circuit would have refused this call, but it ran. "
            "Fields: retry_after (float seconds)."
        ),
        "rate_limit.rejected": (
            "A call was refused by a rate limiter. Fields: retry_after (float seconds)."
        ),
        "rate_limit.would_reject": (
            "Shadow mode: a rate limiter would have refused this call, but it ran. "
            "Fields: retry_after (float seconds)."
        ),
        "rate_limit.waited": (
            "A call was delayed by a rate limiter. Fields: seconds (float, time waited)."
        ),
        "throttle.skipped": "A call was skipped by throttle. No fields.",
        "cache.hit": "A cached value was returned. No fields.",
        "cache.miss": "No cached value; the function ran. No fields.",
        "cache.rejected": "A cache entry failed signature verification. Fields: reason (str).",
        "cache.evicted": "An entry left the cache. Fields: reason (str): 'lru' or 'ttl'.",
        "cache.stale": (
            "A stale value was served (stale-while-revalidate) and a background refresh "
            "started. No fields."
        ),
        "cache.refresh_failed": (
            "A background refresh failed; the stale value is kept. "
            "Fields: exception (BaseException)."
        ),
        "bulkhead.rejected": (
            "A call was refused because the bulkhead is full. Fields: active (int), waiting (int)."
        ),
        "bulkhead.would_reject": (
            "Shadow mode: the bulkhead was full and would have refused this call, but it ran. "
            "Fields: active (int), waiting (int)."
        ),
        "budget.would_exceed": (
            "Shadow mode: an LLM Budget limit would have been exceeded, but the call ran. "
            "Fields: scope (str), tokens (int), usd (float), limit_tokens (int or None), "
            "limit_usd (float or None)."
        ),
        "budget.soft_limit": (
            "An LLM Budget crossed its soft_ratio threshold in a scope. "
            "Fields: scope (str), tokens (int), usd (float), ratio (float)."
        ),
        "shadow.matched": (
            "A shadow_call candidate matched the primary result. "
            "Fields: primary_seconds (float), candidate_seconds (float)."
        ),
        "shadow.mismatch": (
            "A shadow_call candidate returned a different result than primary. "
            "Fields: primary_seconds (float), candidate_seconds (float)."
        ),
        "shadow.error": (
            "A shadow_call candidate raised or timed out. "
            "Fields: matched (bool), error (BaseException), seconds (float)."
        ),
        "mcp.tape_failed": (
            "Recording an MCP tool call to an AuditTape raised; the tool call itself was "
            "unaffected. function is the tool label. No fields."
        ),
        "periodic.run": (
            "A background run of a periodic function finished. function is its name. "
            "Fields: run (int, 1-based), seconds (float, how long it took)."
        ),
        "periodic.failed": (
            "A background run of a periodic function raised. Fields: run (int), "
            "exception (BaseException)."
        ),
        "adaptive.limit_changed": (
            "An AdaptiveLimiter changed its concurrency limit. function is the limiter name. "
            "Fields: old (int), new (int)."
        ),
        "adaptive.shed": (
            "An AdaptiveLimiter rejected a call over its limit (LoadShed). "
            "Fields: limit (int), in_flight (int)."
        ),
        "lifecycle.drain_started": "A shutdown drain began. Fields: items (int).",
        "lifecycle.item_done": (
            "One registered item finished draining. function is the item name. "
            "Fields: status (str): 'ok', 'error' or 'timeout'; seconds (float)."
        ),
        "lifecycle.drain_finished": (
            "A shutdown drain completed. Fields: ok (bool), seconds (float)."
        ),
        "genai.llm_call": (
            "A traced_llm call finished. function is the traced function. Fields: kind, "
            "run_id, step, tool, model, system, input_tokens, output_tokens, cost, latency "
            "(seconds), started (epoch seconds), status ('ok'/'error'), error_type, attempts "
            "(failed inner retry attempts or None); input/output/error only with content capture."
        ),
        "genai.tool_call": (
            "A traced_tool call finished. Same fields as genai.llm_call; tool is the tool name."
        ),
        "llm.fallback_served": (
            "A fallback_models chain returned an answer. function is the chain name. "
            "Fields: model (str, the entry that served, or 'cached'), index (int, -1 for "
            "the cached answer), failed (tuple of str, entries that failed first)."
        ),
        "llm.budget_exceeded": (
            "A Budget refused a call. Fields: budget (str), scope (str), tokens (int), "
            "usd (float), the spend so far."
        ),
        "llm.validation_failed": (
            "A validated() call's output failed validation. function is the wrapped function. "
            "Fields: attempt (int, 1-based), error (str, truncated)."
        ),
        "llm.repair_exhausted": (
            "A validated() call gave up. Fields: attempts (int), reason (str: 'max_repairs', "
            "'max_tokens' or 'budget')."
        ),
        "llm.cassette_recorded": (
            "A Cassette recorded one HTTP exchange. function is 'cassette'. "
            "Fields: status (int), key (str, the first 12 characters of the request key)."
        ),
        "backend.error": (
            "A shared backend (breaker state, window, quota, cache store, switch source) "
            "raised. function is the backend name. Fields: backend (str kind), operation "
            "(str), error (str, the exception class). The call then follows on_backend_error."
        ),
        "config.changed": (
            "A named policy was (re)loaded. function is the policy name. Fields: generation (int)."
        ),
        "config.rejected": (
            "A watched policy source could not be read or validated; the current policies "
            "stay. function is 'policies'. Fields: error (str, the exception class), message (str)."
        ),
        "rate_limit.key_overflow": "An SDK limiter reached its key limit. Fields: limit (int).",
        "http.host_evicted": "A local host guard was evicted. function is the host policy name.",
        "backend.recovered": (
            "A shared backend answered again after backend.error. Fields: backend (str)."
        ),
        "llm.stream_resumed": (
            "A resume_safe stream failed before any output and is reopened. function is "
            "the stream name. Fields: attempt (int, the attempt that failed), exception "
            "(BaseException), delay (float seconds before reopening)."
        ),
        "llm.stream_interrupted": (
            "A resume_safe stream failed after output started; StreamInterrupted is raised "
            "instead of replaying. Fields: chars (int, partial text length), tool_calls "
            "(int, completed tool calls), exception (BaseException)."
        ),
        "llm.prompt_cache_cold": (
            "A CacheGuard saw almost no prompt-cache hits across its calls. function is the "
            "guard name. Fields: calls (int), hit_rate (float), reasons (tuple of str)."
        ),
        "llm.prompt_cache_volatile": (
            "A CacheGuard found a value that changes per request (timestamp, UUID...) in "
            "the cached prompt prefix. Fields: kinds (tuple of str)."
        ),
        "chaos.injected": (
            "A python_wrap.chaos rule injected a fault. function is the fault point name. "
            "Fields: kind (str): 'latency', 'exception' or 'result'; point (str); "
            "pattern (str, the matching rule)."
        ),
        "agent.run.start": (
            "An agent run (RunGuard / agent_run) began. function is the guard name. "
            "Fields: run_id (str), parent_id (str, or None for a top-level run)."
        ),
        "agent.run.step": (
            "A step was admitted into an agent run. function is the guard name. "
            "Fields: run_id (str), step (int, 1-based), kind (str: 'tool', 'llm', ...), "
            "tool (str, the tool or step name)."
        ),
        "agent.run.end": (
            "An agent run finished. function is the guard name. Fields: run_id (str), "
            "steps (int), seconds (float), error (str exception class name, or None)."
        ),
        "tool.call": (
            "An agent tool is about to run (not a replay or dry run). function is the tool "
            "name. Fields: run_id (str or None)."
        ),
        "tool.denied": (
            "A tool call was refused. function is the tool name. Fields: run_id (str or "
            "None), reason (str): 'unknown', 'denied', 'read_only', 'approval_denied' or "
            "'approval_timeout'."
        ),
        "tool.replayed": (
            "A tool call matched a stored idempotency key; the stored result was returned "
            "without running. function is the tool name. Fields: run_id (str or None)."
        ),
        "tool.dry_run": (
            "A write tool was skipped in a dry run. function is the tool name. "
            "Fields: run_id (str or None)."
        ),
        "tool.effect_unknown": (
            "An EffectLedger found a side effect whose outcome is unknown (a crash, a "
            "store failure, a timeout or cancellation, or a lost result). function is the "
            "tool name. Fields: run_id (str or None), reason (str): 'crashed', "
            "'uncertain' or 'result_lost'."
        ),
        "tool.effect_resolved": (
            "An EffectLedger's on_unknown hook resolved an unknown effect with a result. "
            "function is the tool name. Fields: run_id (str or None)."
        ),
        "mcp.cancelled": (
            "An in-flight MCP tool call was cancelled because the current CancelToken "
            "fired. function is 'mcp:<server>'. No extra fields."
        ),
    }
)


def subscribe(listener: Listener) -> Callable[[], None]:
    """Register ``listener`` to receive every `Event`.

    Listeners run synchronously in the thread that triggered the event, so keep them
    fast. An exception raised by a listener is logged and swallowed; it never reaches the
    decorated function. Subscribing the same callable twice delivers each event twice.

    Args:
        listener: Callable taking one `Event`.

    Returns:
        A function that removes this registration. Calling it again does nothing.

    Example:
        >>> seen = []
        >>> unsubscribe = subscribe(seen.append)
        >>> unsubscribe()
    """
    with _core.listeners_lock:
        _core.listeners.append(listener)
    removed = False

    def unsubscribe() -> None:
        nonlocal removed
        with _core.listeners_lock:
            if removed:
                return
            removed = True
            # ``emit`` iterates over a tuple snapshot, so deleting in place is safe.
            for i, item in enumerate(_core.listeners):
                if item is listener:
                    del _core.listeners[i]
                    break

    return unsubscribe


@contextmanager
def listening(listener: Listener) -> Iterator[Listener]:
    """Subscribe ``listener`` for the duration of a ``with`` block.

    Args:
        listener: Callable taking one `Event`.

    Yields:
        The listener, so ``with listening(events.append) as handler`` works.

    Example:
        >>> events = []
        >>> with listening(events.append):
        ...     pass
    """
    unsubscribe = subscribe(listener)
    try:
        yield listener
    finally:
        unsubscribe()


def filter_events(prefix: str | tuple[str, ...], listener: Listener) -> Listener:
    """Wrap ``listener`` so it only receives events whose name starts with ``prefix``.

    Args:
        prefix: A name prefix such as ``"retry."``, or a tuple of prefixes.
        listener: The listener to call for matching events.

    Returns:
        A new listener; pass it to `subscribe`.

    Example:
        >>> retries = []
        >>> unsubscribe = subscribe(filter_events("retry.", retries.append))
        >>> unsubscribe()
    """

    def filtered(event: Event) -> None:
        if event.name.startswith(prefix):
            listener(event)

    return filtered
