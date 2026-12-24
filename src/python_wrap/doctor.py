"""Explain and lint resilience stacks: which layers wrap a function, and what is risky.

`explain` describes a `Policy` (or anything `doctor` accepts); `doctor` walks the layers
of an already decorated function through ``__wrapped__``. Both return a `Report` whose
`findings` flag the combinations that usually cause production incidents: retries
without a per-attempt timeout, retries of non-idempotent operations, unbounded retries,
timeouts longer than the whole retry budget, memoized methods keyed on ``self`` with no
bound (PW011), shared caches on plain pickle (PW026), LLM calls without a spend budget or
timeout (PW013-PW015), SDK retries under a python-wrap retry and retried streams without
``resume_safe`` (PW018-PW019), layers stacked out of the canonical order
(`python_wrap.policy.ROLES`) and, with ``multiprocess=True``, limits that are enforced
separately in every worker process.

Nothing is called: only configuration attributes are read.

Command line::

    python -m python_wrap doctor package.module:function [--non-idempotent] [--multiprocess]
        [--format text|json|sarif]
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import itertools
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from python_wrap.policy import ROLES, Policy

__all__ = [
    "Finding",
    "Layer",
    "Report",
    "doctor",
    "explain",
    "init_policies_toml",
    "main",
    "reports_to_sarif",
]

_LAYER_ATTR = "__python_wrap_layer__"

_SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
_SARIF_INFO_URI = "https://github.com/LitePy/PythonWrap"

_RULE_METADATA: dict[str, tuple[str, str]] = {
    "PW001": ("error", "Retry has neither max_attempts nor max_time."),
    "PW002": ("error", "Retry wraps a non-idempotent operation."),
    "PW003": ("warning", "Retry catches every Exception without retry_if."),
    "PW004": ("warning", "Retry without a per-attempt timeout."),
    "PW005": ("warning", "Per-attempt timeout is not shorter than retry max_time."),
    "PW006": ("warning", "Resilience layers are stacked out of canonical order."),
    "PW007": ("warning", "Stack has duplicate retry or circuit breaker layers."),
    "PW008": ("warning", "Retry has no RetryBudget."),
    "PW009": ("warning", "Sync timeout cannot preemptively stop work in this environment."),
    "PW010": ("warning", "Sync SIGALRM timeout conflicts with an existing SIGALRM handler."),
    "PW011": ("warning", "Unbounded memoize on a method keys the cache on self."),
    "PW012": ("warning", "Per-process limit has no shared backend under multiprocess execution."),
    "PW016": ("error", "Side-effect tool is retried without deduplication."),
    "PW017": ("warning", "Agent run has no RunGuard limits."),
    "PW022": ("warning", "Shared-store memoize key includes unannotated or unstable types."),
    "PW024": ("warning", "Retry has no backoff or jitter."),
    "PW025": ("warning", "Retry catches every Exception with no retry_if or retry_if_result."),
    "PW026": ("warning", "Shared-store memoize uses plain pickle serialization."),
}


@dataclass(frozen=True)
class Layer:
    """One decorator in a stack, outermost first.

    Attributes:
        role: Its role in `ROLES` (``"retry"``, ``"breaker"``...), or ``"outer"``,
            ``"inner"`` or ``"unknown"`` for decorators python-wrap cannot classify.
        settings: The configuration that matters for the checks (never secrets or
            client objects).
    """

    role: str
    settings: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this layer."""
        return {
            "role": self.role,
            "settings": {str(key): _json_safe(value) for key, value in self.settings.items()},
        }

    def __str__(self) -> str:
        shown = ", ".join(
            f"{key}={_fmt(value)}"
            for key, value in self.settings.items()
            if value is not None and value is not False
        )
        return f"{self.role}({shown})" if shown else self.role


@dataclass(frozen=True)
class Finding:
    """A problem `doctor` found.

    Attributes:
        code: Stable identifier such as ``"PW001"`` (listed in the docs).
        severity: ``"error"`` (almost certainly wrong) or ``"warning"`` (review it).
        message: What is wrong and how to fix it.
    """

    code: str
    severity: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this finding."""
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
        }

    def __str__(self) -> str:
        return f"{self.severity.upper()} {self.code}: {self.message}"


@dataclass(frozen=True)
class Report:
    """The layers of a stack and the findings about it.

    Attributes:
        target: What was inspected (policy or function name).
        layers: Layers outermost first.
        findings: Problems, errors first.
    """

    target: str
    layers: tuple[Layer, ...]
    findings: tuple[Finding, ...]
    location: tuple[str, int] | None = None

    @property
    def ok(self) -> bool:
        """True when no finding has severity ``"error"``."""
        return not any(item.severity == "error" for item in self.findings)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary for this report."""
        data: dict[str, Any] = {
            "target": self.target,
            "ok": self.ok,
            "layers": [layer.to_dict() for layer in self.layers],
            "findings": [finding.to_dict() for finding in self.findings],
        }
        if self.location is not None:
            data["location"] = {"file": self.location[0], "line": self.location[1]}
        return data

    def to_sarif(self) -> dict[str, Any]:
        """Return a SARIF 2.1.0 log dictionary for this report."""
        return reports_to_sarif([self])

    def __str__(self) -> str:
        lines = [f"{self.target}:"]
        lines += [f"  {index}. {layer}" for index, layer in enumerate(self.layers, 1)]
        if not self.layers:
            lines.append("  (no python-wrap layers)")
        lines += [f"  {finding}" for finding in self.findings] or ["  no findings"]
        return "\n".join(lines)


def _fmt(value: Any) -> str:
    if isinstance(value, type):
        return value.__name__
    if isinstance(value, tuple):
        return "(" + ", ".join(_fmt(item) for item in value) + ")"
    if isinstance(value, float):
        return f"{value:g}"
    return repr(value)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, type):
        return value.__name__
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_safe(item) for item in value]
    return repr(value)


def _location(func: Any) -> tuple[str, int] | None:
    """Return ``(file_path, start_line)`` for a function when source is available."""
    try:
        unwrapped = inspect.unwrap(func)
        path = inspect.getsourcefile(unwrapped)
        if not path:
            return None
        _, line = inspect.getsourcelines(unwrapped)
    except (OSError, TypeError, ValueError):
        return None
    return (path, line)


def _sarif_level(severity: str) -> str:
    level = severity.lower()
    if level in {"error", "warning", "note"}:
        return level
    if level == "info":
        return "note"
    return "warning"


def _sarif_uri(path: str) -> str:
    candidate = Path(path)
    try:
        return candidate.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except (OSError, ValueError):
        return candidate.as_posix()


def reports_to_sarif(reports: Sequence[Report]) -> dict[str, Any]:
    """Convert one or more `Report` objects into a SARIF 2.1.0 log dictionary."""
    from python_wrap import __version__

    rules_by_id: dict[str, dict[str, Any]] = {
        code: {
            "id": code,
            "shortDescription": {"text": description},
            "defaultConfiguration": {"level": _sarif_level(level)},
        }
        for code, (level, description) in _RULE_METADATA.items()
    }
    results: list[dict[str, Any]] = []
    for report in reports:
        if report.location is not None:
            file_path, line = report.location
            location: dict[str, Any] = {
                "physicalLocation": {
                    "artifactLocation": {"uri": _sarif_uri(file_path)},
                    "region": {"startLine": line},
                },
                "logicalLocations": [
                    {"fullyQualifiedName": report.target, "kind": "function"},
                ],
            }
        else:
            location = {
                "logicalLocations": [
                    {"fullyQualifiedName": report.target},
                ],
            }
        for finding in report.findings:
            level = _sarif_level(finding.severity)
            if finding.code not in rules_by_id:
                rules_by_id[finding.code] = {
                    "id": finding.code,
                    "shortDescription": {"text": finding.message.split(":", 1)[0]},
                    "defaultConfiguration": {"level": level},
                }
            results.append(
                {
                    "ruleId": finding.code,
                    "level": level,
                    "message": {"text": f"{report.target}: {finding.message}"},
                    "locations": [location],
                }
            )
    return {
        "$schema": _SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "python-wrap",
                        "version": __version__,
                        "informationUri": _SARIF_INFO_URI,
                        "rules": [rules_by_id[code] for code in sorted(rules_by_id)],
                    }
                },
                "results": results,
            }
        ],
    }


def _layer(obj: Any, role: str | None = None) -> Layer:
    """Describe one decorator object or one wrapper function."""
    from python_wrap.adaptive import AdaptiveLimiter
    from python_wrap.bulkhead import Bulkhead
    from python_wrap.circuit import CircuitBreaker
    from python_wrap.concurrency import RateLimiter, Timeout

    tagged = getattr(obj, _LAYER_ATTR, None)
    if isinstance(tagged, tuple) and len(tagged) == 2:
        kind, value = tagged
        if isinstance(value, Mapping):
            return Layer(role or kind, dict(value))
        obj = value
    if isinstance(obj, Timeout):
        settings: dict[str, Any] = {"seconds": obj.seconds}
        if obj.use_signals is not None:
            settings["use_signals"] = obj.use_signals
        return Layer(role or "timeout", settings)
    if isinstance(obj, CircuitBreaker):
        return Layer(
            role or "breaker",
            {
                "name": obj.name,
                "failure_threshold": obj.failure_threshold,
                "recovery_timeout": obj.recovery_timeout,
                "shared": obj.backend is not None,
            },
        )
    if isinstance(obj, Bulkhead):
        return Layer(
            role or "bulkhead",
            {
                "max_concurrent": obj.max_concurrent,
                "shared": obj._shared is not None,
                "timeout": obj.timeout,
                "max_waiting": obj.max_waiting,
            },
        )
    if isinstance(obj, RateLimiter):
        return Layer(
            role or "limiter",
            {"name": obj.name, "shared": obj._backend is not None, "block": obj.block},
        )
    if isinstance(obj, AdaptiveLimiter):
        return Layer(role or "adaptive", {"name": obj.name, "shared": False})
    if callable(getattr(obj, "cache_info", None)):
        return Layer(role or "cache", _cache_settings(obj))
    return Layer(role or "unknown", {"decorator": getattr(obj, "__qualname__", type(obj).__name__)})


def _preemptive(use_signals: Any) -> bool:
    """True if a sync timeout with this ``use_signals`` setting can stop work here."""
    from python_wrap.timeouts import _signals_usable

    return use_signals is not False and _signals_usable()


def _loose_parameters(func: Any) -> list[str]:
    """Parameters whose values may be dicts or sets, or that have no annotation."""
    import typing

    try:
        hints = typing.get_type_hints(func)
        params = inspect.signature(func).parameters
    except (NameError, TypeError, ValueError):
        return []
    loose = []
    for name, param in params.items():
        if name in {"self", "cls"} or param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        hint = hints.get(name)
        text = "" if hint is None else repr(hint)
        if hint is None or any(t in text for t in ("dict", "Dict", "set", "Set", "Mapping")):
            loose.append(name)
    return loose


def _cache_settings(obj: Any) -> dict[str, Any]:
    """What PW011 needs about a `memoize` wrapper: does ``self`` key an unbounded cache?"""
    read = getattr(obj, "cache_parameters", None)
    if not callable(read):
        return {}
    try:
        params = read()
        names = list(inspect.signature(getattr(obj, "__wrapped__", obj)).parameters)
    except (TypeError, ValueError):
        return {}
    bounded = (
        params.get("maxsize") is not None
        or params.get("ttl") is not None
        or params.get("store") is not None
    )
    self_in_key = bool(names) and names[0] == "self" and not params.get("per_instance")
    store = params.get("store")
    # A store may wrap the Redis adapter (ThreadedStore keeps it in `.store`).
    plain = bool(
        getattr(store, "implicit_pickle", False)
        or getattr(getattr(store, "store", None), "implicit_pickle", False)
    )
    return {
        "self_in_key": self_in_key and params.get("key") is None,
        "bounded": bounded,
        "implicit_pickle": plain,
        "unstable_key": params.get("store") is not None
        and params.get("key") is None
        and _loose_parameters(getattr(obj, "__wrapped__", obj)),
    }


# Layers whose limit is state: without a shared backend each process keeps its own.
_PER_PROCESS_STATE = {
    "breaker": "its failure count and open/closed state",
    "bulkhead": "its concurrency cap",
    "limiter": "its rate limit",
    "adaptive": "its adaptive concurrency limit",
}


def _check_processes(layers: Sequence[Layer]) -> list[Finding]:
    """PW012: limits that every worker process enforces on its own."""
    found: list[Finding] = []
    for layer in layers:
        what = _PER_PROCESS_STATE.get(layer.role)
        if what is None or layer.settings.get("shared"):
            continue
        label = layer.settings.get("name")
        title = f"{layer.role} {label!r}" if label else layer.role
        found.append(
            Finding(
                "PW012",
                "warning",
                f"{title} keeps {what} in this process only: under a process pool "
                "(gunicorn/uvicorn workers, Celery prefork, ProcessPoolExecutor) every "
                "worker enforces it separately, so N workers allow N times the configured "
                "limit and each discovers an outage on its own. Give it a shared backend "
                "(RedisBreakerState/SQLiteBreakerState, a lease backend, a Redis window) "
                "or size the limit per worker on purpose.",
            )
        )
    return found


def _check(
    layers: Sequence[Layer], idempotent: bool, multiprocess: bool = False
) -> tuple[Finding, ...]:
    found: list[Finding] = _check_processes(layers) if multiprocess else []
    roles = [layer.role for layer in layers]
    retries = [layer for layer in layers if layer.role == "retry"]
    timeouts = [layer for layer in layers if layer.role == "timeout"]
    for layer in retries:
        settings = layer.settings
        attempts, max_time = settings.get("max_attempts"), settings.get("max_time")
        if settings.get("backoff") == 1 or not settings.get("jitter"):
            found.append(
                Finding(
                    "PW024",
                    "warning",
                    "retry has no backoff or jitter: callers that fail together retry "
                    "together, and under --multiprocess every worker does, which can overload "
                    "a recovering dependency. Use backoff=2, jitter='full'.",
                )
            )
        if attempts is None and max_time is None:
            found.append(
                Finding(
                    "PW001",
                    "error",
                    "retry has neither max_attempts nor max_time: it retries forever. "
                    "Set max_attempts=, max_time= or both.",
                )
            )
        if not idempotent:
            found.append(
                Finding(
                    "PW002",
                    "error",
                    "retry wraps a non-idempotent operation: a retried POST/charge/send can "
                    "run twice. Remove the retry, or make the call idempotent (for example "
                    "with an Idempotency-Key) and then explain it with idempotent=True.",
                )
            )
        on = settings.get("on")
        broad = on in (Exception, BaseException) or (
            isinstance(on, tuple) and (Exception in on or BaseException in on)
        )
        if broad and not settings.get("retry_if"):
            found.append(
                Finding(
                    "PW003",
                    "warning",
                    "retry catches every Exception: programming errors (TypeError, KeyError) "
                    "are retried too. Narrow on= or add retry_if=, for example db_transient.",
                )
            )
        if broad and not (settings.get("retry_if") or settings.get("retry_if_result")):
            found.append(
                Finding(
                    "PW025",
                    "warning",
                    "retry on every Exception with no retry_if= or retry_if_result=: programming "
                    "errors and non-transient failures are retried. Narrow on= or add a "
                    "predicate, for example retry_if=db_transient.",
                )
            )
        if not settings.get("budget"):
            found.append(
                Finding(
                    "PW008",
                    "warning",
                    "retry has no RetryBudget: during an outage every caller multiplies load "
                    "by max_attempts. Pass budget=RetryBudget(...) or configure(retry=...).",
                )
            )
    if any(
        layer.settings.get("sync") and not _preemptive(layer.settings.get("use_signals"))
        for layer in timeouts
    ):
        found.append(
            Finding(
                "PW009",
                "warning",
                "timeout wraps a sync function but cannot stop it preemptively here (not the "
                "main thread, no SIGALRM, or use_signals=False): the caller gets "
                "TimeoutExpired while the function keeps running, so side effects may "
                "continue. Poll python_wrap.checkpoint() / cancel_requested() inside the "
                "function, or use async code.",
            )
        )
    if any(
        layer.settings.get("sync") and _preemptive(layer.settings.get("use_signals"))
        for layer in timeouts
    ):
        from python_wrap.timeouts import foreign_alarm_state

        conflict = foreign_alarm_state()
        if conflict is not None:
            found.append(
                Finding(
                    "PW010",
                    "warning",
                    f"timeout will use SIGALRM but {conflict}: signal timers are "
                    "process-wide, so the other alarm may be delayed or misrouted. Use "
                    "use_signals=False, or move the other alarm elsewhere.",
                )
            )
    if retries and not timeouts:
        found.append(
            Finding(
                "PW004",
                "warning",
                "retry without a timeout: one hung attempt blocks the caller forever and "
                "the retry never runs. Add timeout=timeout(seconds).",
            )
        )
    if retries and timeouts:
        budget = retries[0].settings.get("max_time")
        limit = timeouts[-1].settings.get("seconds")
        if isinstance(budget, (int, float)) and isinstance(limit, (int, float)) and limit >= budget:
            found.append(
                Finding(
                    "PW005",
                    "warning",
                    f"the per-attempt timeout ({limit:g}s) is not shorter than the retry "
                    f"max_time ({budget:g}s): a single slow attempt uses the whole budget, "
                    "so there is never a second try.",
                )
            )
    known = [role for role in roles if role in ROLES]
    for earlier, later in itertools.pairwise(known):
        if ROLES.index(earlier) > ROLES.index(later):
            found.append(
                Finding(
                    "PW006",
                    "warning",
                    f"{earlier} is outside {later}; the canonical order puts {later} outside "
                    f"{earlier} ({' > '.join(ROLES)}). Use policy(...) to get the order right.",
                )
            )
    if roles.count("breaker") > 1 or roles.count("retry") > 1:
        found.append(
            Finding(
                "PW007",
                "warning",
                "the stack has more than one retry or breaker layer: attempts multiply "
                "(3 x 3 = 9 calls) and failures are counted twice.",
            )
        )
    for layer in layers:
        if (
            layer.role == "cache"
            and layer.settings.get("self_in_key")
            and not layer.settings.get("bounded")
        ):
            found.append(
                Finding(
                    "PW011",
                    "warning",
                    "memoize on a method keys the cache on `self` with no maxsize or ttl: "
                    "every instance it has seen stays alive and its entries are never "
                    "dropped. Use per_instance=True (weak references), set maxsize= or "
                    "ttl=, or pass key= without `self`.",
                )
            )
    for layer in layers:
        loose = layer.settings.get("unstable_key")
        if layer.role == "cache" and loose:
            found.append(
                Finding(
                    "PW022",
                    "warning",
                    f"memoize with a shared store builds its key from {', '.join(loose)}, "
                    "which are unannotated or may be dicts or sets. Equal values are keyed "
                    "the same in every process, but an object without a stable form raises "
                    "TypeError at call time: pass key= if an argument is not plain data.",
                )
            )
    for layer in layers:
        if layer.role == "cache" and layer.settings.get("implicit_pickle"):
            found.append(
                Finding(
                    "PW026",
                    "warning",
                    "memoize uses a shared store with plain pickle: anyone who can write the "
                    "cache namespace can run code in every process that reads it. Pass "
                    "dumps=/loads= (for example json_codec()), or configure(cache_codec='json') "
                    "for every store. JSON is the default when no codec is configured.",
                )
            )
    found += _check_agents(layers, retries)
    from python_wrap.llm import doctor_findings as _llm_findings

    found += _llm_findings(layers)
    from python_wrap.mcp_guard import doctor_findings as _tool_call_findings

    found += _tool_call_findings(layers)
    from python_wrap.adapters._sdk import doctor_findings as _sdk_findings

    found += _sdk_findings(layers)
    found.sort(key=lambda item: (item.severity != "error", item.code))
    return tuple(found)


def _check_agents(layers: Sequence[Layer], retries: Sequence[Layer]) -> list[Finding]:
    """PW016 (retried side-effect tool without idempotency) and PW017 (unbounded run)."""
    found: list[Finding] = []
    for layer in layers:
        settings = layer.settings
        if (
            layer.role == "tool"
            and retries
            and not settings.get("read_only")
            and not settings.get("idempotent")
        ):
            found.append(
                Finding(
                    "PW016",
                    "error",
                    f"tool {settings.get('name')!r} has side effects and is retried, but "
                    "deduplication is off (idempotent_key=False): a retried or replayed "
                    "call runs twice. Drop idempotent_key=False (or pass a key function), "
                    "or declare read_only=True if the tool has no side effects.",
                )
            )
        if layer.role == "agent_run" and not any(
            settings.get(name) for name in ("max_steps", "max_seconds", "max_repeats")
        ):
            found.append(
                Finding(
                    "PW017",
                    "warning",
                    "agent run with tools but no RunGuard limits: a model that keeps "
                    "calling tools loops forever. Set max_steps=, max_seconds= and "
                    "max_repeats= on the RunGuard / agent_run.",
                )
            )
    return found


def explain(target: Any, *, idempotent: bool = True, multiprocess: bool = False) -> Report:
    """Describe a `Policy` (or a decorated function) and lint its configuration.

    Args:
        target: A `Policy`, or a function decorated with python-wrap decorators (then
            this is the same as `doctor`).
        idempotent: Whether the protected operation is safe to repeat. Pass False for
            payments, emails, non-idempotent POSTs: any retry layer is then an error.
        multiprocess: Whether the code runs in several worker processes (prefork web
            servers, Celery prefork, process pools). Breakers, bulkheads and rate
            limiters without a shared backend then get a PW012 warning: per-worker
            state is the default.

    Returns:
        A `Report`; ``str(report)`` is a readable summary and ``report.ok`` is False
        when an error was found.

    Example:
        ```python
        from python_wrap import policy, retry
        from python_wrap.doctor import explain

        risky = policy(retry=retry(max_attempts=3, on=ConnectionError), name="charge")
        report = explain(risky, idempotent=False)
        assert not report.ok
        assert [f.code for f in report.findings][:1] == ["PW002"]
        ```
    """
    from python_wrap.agents import RunGuard, ToolRegistry

    if isinstance(target, (RunGuard, ToolRegistry)):
        report: Report = target._explain(idempotent=idempotent, multiprocess=multiprocess)
        return report
    if not isinstance(target, Policy):
        return doctor(target, idempotent=idempotent, multiprocess=multiprocess)
    layers: list[Layer] = [_layer(item, "outer") for item in target._outer]
    for role in ROLES:
        layers += [_layer(item, role) for item in target._roles.get(role, ())]
    layers += [_layer(item, "inner") for item in target._inner]
    # Reclassify outer/inner decorators python-wrap recognises: that is where a
    # misordered breaker or retry hides.
    layers = [
        _layer(item, None) if layer.role in {"outer", "inner"} else layer
        for layer, item in zip(layers, target._layers(), strict=True)
    ]
    return Report(
        target.name or repr(target), tuple(layers), _check(layers, idempotent, multiprocess)
    )


def doctor(
    func: Callable[..., Any], *, idempotent: bool = True, multiprocess: bool = False
) -> Report:
    """Walk a decorated function's ``__wrapped__`` chain and lint the layers found.

    Only python-wrap layers are listed (plain ``functools.wraps`` decorators are
    skipped), outermost first.

    Args:
        func: The decorated function (or bound method).
        idempotent: See `explain`.
        multiprocess: See `explain`.

    Returns:
        A `Report`.

    Example:
        ```python
        from python_wrap import retry, timeout
        from python_wrap.doctor import doctor

        @retry(max_attempts=3, on=ConnectionError)
        @timeout(2)
        def fetch() -> str:
            return "ok"

        report = doctor(fetch)
        assert [layer.role for layer in report.layers] == ["retry", "timeout"]
        assert report.ok
        ```
    """
    start: Any = getattr(func, "__func__", func)
    current: Any = start
    name = getattr(current, "__qualname__", repr(current))
    layers: list[Layer] = []
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if hasattr(current, _LAYER_ATTR):
            layers.append(_layer(current))
        elif callable(getattr(current, "cache_info", None)):
            layers.append(Layer("cache", _cache_settings(current)))
        current = getattr(current, "__wrapped__", None)
    return Report(
        name,
        tuple(layers),
        _check(layers, idempotent, multiprocess),
        location=_location(start),
    )


_POLICY_SNIPPETS: dict[str, str] = {
    "web": """\
[tool.python-wrap.policies.upstream]
timeout = 5.0

[tool.python-wrap.policies.upstream.retry]
max_attempts = 3
delay = 0.2

[tool.python-wrap.policies.upstream.breaker]
failure_threshold = 5
recovery_timeout = 30.0
""",
    "celery": """\
[tool.python-wrap.policies.task]
timeout = 60.0

[tool.python-wrap.policies.task.retry]
max_attempts = 5
delay = 1.0

[tool.python-wrap.policies.task.bulkhead]
max_concurrent = 8
""",
    "llm": """\
[tool.python-wrap.policies.llm]
timeout = 60.0

[tool.python-wrap.policies.llm.retry]
max_attempts = 4
delay = 1.0

[tool.python-wrap.policies.llm.limiter]
calls = 50
period = 60.0
""",
}
_PROFILE_ALIASES = {"fastapi": "web"}


def init_policies_toml(profile: str = "web") -> str:
    """A starter ``[tool.python-wrap.policies]`` snippet for ``pyproject.toml``.

    Args:
        profile: ``"web"`` (alias ``"fastapi"``), ``"celery"``, ``"llm"`` or ``"all"``.

    Raises:
        ValueError: For an unknown profile.
    """
    name = _PROFILE_ALIASES.get(profile, profile)
    if name == "all":
        return "\n".join(_POLICY_SNIPPETS.values())
    if name not in _POLICY_SNIPPETS:
        raise ValueError(f"unknown profile {profile!r}; use web, fastapi, celery, llm or all")
    return _POLICY_SNIPPETS[name]


def _resolve(spec: str) -> Any:
    module_name, _, attr = spec.partition(":")
    if not attr:
        raise SystemExit(f"expected module:attribute, got {spec!r}")
    obj: Any = importlib.import_module(module_name)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m python_wrap doctor TARGET...``: print reports; exit 1 on any error."""
    parser = argparse.ArgumentParser(
        prog="python -m python_wrap doctor",
        description="Explain python-wrap resilience stacks and flag risky combinations.",
    )
    parser.add_argument("targets", nargs="*", help="module:attribute of a policy or function")
    parser.add_argument(
        "--non-idempotent",
        action="store_true",
        help="treat the targets as unsafe to repeat (any retry is an error)",
    )
    parser.add_argument(
        "--multiprocess",
        action="store_true",
        help="the targets run in several worker processes (flag limits kept per process)",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 on warnings too")
    parser.add_argument(
        "--format",
        choices=("text", "json", "sarif"),
        default="text",
        help="output format: text (default), json, or sarif (SARIF 2.1.0)",
    )
    parser.add_argument(
        "--init",
        nargs="?",
        const="web",
        metavar="PROFILE",
        help="print a starter [tool.python-wrap.policies] snippet (web, fastapi, celery, llm, "
        "all) and exit",
    )
    args = parser.parse_args(argv)
    if args.init is not None:
        try:
            print(init_policies_toml(args.init), end="")
        except ValueError as exc:
            parser.error(str(exc))
        return 0
    if not args.targets:
        parser.error("the following arguments are required: targets")
    if "" not in sys.path:
        sys.path.insert(0, "")
    status = 0
    reports: list[Report] = []
    for spec in args.targets:
        report = explain(
            _resolve(spec), idempotent=not args.non_idempotent, multiprocess=args.multiprocess
        )
        reports.append(report)
        if not report.ok or (args.strict and report.findings):
            status = 1
    if args.format == "text":
        for report in reports:
            print(report)
    elif args.format == "json":
        print(
            json.dumps(
                {"ok": status == 0, "reports": [report.to_dict() for report in reports]},
                indent=2,
            )
        )
    else:
        print(json.dumps(reports_to_sarif(reports), indent=2))
    return status
