# TODO & Roadmap

Planned features and milestones for upcoming releases after `0.6.0b2`.

## 0.7.0 — Operational Safety & Incident Controls

- [ ] **Shadow / Audit-Only Mode (`dry_run=True` / `mode="shadow"`)**
  - Add shadow mode to `CircuitBreaker`, `RateLimiter`, `Bulkhead`, `Budget`, and `Policy`.
  - Evaluate limits and emit `*.would_reject` / `*.would_open` events and metrics while allowing traffic through, so teams can tune thresholds on live production traffic before enforcing.
- [ ] **On-Call Incident Controls**
  - Add `breaker.force_open()` / `breaker.force_close()` (synced across shared `RedisBreakerState` and `SQLiteBreakerState` backends) so on-call engineers can isolate a degraded dependency across all pods without redeploying.
  - Add `policies.watch_redis(redis, key=...)` for live runtime policy overrides across processes.
- [ ] **Priority-Based Load Shedding**
  - Add priority tiers (`critical`, `normal`, `low`) to `AdaptiveLimiter`, `Bulkhead`, and `ResilienceMiddleware` (e.g., shed `low` at 70% saturation, `normal` at 85%, reserving capacity for `critical`).

## Optional / Under Consideration

- [ ] **Dead-Letter Queue (`on_dead_letter` / `DeadLetterStore`)**
  - Capture permanently failed items + `attempt_history(exc)` from `retry`, `buffered`, and `process_batches` into a pluggable store (JSONL, SQLite, SQL, Redis) with a `dlq.replay()` helper.
- [ ] **Canary / Shadow Traffic (`shadow_call`)**
  - Background candidate execution (`shadow_call(primary, candidate, sample=0.05, compare=..., on_diff=...)`) bounded by its own timeout/bulkhead with latency and output diff reporting.
- [ ] **Reusable GitHub Action for `doctor --format sarif`**
  - Publish a composite GitHub Action wrapping `python -m python_wrap doctor --format sarif` with automatic GitHub Code Scanning upload.

## 1.0.0 — Stability & Graduation

- [ ] Complete remaining multi-process soak tests for `http` and `celery` (`docs/project/stability.md`).
- [ ] Graduate provisional modules (`shared`, `coordination`, `quotas`, `stores`, `http`, `celery`, `async_cache`, `web`, `exporters`, `observability`) to stable core.
- [ ] Update `Development Status` classifier in `pyproject.toml` to `5 - Production/Stable` and cut `1.0.0`.
