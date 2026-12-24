"""python-wrap: everyday Python decorators that just work.

Every decorator works on plain functions, ``async def`` functions and methods, keeps
the wrapped signature for type checkers, and never configures logging for you.

Testing helpers live in ``python_wrap.testing`` and the event catalogue in
``python_wrap.events``; they are not re-exported here.
"""

from __future__ import annotations

import logging
import sys
from importlib import import_module
from types import ModuleType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from .adaptive import (
        AdaptiveLimiter,
        LoadShed,
        PerKeyLimiter,
        per_key,
    )
    from .aio import (
        RaceFailed,
        SettledItem,
        SettledResult,
        amap_iter,
        gather_limit,
        gather_settled,
        map_async,
        race,
        run_sync,
    )
    from .alerts import (
        WebhookAlerter,
    )
    from .async_cache import (
        AsyncCacheStore,
        AsyncMemoryStore,
        AsyncRedisStore,
        ThreadedStore,
        amemoize,
    )
    from .batching import (
        AsyncBatched,
        Batched,
        batch_calls,
    )
    from .buffering import (
        AsyncBuffered,
        Buffered,
        BufferStats,
        buffered,
    )
    from .bulkhead import (
        Bulkhead,
        Limited,
        limit_concurrency,
    )
    from .caching import (
        CachedProperty,
        CacheInfo,
        CacheStore,
        Memoized,
        Once,
        ainvalidate_tags,
        cache,
        cached_property,
        invalidate,
        invalidate_tags,
        memoize,
        once,
    )
    from .circuit import (
        CircuitBreaker,
        CircuitProtected,
        CircuitState,
        CircuitStats,
        circuit_breaker,
    )
    from .concurrency import (
        AsyncDebounced,
        CancelToken,
        Debounced,
        RateLimiter,
        SignalTimerConflictWarning,
        Timeout,
        cancel_requested,
        checkpoint,
        current_token,
        debounce,
        limiter_of,
        rate_limit,
        run_in_thread,
        singleflight,
        throttle,
        timeout,
    )
    from .config import (
        configure,
        configured,
        get_config,
        reset_config,
    )
    from .coordination import (
        AlreadyRunning,
        AsyncRedisLock,
        AsyncRedisSemaphore,
        Lease,
        LeaseLost,
        LocalLease,
        PgAdvisoryLock,
        RedisLock,
        RedisSemaphore,
        SqlAppLock,
        single_instance,
    )
    from .credentials import (
        Expiring,
        expiring,
    )
    from .deadline import (
        Deadline,
        deadline,
    )
    from .devtools import (
        compose,
        deprecate,
        mock_data,
        no_debug,
        wrap_methods,
    )
    from .errors import (
        ArgumentTypeError,
        BatchError,
        BulkheadFull,
        CircuitOpenError,
        PythonWrapError,
        RateLimitExceeded,
        TimeoutExpired,
        ValidationError,
    )
    from .events import (
        listening,
        subscribe,
    )
    from .health import (
        HealthRegistry,
        health,
    )
    from .hedging import (
        hedge,
    )
    from .http import (
        HttpRetryPolicy,
    )
    from .idempotency import (
        MemoryResultStore,
        SqlResultStore,
        idempotent,
    )
    from .lifecycle import (
        ShutdownError,
        ShutdownManager,
        ShutdownReport,
        shutdown,
    )
    from .local_state import (
        SQLiteBreakerState,
    )
    from .logs import (
        DEFAULT_REDACT,
        AuditRecord,
        ContextFilter,
        audit,
        bind,
        current_log_context,
        log_args,
        log_context,
        log_return,
        loguru_patcher,
        structlog_processor,
        trace,
        unbind,
    )
    from .mcp_guard import (
        mcp_guard,
    )
    from .metrics import (
        CallStats,
        Counted,
        count_calls,
    )
    from .periodic import (
        AsyncPeriodic,
        Periodic,
        periodic,
    )
    from .policies import (
        PolicyRegistry,
        policies,
        resilient,
    )
    from .policy import (
        Policy,
        policy,
    )
    from .predicates import (
        Predicate,
        db_transient,
        error_code,
        in_cause_chain,
        message_contains,
        mysql_transient,
        postgres_transient,
        sqlserver_transient,
        sqlstate,
    )
    from .processing import (
        BatchResult,
        MemoryCheckpoint,
        Outcome,
        RedisCheckpoint,
        aprocess_batches,
        process_batches,
    )
    from .quotas import (
        AsyncRedisWindow,
        Quota,
        QuotaExhausted,
        RedisWindow,
        shared_rate_limit,
    )
    from .redaction import (
        is_sensitive,
        redact,
    )
    from .retry import (
        Attempt,
        AttemptRecord,
        RetryBudget,
        RetryBudgetStats,
        Retrying,
        RetryState,
        RetryStats,
        attempt_history,
        fallback,
        http_status,
        retry,
        retry_after_header,
        retry_on_exception,
        retry_stats,
        retrying,
        suppress,
    )
    from .shadow import (
        ShadowDiff,
        shadow_call,
    )
    from .shared import (
        AsyncRedisBreakerState,
        RedisBreakerState,
    )
    from .slow import (
        timed,
    )
    from .state import (
        INJECTED,
        Transaction,
        current_transaction,
        require_transaction,
        revert_on_failure,
        transactional,
    )
    from .stores import (
        RedisStore,
    )
    from .streaming import (
        apaginate,
        iter_timeout,
        paginate,
        retry_iter,
    )
    from .switches import (
        EnvSource,
        FeatureDisabled,
        RedisSource,
        switch,
    )
    from .timing import (
        BenchmarkResult,
        MemoryRecord,
        TimingRecord,
        benchmark,
        benchmark_async,
        measure_memory,
        profile,
        timing,
    )
    from .validation import (
        check_type,
        enforce_types,
        validate_args,
    )

__version__ = "0.6.0"

# A library must never configure logging; this only silences "no handler" warnings.
logging.getLogger("python_wrap").addHandler(logging.NullHandler())

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    # adaptive
    "AdaptiveLimiter": ("adaptive", "AdaptiveLimiter"),
    "LoadShed": ("adaptive", "LoadShed"),
    "PerKeyLimiter": ("adaptive", "PerKeyLimiter"),
    "per_key": ("adaptive", "per_key"),
    # aio
    "RaceFailed": ("aio", "RaceFailed"),
    "SettledItem": ("aio", "SettledItem"),
    "SettledResult": ("aio", "SettledResult"),
    "amap_iter": ("aio", "amap_iter"),
    "gather_limit": ("aio", "gather_limit"),
    "gather_settled": ("aio", "gather_settled"),
    "map_async": ("aio", "map_async"),
    "race": ("aio", "race"),
    "run_sync": ("aio", "run_sync"),
    # alerts
    "WebhookAlerter": ("alerts", "WebhookAlerter"),
    # async_cache
    "AsyncCacheStore": ("async_cache", "AsyncCacheStore"),
    "AsyncMemoryStore": ("async_cache", "AsyncMemoryStore"),
    "AsyncRedisStore": ("async_cache", "AsyncRedisStore"),
    "ThreadedStore": ("async_cache", "ThreadedStore"),
    "amemoize": ("async_cache", "amemoize"),
    # batching
    "AsyncBatched": ("batching", "AsyncBatched"),
    "Batched": ("batching", "Batched"),
    "batch_calls": ("batching", "batch_calls"),
    # buffering
    "AsyncBuffered": ("buffering", "AsyncBuffered"),
    "Buffered": ("buffering", "Buffered"),
    "BufferStats": ("buffering", "BufferStats"),
    "buffered": ("buffering", "buffered"),
    # bulkhead
    "Bulkhead": ("bulkhead", "Bulkhead"),
    "Limited": ("bulkhead", "Limited"),
    "limit_concurrency": ("bulkhead", "limit_concurrency"),
    # caching
    "CachedProperty": ("caching", "CachedProperty"),
    "CacheInfo": ("caching", "CacheInfo"),
    "CacheStore": ("caching", "CacheStore"),
    "Memoized": ("caching", "Memoized"),
    "Once": ("caching", "Once"),
    "ainvalidate_tags": ("caching", "ainvalidate_tags"),
    "cache": ("caching", "cache"),
    "cached_property": ("caching", "cached_property"),
    "invalidate": ("caching", "invalidate"),
    "invalidate_tags": ("caching", "invalidate_tags"),
    "memoize": ("caching", "memoize"),
    "once": ("caching", "once"),
    # circuit
    "CircuitBreaker": ("circuit", "CircuitBreaker"),
    "CircuitProtected": ("circuit", "CircuitProtected"),
    "CircuitState": ("circuit", "CircuitState"),
    "CircuitStats": ("circuit", "CircuitStats"),
    "circuit_breaker": ("circuit", "circuit_breaker"),
    # concurrency
    "AsyncDebounced": ("concurrency", "AsyncDebounced"),
    "CancelToken": ("concurrency", "CancelToken"),
    "Debounced": ("concurrency", "Debounced"),
    "RateLimiter": ("concurrency", "RateLimiter"),
    "SignalTimerConflictWarning": ("concurrency", "SignalTimerConflictWarning"),
    "Timeout": ("concurrency", "Timeout"),
    "cancel_requested": ("concurrency", "cancel_requested"),
    "checkpoint": ("concurrency", "checkpoint"),
    "current_token": ("concurrency", "current_token"),
    "debounce": ("concurrency", "debounce"),
    "limiter_of": ("concurrency", "limiter_of"),
    "rate_limit": ("concurrency", "rate_limit"),
    "run_in_thread": ("concurrency", "run_in_thread"),
    "singleflight": ("concurrency", "singleflight"),
    "throttle": ("concurrency", "throttle"),
    "timeout": ("concurrency", "timeout"),
    # config
    "configure": ("config", "configure"),
    "configured": ("config", "configured"),
    "get_config": ("config", "get_config"),
    "reset_config": ("config", "reset_config"),
    # coordination
    "AlreadyRunning": ("coordination", "AlreadyRunning"),
    "AsyncRedisLock": ("coordination", "AsyncRedisLock"),
    "AsyncRedisSemaphore": ("coordination", "AsyncRedisSemaphore"),
    "Lease": ("coordination", "Lease"),
    "LeaseLost": ("coordination", "LeaseLost"),
    "LocalLease": ("coordination", "LocalLease"),
    "PgAdvisoryLock": ("coordination", "PgAdvisoryLock"),
    "RedisLock": ("coordination", "RedisLock"),
    "RedisSemaphore": ("coordination", "RedisSemaphore"),
    "SqlAppLock": ("coordination", "SqlAppLock"),
    "single_instance": ("coordination", "single_instance"),
    # credentials
    "Expiring": ("credentials", "Expiring"),
    "expiring": ("credentials", "expiring"),
    # deadline
    "Deadline": ("deadline", "Deadline"),
    "deadline": ("deadline", "deadline"),
    # devtools
    "compose": ("devtools", "compose"),
    "deprecate": ("devtools", "deprecate"),
    "mock_data": ("devtools", "mock_data"),
    "no_debug": ("devtools", "no_debug"),
    "wrap_methods": ("devtools", "wrap_methods"),
    # errors
    "ArgumentTypeError": ("errors", "ArgumentTypeError"),
    "BatchError": ("errors", "BatchError"),
    "BulkheadFull": ("errors", "BulkheadFull"),
    "CircuitOpenError": ("errors", "CircuitOpenError"),
    "PythonWrapError": ("errors", "PythonWrapError"),
    "RateLimitExceeded": ("errors", "RateLimitExceeded"),
    "TimeoutExpired": ("errors", "TimeoutExpired"),
    "ValidationError": ("errors", "ValidationError"),
    # events
    "listening": ("events", "listening"),
    "subscribe": ("events", "subscribe"),
    # health
    "HealthRegistry": ("health", "HealthRegistry"),
    "health": ("health", "health"),
    # hedging
    "hedge": ("hedging", "hedge"),
    # http
    "HttpRetryPolicy": ("http", "HttpRetryPolicy"),
    # idempotency
    "MemoryResultStore": ("idempotency", "MemoryResultStore"),
    "SqlResultStore": ("idempotency", "SqlResultStore"),
    "idempotent": ("idempotency", "idempotent"),
    # lifecycle
    "ShutdownError": ("lifecycle", "ShutdownError"),
    "ShutdownManager": ("lifecycle", "ShutdownManager"),
    "ShutdownReport": ("lifecycle", "ShutdownReport"),
    "shutdown": ("lifecycle", "shutdown"),
    # local_state
    "SQLiteBreakerState": ("local_state", "SQLiteBreakerState"),
    # logs
    "DEFAULT_REDACT": ("logs", "DEFAULT_REDACT"),
    "AuditRecord": ("logs", "AuditRecord"),
    "ContextFilter": ("logs", "ContextFilter"),
    "audit": ("logs", "audit"),
    "bind": ("logs", "bind"),
    "current_log_context": ("logs", "current_log_context"),
    "log_args": ("logs", "log_args"),
    "log_context": ("logs", "log_context"),
    "log_return": ("logs", "log_return"),
    "loguru_patcher": ("logs", "loguru_patcher"),
    "structlog_processor": ("logs", "structlog_processor"),
    "trace": ("logs", "trace"),
    "unbind": ("logs", "unbind"),
    # mcp_guard
    "mcp_guard": ("mcp_guard", "mcp_guard"),
    # metrics
    "CallStats": ("metrics", "CallStats"),
    "Counted": ("metrics", "Counted"),
    "count_calls": ("metrics", "count_calls"),
    # periodic
    "AsyncPeriodic": ("periodic", "AsyncPeriodic"),
    "Periodic": ("periodic", "Periodic"),
    "periodic": ("periodic", "periodic"),
    # policies
    "PolicyRegistry": ("policies", "PolicyRegistry"),
    "policies": ("policies", "policies"),
    "resilient": ("policies", "resilient"),
    # policy
    "Policy": ("policy", "Policy"),
    "policy": ("policy", "policy"),
    # predicates
    "Predicate": ("predicates", "Predicate"),
    "db_transient": ("predicates", "db_transient"),
    "error_code": ("predicates", "error_code"),
    "in_cause_chain": ("predicates", "in_cause_chain"),
    "message_contains": ("predicates", "message_contains"),
    "mysql_transient": ("predicates", "mysql_transient"),
    "postgres_transient": ("predicates", "postgres_transient"),
    "sqlserver_transient": ("predicates", "sqlserver_transient"),
    "sqlstate": ("predicates", "sqlstate"),
    # processing
    "BatchResult": ("processing", "BatchResult"),
    "MemoryCheckpoint": ("processing", "MemoryCheckpoint"),
    "Outcome": ("processing", "Outcome"),
    "RedisCheckpoint": ("processing", "RedisCheckpoint"),
    "aprocess_batches": ("processing", "aprocess_batches"),
    "process_batches": ("processing", "process_batches"),
    # quotas
    "AsyncRedisWindow": ("quotas", "AsyncRedisWindow"),
    "Quota": ("quotas", "Quota"),
    "QuotaExhausted": ("quotas", "QuotaExhausted"),
    "RedisWindow": ("quotas", "RedisWindow"),
    "shared_rate_limit": ("quotas", "shared_rate_limit"),
    # redaction
    "is_sensitive": ("redaction", "is_sensitive"),
    "redact": ("redaction", "redact"),
    # retry
    "Attempt": ("retry", "Attempt"),
    "AttemptRecord": ("retry", "AttemptRecord"),
    "RetryBudget": ("retry", "RetryBudget"),
    "RetryBudgetStats": ("retry", "RetryBudgetStats"),
    "Retrying": ("retry", "Retrying"),
    "RetryState": ("retry", "RetryState"),
    "RetryStats": ("retry", "RetryStats"),
    "attempt_history": ("retry", "attempt_history"),
    "fallback": ("retry", "fallback"),
    "http_status": ("retry", "http_status"),
    "retry": ("retry", "retry"),
    "retry_after_header": ("retry", "retry_after_header"),
    "retry_on_exception": ("retry", "retry_on_exception"),
    "retry_stats": ("retry", "retry_stats"),
    "retrying": ("retry", "retrying"),
    "suppress": ("retry", "suppress"),
    # shadow
    "ShadowDiff": ("shadow", "ShadowDiff"),
    "shadow_call": ("shadow", "shadow_call"),
    # shared
    "AsyncRedisBreakerState": ("shared", "AsyncRedisBreakerState"),
    "RedisBreakerState": ("shared", "RedisBreakerState"),
    # slow
    "timed": ("slow", "timed"),
    # state
    "INJECTED": ("state", "INJECTED"),
    "Transaction": ("state", "Transaction"),
    "current_transaction": ("state", "current_transaction"),
    "require_transaction": ("state", "require_transaction"),
    "revert_on_failure": ("state", "revert_on_failure"),
    "transactional": ("state", "transactional"),
    # stores
    "RedisStore": ("stores", "RedisStore"),
    # streaming
    "apaginate": ("streaming", "apaginate"),
    "iter_timeout": ("streaming", "iter_timeout"),
    "paginate": ("streaming", "paginate"),
    "retry_iter": ("streaming", "retry_iter"),
    # switches
    "EnvSource": ("switches", "EnvSource"),
    "FeatureDisabled": ("switches", "FeatureDisabled"),
    "RedisSource": ("switches", "RedisSource"),
    "switch": ("switches", "switch"),
    # timing
    "BenchmarkResult": ("timing", "BenchmarkResult"),
    "MemoryRecord": ("timing", "MemoryRecord"),
    "TimingRecord": ("timing", "TimingRecord"),
    "benchmark": ("timing", "benchmark"),
    "benchmark_async": ("timing", "benchmark_async"),
    "measure_memory": ("timing", "measure_memory"),
    "profile": ("timing", "profile"),
    "timing": ("timing", "timing"),
    # validation
    "check_type": ("validation", "check_type"),
    "enforce_types": ("validation", "enforce_types"),
    "validate_args": ("validation", "validate_args"),
}

__all__ = [
    "DEFAULT_REDACT",
    "INJECTED",
    "AdaptiveLimiter",
    "AlreadyRunning",
    "ArgumentTypeError",
    "AsyncBatched",
    "AsyncBuffered",
    "AsyncCacheStore",
    "AsyncDebounced",
    "AsyncMemoryStore",
    "AsyncPeriodic",
    "AsyncRedisBreakerState",
    "AsyncRedisLock",
    "AsyncRedisSemaphore",
    "AsyncRedisStore",
    "AsyncRedisWindow",
    "Attempt",
    "AttemptRecord",
    "AuditRecord",
    "BatchError",
    "BatchResult",
    "Batched",
    "BenchmarkResult",
    "BufferStats",
    "Buffered",
    "Bulkhead",
    "BulkheadFull",
    "CacheInfo",
    "CacheStore",
    "CachedProperty",
    "CallStats",
    "CancelToken",
    "CircuitBreaker",
    "CircuitOpenError",
    "CircuitProtected",
    "CircuitState",
    "CircuitStats",
    "ContextFilter",
    "Counted",
    "Deadline",
    "Debounced",
    "EnvSource",
    "Expiring",
    "FeatureDisabled",
    "HealthRegistry",
    "HttpRetryPolicy",
    "Lease",
    "LeaseLost",
    "Limited",
    "LoadShed",
    "LocalLease",
    "Memoized",
    "MemoryCheckpoint",
    "MemoryRecord",
    "MemoryResultStore",
    "Once",
    "Outcome",
    "PerKeyLimiter",
    "Periodic",
    "PgAdvisoryLock",
    "Policy",
    "PolicyRegistry",
    "Predicate",
    "PythonWrapError",
    "Quota",
    "QuotaExhausted",
    "RaceFailed",
    "RateLimitExceeded",
    "RateLimiter",
    "RedisBreakerState",
    "RedisCheckpoint",
    "RedisLock",
    "RedisSemaphore",
    "RedisSource",
    "RedisStore",
    "RedisWindow",
    "RetryBudget",
    "RetryBudgetStats",
    "RetryState",
    "RetryStats",
    "Retrying",
    "SQLiteBreakerState",
    "SettledItem",
    "SettledResult",
    "ShadowDiff",
    "ShutdownError",
    "ShutdownManager",
    "ShutdownReport",
    "SignalTimerConflictWarning",
    "SqlAppLock",
    "SqlResultStore",
    "ThreadedStore",
    "Timeout",
    "TimeoutExpired",
    "TimingRecord",
    "Transaction",
    "ValidationError",
    "WebhookAlerter",
    "__version__",
    "ainvalidate_tags",
    "amap_iter",
    "amemoize",
    "apaginate",
    "aprocess_batches",
    "attempt_history",
    "audit",
    "batch_calls",
    "benchmark",
    "benchmark_async",
    "bind",
    "buffered",
    "cache",
    "cached_property",
    "cancel_requested",
    "check_type",
    "checkpoint",
    "circuit_breaker",
    "compose",
    "configure",
    "configured",
    "count_calls",
    "current_log_context",
    "current_token",
    "current_transaction",
    "db_transient",
    "deadline",
    "debounce",
    "deprecate",
    "disabled",
    "enforce_types",
    "error_code",
    "expiring",
    "fallback",
    "gather_limit",
    "gather_settled",
    "get_config",
    "health",
    "hedge",
    "http_status",
    "idempotent",
    "in_cause_chain",
    "invalidate",
    "invalidate_tags",
    "is_sensitive",
    "iter_timeout",
    "limit_concurrency",
    "limiter_of",
    "listening",
    "log_args",
    "log_context",
    "log_return",
    "loguru_patcher",
    "map_async",
    "mcp_guard",
    "measure_memory",
    "memoize",
    "message_contains",
    "mock_data",
    "mysql_transient",
    "no_debug",
    "once",
    "paginate",
    "per_key",
    "periodic",
    "policies",
    "policy",
    "postgres_transient",
    "process_batches",
    "profile",
    "race",
    "rate_limit",
    "redact",
    "require_transaction",
    "reset_config",
    "resilient",
    "retry",
    "retry_after_header",
    "retry_iter",
    "retry_on_exception",
    "retry_stats",
    "retrying",
    "revert_on_failure",
    "run_in_thread",
    "run_sync",
    "shadow_call",
    "shared_rate_limit",
    "shutdown",
    "single_instance",
    "singleflight",
    "sqlserver_transient",
    "sqlstate",
    "structlog_processor",
    "subscribe",
    "suppress",
    "switch",
    "throttle",
    "timed",
    "timeout",
    "timing",
    "trace",
    "transactional",
    "unbind",
    "validate_args",
    "wrap_methods",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = import_module(f".{module_name}", __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


def disabled() -> AbstractContextManager[None]:
    """Temporarily bypass caches, retry attempts and rate limits; see testing.disabled."""
    from .testing import disabled as scope

    return scope()


class _LazyModule(ModuleType):
    """Prevent submodule imports (e.g. ``python_wrap.retry``) from shadowing exported symbols."""

    def __setattr__(self, name: str, value: Any) -> None:
        if isinstance(value, ModuleType) and name in _LAZY_IMPORTS:
            _, attr_name = _LAZY_IMPORTS[name]
            if hasattr(value, attr_name):
                super().__setattr__(name, getattr(value, attr_name))
                return
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _LazyModule
