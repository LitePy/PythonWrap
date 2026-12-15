# Presets and the policy doctor

Two tools for getting a resilience stack right: **presets** give you sensible numbers to
start from, and the **doctor** explains any stack and flags the combinations that cause
production incidents.

## Preset policies

Choosing timeouts, attempt counts and breaker thresholds is the hard part. The presets in
`python_wrap.presets` return an ordinary `Policy` with documented budgets:

| Preset | Timeout | Attempts | Waits between attempts | Breaker | Extras |
| --- | --- | --- | --- | --- | --- |
| `http_client(name)` | 10 s | 3 | 0.2 s, 0.4 s (+ up to 0.1 s jitter) | 5 failures, 30 s | |
| `db_call(name)` | 5 s | 3, transient DB errors only | 0.05 s, 0.1 s (+ up to 0.05 s) | off (opt in) | `retry_if=db_transient` |
| `third_party_api(name)` | 15 s | 4 | 0.5, 1, 2 s (+ up to 0.5 s) | 5 failures, 60 s | optional `calls=`/`period=` limiter and `max_concurrent=` bulkhead |
| `llm_client(name)` | 60 s | 4, transient LLM errors only | 1, 2, 4 s (+ up to 0.5 s) or `Retry-After` | 5 transient failures, 60 s | optional `spend=` budget and `tokens=` limiter; see [LLM calls](../ai/llm-calls.md) |

Every retry layer carries a `RetryBudget` (20 % of traffic plus 5 retries per second) and
a `max_time` longer than `timeout * attempts`, so a slow attempt never eats the whole budget.
Every argument can be overridden.

```python
from python_wrap.presets import db_call, http_client, third_party_api

inventory = http_client("inventory", timeout_seconds=3)
orders_db = db_call("orders-db")
payments = third_party_api("payments", calls=20, period=1, max_concurrent=10)


@inventory
def stock_level(sku: str) -> int:
    return 3


@orders_db
def save_order(order_id: int) -> int:
    return order_id


assert stock_level("A-1") == 3
assert save_order(9) == 9
```

### Non-idempotent operations

A charge, an e-mail or a POST without an idempotency key must not run twice. Pass
`idempotent=False` and the preset leaves the retry layer out (timeouts, breakers, limits
and bulkheads stay):

```python
from python_wrap.presets import third_party_api

charge_policy = third_party_api("payments", idempotent=False)
assert "retry" not in [layer.role for layer in charge_policy.explain().layers]
```

### Sharing state across worker processes

Without `shared=`, every preset keeps its breaker, limiter, bulkhead and retry budget in
the current process, so N workers allow N times a rate limit and each one discovers an
outage alone (`doctor --multiprocess` reports PW012). Pass a Redis client, or set it once
for the project:

<!-- skip -->
```python
from python_wrap import configure
from python_wrap.presets import third_party_api
from python_wrap.shared import SharedBackends

payments = third_party_api("payments", calls=30, period=60, max_concurrent=8, shared=client)

configure(shared=client)                      # every preset and PolicyRegistry role
configure(shared=SharedBackends(client=client, semaphore=my_lease_backend))  # override a layer
```

Keys derive from the preset name, so two services that use the same name share state on
purpose. A bare client wraps `RedisBreakerState`, `RedisWindow`, `RedisSemaphore` and the new
`RedisRetryBudget` (two counters per time slot in one hash, one Lua script). The same
`RedisRetryBudget` works on its own: `RetryBudget(ratio=0.2, backend=RedisRetryBudget(client, "vendor"))`.
Layers built this way report `shared=True`, so PW012 stays quiet. Store failures follow
[`on_backend_error`](../concurrency/shared-limits.md#when-the-shared-store-is-down).

What `shared=` costs per call: the breaker reads its closed state from Redis at most once
per `state_ttl` (successes are batched), and the retry budget counts each first attempt
in memory and sends the deposits in batches (`flush_every=1000` or `flush_interval=1.0`
seconds), so a deposit costs one round trip per 1000 calls under load, or one per second
when traffic is slow, instead of one per call. Withdrawals, which happen only on a retry, go
to Redis at once. Every script runs with `EVALSHA` and is sent in full only after a
`NOSCRIPT` reply.

## Explaining a policy

`Policy.explain()` (or `python_wrap.doctor.explain`) lists the layers outermost first with
their settings and returns findings:

```python
from python_wrap import RetryBudget, policy, retry, timeout

stack = policy(
    name="catalog",
    retry=retry(max_attempts=3, delay=0.1, backoff=2, jitter="equal",
                on=ConnectionError, budget=RetryBudget()),
    timeout=timeout(2),
)
report = stack.explain()
print(report)
assert report.ok and report.findings == ()
```

`doctor(func)` does the same for a function decorated by hand, by walking its
`__wrapped__` chain:

```python
from python_wrap import retry, timeout
from python_wrap.doctor import doctor


@timeout(5)
@retry(max_attempts=3, on=ConnectionError)
def fetch() -> str:
    return "ok"


report = doctor(fetch)
assert [layer.role for layer in report.layers] == ["timeout", "retry"]
assert "PW006" in [finding.code for finding in report.findings]  # timeout outside retry
```

### Findings

The doctor reports codes PW001 to PW025 (the table lists them by group, not strictly in numeric order).

| Code | Severity | Meaning |
| --- | --- | --- |
| PW001 | error | Retry with neither `max_attempts` nor `max_time`: it retries forever. |
| PW002 | error | Retry around an operation declared non-idempotent (`idempotent=False`). |
| PW003 | warning | Retry catches every `Exception` without `retry_if`: bugs are retried too. |
| PW004 | warning | Retry without a per-attempt timeout: one hung attempt blocks forever. |
| PW005 | warning | The per-attempt timeout is not shorter than the retry `max_time`. |
| PW006 | warning | Layers out of the canonical order (`ROLES`), e.g. a retry wrapping a breaker. |
| PW007 | warning | More than one retry or breaker layer: attempts multiply. |
| PW008 | warning | Retry without a `RetryBudget`: retries multiply load during an outage. |
| PW009 | warning | A sync `timeout` cannot stop the function here (non-main thread, no `SIGALRM`, `use_signals=False`): side effects may continue. Poll `checkpoint()`. |
| PW010 | warning | `timeout` would take over an existing `SIGALRM` handler or armed timer. |
| PW011 | warning | `memoize` on a method with `self` in the key and no `maxsize`, `ttl` or `store`: instances are pinned forever. Use `per_instance=True`. |
| PW012 | warning | With `multiprocess=True`: a breaker, bulkhead, rate limiter or adaptive limiter without a shared backend, so every worker process enforces its own copy of the limit. |
| PW016 | error | An agent `tool` with side effects is retried (its own `retry=` or an outer `retry`) but deduplication is off (`idempotent_key=False`): a retried or replayed call runs twice. See [Agent tool safety](../ai/agent-safety.md). |
| PW017 | warning | An agent run (`RunGuard`, `agent_run`, or a `ToolRegistry` without a guard) sets none of `max_steps`, `max_seconds`, `max_repeats`: a looping model never stops. |
| PW013 | warning | An LLM call is retried but has no spend `Budget`. See [LLM calls](../ai/llm-calls.md#doctor-checks). |
| PW014 | warning | A stack with LLM layers has no timeout, or a `stream_timeout` has no `chunk_gap`. |
| PW015 | warning | A generic `retry` without `retry_if=` wraps an LLM call: refusals and bad requests are retried. |
| PW020 | warning | An `mcp_guard` (or a pydantic-ai / OpenAI Agents SDK tool wrapped by the python-wrap adapters) has no timeout: a hung server or tool holds the agent turn forever. See [Agent frameworks and MCP](../ai/agent-frameworks.md#doctor-checks). |
| PW021 | warning | An `mcp_guard` retries every tool (`retry=` without `retry_tools=`): a retried MCP write may run twice. |
| PW022 | warning | `memoize` with a shared store and no `key=` on a function with dict, set or unannotated parameters: equal arguments are keyed alike in every process, but an unsupported object raises `TypeError`. |
| PW023 | warning | `python_wrap.celery.check_visibility`: a blocking limiter, unbounded bulkhead queue, retry `max_time`, or an `idempotent_task` lease (`lease_ttl`) can outlive the broker's visibility timeout, so the broker delivers the task again while it still runs (for a lease: a redelivery finds the lease held and is re-queued until it expires). |
| PW024 | warning | A retry layer has no backoff or jitter (`backoff=1` or no `jitter`): callers that fail together retry together, and with `--multiprocess` every worker does. Use `backoff=2, jitter="full"`. |
| PW025 | warning | A retry on every `Exception` with neither `retry_if=` nor `retry_if_result=`: programming errors and non-transient failures are retried. Narrow `on=` or add a predicate. Fires together with PW003, which also covers a broad `on=` with only `retry_if_result=`. |
| PW026 | warning | `memoize` with a shared store that uses plain pickle: anyone who can write the namespace can run code in every reader. Use `json_codec()` or `configure(cache_codec="json")`. See [Shared caches](../caching/stores-and-credentials.md#codecs). |
| PW018 | warning | A python-wrap LLM retry wraps an SDK client (`llm_retry(client=...)`) whose own retries are still on: attempts multiply (4 x 3 = 12). See [OpenAI and Anthropic SDK clients](../ai/openai-anthropic.md#doctor-checks). |
| PW019 | warning | A retry wraps a streamed LLM call (`stream_timeout`) without `resume_safe`: a replay after output started repeats text and half-done tool calls. |

Breakers, bulkheads and limiters keep their state in the process by default. Under a
process pool (gunicorn or uvicorn workers, Celery prefork, `ProcessPoolExecutor`) that
means N workers allow N times the configured limit, and each worker learns about an
outage separately. Tell the doctor the code runs that way to get PW012:

```python
from python_wrap import CircuitBreaker, policy, timeout
from python_wrap.doctor import explain

stack = policy(breaker=CircuitBreaker(name="vendor"), timeout=timeout(2))
report = explain(stack, multiprocess=True)
assert [finding.code for finding in report.findings] == ["PW012"]
```

Give the layer a shared backend (`RedisBreakerState`, `SQLiteBreakerState`, a lease
backend for bulkheads, a Redis window for limiters) or size the limit per worker on
purpose.

Use it in a test so a risky change fails CI:

```python
from python_wrap.presets import http_client


def test_resilience_stacks_are_safe() -> None:
    assert http_client("users").explain().ok


test_resilience_stacks_are_safe()
```

## Command line

<!-- skip -->
```bash
python -m python_wrap doctor myapp.clients:users_policy myapp.jobs:sync_orders
python -m python_wrap doctor --non-idempotent myapp.payments:charge
python -m python_wrap doctor --strict myapp.clients:users_policy   # warnings fail too
python -m python_wrap doctor --multiprocess myapp.clients:users_policy  # PW012 checks
python -m python_wrap doctor --format json myapp.clients:users_policy
python -m python_wrap doctor --format sarif myapp.clients:users_policy > doctor.sarif
```

`--format` accepts `text` (default), `json`, or `sarif` (SARIF 2.1.0 for GitHub Code
Scanning and CI pipelines; programmatically available via `report.to_sarif()` and
`python_wrap.doctor.reports_to_sarif(reports)`). The exit status is 1 when any report has
an error (or any finding with `--strict`).

## Pre-commit hooks

The repository ships `.pre-commit-hooks.yaml` with two hooks — `python-wrap-doctor`
(text output) and `python-wrap-doctor-sarif` (SARIF 2.1.0 output) — so risky policy changes
fail before merge:

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/LitePy/PythonWrap
    rev: v0.6.0
    hooks:
      - id: python-wrap-doctor
        args: ["--strict", "myapp.clients:users_policy", "myapp.jobs:sync_orders"]
```
