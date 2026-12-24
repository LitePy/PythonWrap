# Comparison with other libraries

python-wrap is a broad, zero-dependency toolkit. The libraries below are narrower and often
deeper in their one area. This page says where each fits; if you only need one of those jobs,
the specialist is a fine choice. [Migration guides](migrating-from-tenacity.md) exist for
tenacity, pybreaker and limits.

| | python-wrap | [tenacity](https://github.com/jd/tenacity) | [stamina](https://github.com/hynek/stamina) | [pybreaker](https://github.com/danielfm/pybreaker) | [pyresilience](https://pypi.org/project/pyresilience/) |
| --- | --- | --- | --- | --- | --- |
| Focus | Retry, breaker, limits, caching, timeouts, LLM safety in one package | Retry | Opinionated retry (on tenacity) | Circuit breaker | Resilience patterns (retry, breaker, timeout, bulkhead) |
| Runtime dependencies | None | None | tenacity | None | None (optional `[fast]` extra) |
| Retry | Yes | Yes (very flexible) | Yes (safe defaults, instrumentation) | No | Yes |
| Circuit breaker | Yes, count or rate based | No | No | Yes | Yes |
| Rate limit, bulkhead, adaptive limits | Yes | No | No | No | Partly |
| `policy()` stacking in a safe order, plus a `doctor` linter | Yes | No | No | No | No |
| Shadow mode (observe a breaker, limiter, bulkhead or budget without enforcing) | Yes | No | No | No | No |
| Dead-letter store with replay and `dlq` CLI | Yes | No | No | No | No |
| Hedged requests | Yes | No | No | No | No |
| Chaos and fault injection for tests | Yes | No | No | No | No |
| Shared Redis / SQL state across processes | Yes (breaker, limiter, bulkhead, cache) | No | No | Redis storage for breaker state | No |
| gRPC, HTTP clients, ASGI/WSGI middleware | Yes | No | No | No | No |
| LLM / GenAI safety (budgets, token limits, SDK guards) | Yes | No | No | No | No |
| `trio` support | No ([limitation](limitations.md#asyncio-anyio-and-trio)) | Yes | Yes | n/a (sync) | No (`asyncio`) |

Cells reflect each project's public documentation at the time of writing; check the project
itself for current behaviour.

## When to pick something else

- **Only retry, with maximum flexibility**: tenacity has the richest set of stop, wait and retry conditions, and supports `trio`.
- **Retry with safe defaults and good telemetry out of the box**: stamina.
- **A breaker and nothing more**: pybreaker is small and long established.
- **`trio` anywhere in your stack**: python-wrap's async layer needs `asyncio`.

## When python-wrap fits

- You want retry, breaker, timeout, limits and caching to compose in the right order from one `policy()`, and a `doctor` that flags a bad stack in CI.
- You run several workers and need breaker, limiter or bulkhead state shared through Redis or SQL.
- You want to roll out a new guard safely with `shadow=True` before it rejects anything.
- You call LLMs and need budgets, token limits and safe retries, or gRPC, HTTP and ASGI services under one set of rules.
