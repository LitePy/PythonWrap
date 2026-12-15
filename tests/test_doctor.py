"""Policy explain/doctor findings and the opinionated preset policies."""

from __future__ import annotations

import asyncio
import json
import pickle
import sys
import types

import pytest

from python_wrap import (
    Bulkhead,
    CircuitBreaker,
    CircuitOpenError,
    RateLimiter,
    RetryBudget,
    memoize,
    policy,
    retry,
    timeout,
)
from python_wrap.__main__ import main as cli
from python_wrap.doctor import Finding, Report, doctor, explain
from python_wrap.presets import db_call, http_client, third_party_api
from python_wrap.stores import RedisStore, json_codec


def codes(report: Report) -> list[str]:
    return [finding.code for finding in report.findings]


@pytest.fixture
def signals_usable_for_layout(monkeypatch):
    import importlib

    doctor_module = importlib.import_module("python_wrap.doctor")
    monkeypatch.setattr(doctor_module, "_preemptive", lambda use_signals: use_signals is not False)


def test_explain_lists_layers_in_canonical_order_with_settings():
    budget = RetryBudget()
    stack = policy(
        name="io",
        timeout=timeout(2),
        retry=retry(
            max_attempts=3, on=ConnectionError, budget=budget, max_time=30, backoff=2, jitter="full"
        ),
        breaker=CircuitBreaker(failure_threshold=4, name="io"),
        bulkhead=Bulkhead(5),
        limiter=RateLimiter(10, 1, name="io"),
    )
    report = stack.explain()
    assert [layer.role for layer in report.layers] == [
        "limiter",
        "bulkhead",
        "breaker",
        "retry",
        "timeout",
    ]
    assert report.layers[2].settings["failure_threshold"] == 4
    assert report.layers[3].settings["max_attempts"] == 3
    assert report.layers[4].settings == {"seconds": 2}
    assert report.ok and report.findings == ()
    text = str(report)
    assert text.startswith("io:") and "no findings" in text and "timeout(seconds=2)" in text


def test_unbounded_retry_is_an_error():
    report = explain(policy(retry=retry(max_attempts=None, on=OSError), timeout=timeout(1)))
    assert not report.ok
    assert "PW001" in codes(report)


def test_pw024_without_multiprocess_flag():
    stack = policy(retry=retry(on=OSError, backoff=1, jitter=0))
    assert "PW024" in codes(stack.explain())
    assert "PW024" in codes(explain(stack, multiprocess=True))
    safe = policy(retry=retry(on=OSError, backoff=2, jitter="full"))
    assert "PW024" not in codes(explain(safe, multiprocess=True))
    assert "PW024" not in codes(safe.explain())


def test_pw025_broad_exception():
    report = explain(policy(retry=retry(on=Exception, max_attempts=3)))
    assert "PW025" in codes(report)
    assert "PW003" in codes(report)
    narrow = explain(policy(retry=retry(on=OSError, max_attempts=3)))
    assert "PW025" not in codes(narrow)


def test_pw025_silent_with_retry_if():
    stack = policy(retry=retry(on=Exception, retry_if=lambda exc: isinstance(exc, OSError)))
    assert "PW025" not in codes(stack.explain())
    by_result = policy(retry=retry(on=Exception, retry_if_result=lambda value: value is None))
    assert "PW025" not in codes(by_result.explain())


def test_non_idempotent_retry_is_an_error_only_when_declared():
    stack = policy(
        retry=retry(max_attempts=3, on=OSError, budget=RetryBudget(), backoff=2, jitter="full"),
        timeout=timeout(1),
    )
    assert stack.explain().ok
    report = stack.explain(idempotent=False)
    assert codes(report)[0] == "PW002"
    assert "ERROR PW002" in str(report)


def test_warnings_for_missing_timeout_broad_exceptions_and_budget():
    report = explain(policy(retry=retry(max_attempts=2)))
    assert report.ok  # warnings only
    assert {"PW003", "PW004", "PW008"} <= set(codes(report))
    narrowed = explain(policy(retry=retry(max_attempts=2, retry_if=lambda e: True)))
    assert "PW003" not in codes(narrowed)


def test_timeout_not_shorter_than_retry_budget():
    report = explain(
        policy(
            retry=retry(
                max_attempts=3,
                max_time=5,
                on=OSError,
                budget=RetryBudget(),
                backoff=2,
                jitter="full",
            ),
            timeout=timeout(5),
        )
    )
    assert codes(report) == ["PW005"]


def test_misplaced_layers_in_outer_inner_are_detected():
    # A breaker put *inside* the retry via inner= counts every attempt.
    report = explain(
        policy(
            retry=retry(max_attempts=2, on=OSError, budget=RetryBudget(), backoff=2, jitter="full"),
            timeout=timeout(1),
            inner=CircuitBreaker(),
        )
    )
    assert "PW006" in codes(report)
    assert [layer.role for layer in report.layers] == ["retry", "timeout", "breaker"]


def test_duplicate_retry_layers_multiply_attempts():
    report = explain(
        policy(
            retry=[
                retry(max_attempts=3, on=OSError, budget=RetryBudget(), backoff=2, jitter="full"),
                retry(max_attempts=3, on=OSError, budget=RetryBudget(), backoff=2, jitter="full"),
            ],
            timeout=timeout(1),
        )
    )
    assert "PW007" in codes(report)


def test_doctor_walks_hand_stacked_decorators(signals_usable_for_layout):
    @retry(max_attempts=3, on=ConnectionError, budget=RetryBudget(), backoff=2, jitter="full")
    @timeout(2)
    @memoize
    def fetch(x: int) -> int:
        return x

    report = doctor(fetch)
    assert [layer.role for layer in report.layers] == ["retry", "timeout", "cache"]
    # A cache below the retry is legal but re-reads the cache on every attempt.
    assert report.ok and codes(report) == ["PW006"]
    assert fetch(2) == 2  # inspecting did not break anything


def test_doctor_flags_retry_outside_breaker_order(signals_usable_for_layout):
    breaker = CircuitBreaker(name="b")

    @breaker
    @retry(max_attempts=2, on=OSError, budget=RetryBudget(), backoff=2, jitter="full")
    @timeout(1)
    def ok() -> None: ...

    @retry(max_attempts=2, on=OSError, budget=RetryBudget(), backoff=2, jitter="full")
    @breaker
    @timeout(1)
    def misordered() -> None: ...

    assert doctor(ok).findings == ()
    assert codes(doctor(misordered)) == ["PW006"]


def test_doctor_on_async_and_plain_functions():
    @retry(max_attempts=2, on=OSError, budget=RetryBudget(), backoff=2, jitter="full")
    @timeout(1)
    async def fetch() -> int:
        return 1

    assert [layer.role for layer in doctor(fetch).layers] == ["retry", "timeout"]
    assert asyncio.run(fetch()) == 1

    def plain() -> None: ...

    report = explain(plain)
    assert report.layers == () and "no python-wrap layers" in str(report)


def test_presets_are_clean_and_ordered(signals_usable_for_layout):
    for preset in (
        http_client("svc"),
        db_call("db"),
        third_party_api("vendor", calls=10, max_concurrent=4),
    ):
        report = preset.explain()
        assert report.findings == (), str(report)
    roles = [
        layer.role for layer in third_party_api("v", calls=1, max_concurrent=1).explain().layers
    ]
    assert roles == ["limiter", "bulkhead", "breaker", "retry", "timeout"]


def test_non_idempotent_presets_drop_the_retry_layer():
    for preset in (
        http_client("pay", idempotent=False),
        third_party_api("sms", idempotent=False),
        db_call("ledger", idempotent=False),
    ):
        report = preset.explain(idempotent=False)
        assert report.ok
        assert "retry" not in [layer.role for layer in report.layers]


def test_http_client_preset_retries_transport_errors_then_opens(fake_clock):
    calls: list[int] = []
    preset = http_client("flaky", timeout_seconds=1, attempts=3)

    @preset
    def call() -> str:
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("reset")
        return "ok"

    assert call() == "ok"
    assert len(calls) == 3
    assert fake_clock.sleeps[:1] and fake_clock.sleeps[0] >= 0.2

    @http_client("down", attempts=1)
    def down() -> None:
        raise ConnectionError

    for _ in range(5):
        with pytest.raises(ConnectionError):
            down()
    with pytest.raises(CircuitOpenError):
        down()


def test_db_call_preset_retries_only_transient_errors(fake_clock):
    deadlock_type = type("OperationalError", (Exception,), {"__module__": "pymysql.err"})
    attempts: list[int] = []

    @db_call("orders")
    def save() -> str:
        attempts.append(1)
        if len(attempts) == 1:
            raise deadlock_type(1213, "Deadlock found")
        return "saved"

    assert save() == "saved" and len(attempts) == 2

    @db_call("orders2")
    def bad() -> None:
        attempts.append(1)
        raise KeyError("bug")

    attempts.clear()
    with pytest.raises(KeyError):
        bad()
    assert attempts == [1]


def test_cli_doctor(capsys, monkeypatch):
    module = types.ModuleType("pw_doctor_target")
    module.good = http_client("good")  # type: ignore[attr-defined]
    module.bad = policy(retry=retry(max_attempts=None))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pw_doctor_target", module)
    assert cli(["doctor", "pw_doctor_target:good"]) == 0
    assert "good:" in capsys.readouterr().out
    assert cli(["doctor", "pw_doctor_target:bad"]) == 1
    assert "PW001" in capsys.readouterr().out
    assert cli(["doctor", "--strict", "pw_doctor_target:good"]) == 0
    assert cli(["doctor", "--non-idempotent", "pw_doctor_target:good"]) == 1
    assert cli(["nope"]) == 2
    assert cli([]) == 2
    assert cli(["--help"]) == 0


def test_cli_dispatches_migrate(tmp_path, capsys):
    source = tmp_path / "jobs.py"
    source.write_text("def f():\n    return 1\n")
    assert cli(["migrate", str(tmp_path)]) == 0


def test_pw009_sync_timeout_without_signals():
    @timeout(1, use_signals=False)
    def work() -> None: ...

    assert "PW009" in codes(doctor(work))


def test_pw009_not_for_async_or_policy_timeouts():
    @timeout(1)
    async def work() -> None: ...

    assert "PW009" not in codes(doctor(work))
    assert "PW009" not in codes(explain(policy(timeout=timeout(1, use_signals=False))))


def test_pw009_when_signals_are_unavailable(monkeypatch):
    import importlib

    timeouts = importlib.import_module("python_wrap.timeouts")
    monkeypatch.setattr(timeouts, "_HAS_SETITIMER", False)

    @timeout(1)
    def work() -> None: ...

    assert "PW009" in codes(doctor(work))


def test_pw009_off_main_thread():
    import threading

    @timeout(1)
    def work() -> None: ...

    result: list[list[str]] = []
    thread = threading.Thread(target=lambda: result.append(codes(doctor(work))))
    thread.start()
    thread.join()
    assert "PW009" in result[0]


def test_pw010_existing_sigalrm_handler():
    import signal

    if not hasattr(signal, "setitimer"):
        pytest.skip("needs SIGALRM")

    @timeout(1)
    def work() -> None: ...

    assert "PW010" not in codes(doctor(work))
    old = signal.signal(signal.SIGALRM, lambda s, f: None)
    try:
        assert "PW010" in codes(doctor(work))
    finally:
        signal.signal(signal.SIGALRM, old)


def test_pw011_memoized_method_keyed_on_self_without_bounds():
    class Repo:
        @memoize
        def load(self, x: int) -> int:
            return x

    assert "PW011" in codes(doctor(Repo.load))
    report = doctor(Repo().load)
    assert report.ok  # a warning, not an error
    assert [f.code for f in report.findings] == ["PW011"]


def test_pw011_stays_quiet_when_bounded_or_instance_safe():
    class Repo:
        @memoize(maxsize=10)
        def a(self, x: int) -> int:
            return x

        @memoize(ttl=5)
        def b(self, x: int) -> int:
            return x

        @memoize(per_instance=True)
        def c(self, x: int) -> int:
            return x

        @memoize(key=lambda self, x: x)
        def d(self, x: int) -> int:
            return x

        @memoize
        def not_a_method(x: int) -> int:  # type: ignore[misc]
            return x

    for name in "abcd":
        assert "PW011" not in codes(doctor(getattr(Repo, name))), name
    assert "PW011" not in codes(doctor(Repo.not_a_method))


def test_pw011_found_under_other_layers():
    class Repo:
        @retry(max_attempts=2, on=ConnectionError, budget=RetryBudget(), backoff=2, jitter="full")
        @timeout(1)
        @memoize
        def load(self, x: int) -> int:
            return x

    assert "PW011" in codes(doctor(Repo.load))


def test_pw012_flags_per_process_limits_only_when_multiprocess(tmp_path):
    from python_wrap import AdaptiveLimiter
    from python_wrap.local_state import SQLiteBreakerState

    local = policy(
        name="local",
        breaker=CircuitBreaker(failure_threshold=3, name="vendor"),
        bulkhead=Bulkhead(4),
        limiter=RateLimiter(10, 1, name="vendor"),
        timeout=timeout(1),
    )
    assert "PW012" not in codes(local.explain())
    report = explain(local, multiprocess=True)
    flagged = [f for f in report.findings if f.code == "PW012"]
    assert len(flagged) == 3
    assert all(f.severity == "warning" for f in flagged)
    assert report.ok  # warnings only
    text = str(report)
    assert "breaker 'vendor'" in text and "limiter 'vendor'" in text and "bulkhead" in text

    state = SQLiteBreakerState(tmp_path / "b.db")
    try:
        shared = policy(
            breaker=CircuitBreaker(failure_threshold=3, name="vendor", backend=state),
            timeout=timeout(1),
        )
        assert "PW012" not in codes(explain(shared, multiprocess=True))
    finally:
        state.close()

    adaptive = AdaptiveLimiter(name="pool")

    @adaptive
    def call() -> int:
        return 1

    found = doctor(call, multiprocess=True)
    assert [layer.role for layer in found.layers] == ["adaptive"]
    assert codes(found) == ["PW012"]


def test_pw012_respects_shared_limiter_and_bulkhead_settings():
    class Window:
        calls, period = 5, 1.0

        def acquire(self, key=None):
            return 0.0

    class Backend:
        def acquire(self, *args, **kwargs):
            return True

    limiter = RateLimiter(backend=Window(), name="shared")
    bulkhead = Bulkhead(2, name="pool", backend=Backend())
    report = explain(policy(limiter=limiter, bulkhead=bulkhead), multiprocess=True)
    assert "PW012" not in codes(report)
    assert report.layers[0].settings["shared"] is True
    assert report.layers[1].settings["shared"] is True


def test_cli_doctor_multiprocess(capsys, monkeypatch):
    module = types.ModuleType("pw_doctor_mp")
    module.stack = policy(  # type: ignore[attr-defined]
        breaker=CircuitBreaker(name="x"), timeout=timeout(1)
    )
    monkeypatch.setitem(sys.modules, "pw_doctor_mp", module)
    assert cli(["doctor", "pw_doctor_mp:stack"]) == 0
    assert "PW012" not in capsys.readouterr().out
    assert cli(["doctor", "--multiprocess", "pw_doctor_mp:stack"]) == 0
    assert "WARNING PW012" in capsys.readouterr().out
    assert cli(["doctor", "--multiprocess", "--strict", "pw_doctor_mp:stack"]) == 1


class _FakeRedis:
    """Just enough of a Redis client for RedisStore construction and memoize."""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    def get(self, name):
        return self.data.get(name)

    def set(self, name, payload, **options):
        self.data[name] = payload

    def delete(self, *names):
        return sum(self.data.pop(name, None) is not None for name in names)

    def scan_iter(self, match=None, count=None):
        return iter(list(self.data))


def test_pw026_implicit_pickle():
    store = RedisStore(_FakeRedis(), "d:", dumps=pickle.dumps, loads=pickle.loads)

    @memoize(store=store, ttl=60)
    def price(sku: str) -> float:
        return 1.0

    report = doctor(price)
    assert [f.code for f in report.findings] == ["PW026"]
    assert report.findings[0].severity == "warning"
    assert report.ok


def test_pw026_sees_a_store_wrapped_in_a_delegating_store():
    class Wrapped:
        def __init__(self, inner):
            self.store = inner

        def get(self, key):
            return self.store.get(key)

        def set(self, key, entry, ttl):
            self.store.set(key, entry, ttl)

        def delete(self, key):
            return self.store.delete(key)

        def clear(self):
            self.store.clear()

        def __len__(self):
            return 0

    inner = RedisStore(_FakeRedis(), "d:", dumps=pickle.dumps, loads=pickle.loads)

    @memoize(store=Wrapped(inner), ttl=60)
    def price(sku: str) -> float:
        return 1.0

    assert "PW026" in [f.code for f in doctor(price).findings]


def test_pw026_silent_with_json_codec():
    @memoize(store=RedisStore(_FakeRedis(), "d:", dumps=json_codec()[0], loads=json_codec()[1]))
    def price(sku: str) -> float:
        return 1.0

    assert "PW026" not in [f.code for f in doctor(price).findings]


def test_report_to_dict_and_to_sarif_with_location():
    @retry(max_attempts=None, on=OSError)
    def risky() -> str:
        return "ok"

    report = doctor(risky)
    data = json.loads(json.dumps(report.to_dict()))
    assert data["target"].endswith("risky")
    assert data["ok"] is False
    assert data["location"]["file"].endswith("test_doctor.py")
    assert isinstance(data["location"]["line"], int) and data["location"]["line"] > 0
    assert data["layers"][0]["role"] == "retry"
    assert any(item["code"] == "PW001" for item in data["findings"])

    sarif = json.loads(json.dumps(report.to_sarif()))
    assert sarif["version"] == "2.1.0"
    assert sarif["$schema"].endswith("sarif-2.1.0.json")
    assert len(sarif["runs"]) == 1
    run = sarif["runs"][0]
    driver = run["tool"]["driver"]
    assert driver["name"] == "python-wrap"
    rule_ids = {rule["id"] for rule in driver["rules"]}
    assert {f"PW{i:03d}" for i in range(1, 13)} <= rule_ids
    pw001 = next(res for res in run["results"] if res["ruleId"] == "PW001")
    assert pw001["level"] == "error"
    loc = pw001["locations"][0]
    assert loc["physicalLocation"]["artifactLocation"]["uri"].endswith("test_doctor.py")
    assert loc["physicalLocation"]["region"]["startLine"] == data["location"]["line"]
    assert loc["logicalLocations"][0]["fullyQualifiedName"] == report.target


def test_report_to_sarif_note_level_and_logical_location_only():
    report = Report(
        target="custom_policy",
        layers=(),
        findings=(
            Finding("PW999", "info", "informational note: review config"),
            Finding("PW008", "warning", "missing RetryBudget"),
        ),
    )
    sarif = report.to_sarif()
    run = sarif["runs"][0]
    by_id = {res["ruleId"]: res for res in run["results"]}
    assert by_id["PW999"]["level"] == "note"
    assert by_id["PW008"]["level"] == "warning"
    assert "physicalLocation" not in by_id["PW999"]["locations"][0]
    assert by_id["PW999"]["locations"][0]["logicalLocations"] == [
        {"fullyQualifiedName": "custom_policy"}
    ]
    assert any(rule["id"] == "PW999" for rule in run["tool"]["driver"]["rules"])


def test_cli_doctor_format_json(capsys, monkeypatch):
    module = types.ModuleType("pw_doctor_json")
    module.good = http_client("good")  # type: ignore[attr-defined]
    module.bad = policy(retry=retry(max_attempts=None, on=OSError))  # type: ignore[attr-defined]
    module.warn = policy(retry=retry(max_attempts=2, on=OSError))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pw_doctor_json", module)

    assert cli(["doctor", "--format", "json", "pw_doctor_json:good"]) == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["ok"] is True
    assert len(ok_payload["reports"]) == 1
    assert ok_payload["reports"][0]["target"] == "good"
    assert ok_payload["reports"][0]["findings"] == []

    assert cli(["doctor", "--format", "json", "pw_doctor_json:good", "pw_doctor_json:bad"]) == 1
    mixed = json.loads(capsys.readouterr().out)
    assert mixed["ok"] is False
    assert len(mixed["reports"]) == 2
    assert any(f["code"] == "PW001" for f in mixed["reports"][1]["findings"])

    assert cli(["doctor", "--format", "json", "--strict", "pw_doctor_json:warn"]) == 1
    strict_payload = json.loads(capsys.readouterr().out)
    assert strict_payload["ok"] is False


def test_cli_doctor_format_sarif(capsys, monkeypatch):
    @retry(max_attempts=2, on=OSError)
    def flaky() -> str:
        return "ok"

    module = types.ModuleType("pw_doctor_sarif")
    module.good = http_client("good")  # type: ignore[attr-defined]
    module.bad = policy(retry=retry(max_attempts=None, on=OSError))  # type: ignore[attr-defined]
    module.flaky = flaky  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pw_doctor_sarif", module)

    assert cli(["doctor", "--format", "sarif", "pw_doctor_sarif:good"]) == 0
    clean = json.loads(capsys.readouterr().out)
    assert clean["version"] == "2.1.0"
    assert clean["runs"][0]["tool"]["driver"]["name"] == "python-wrap"
    assert clean["runs"][0]["results"] == []

    assert (
        cli(["doctor", "--format", "sarif", "pw_doctor_sarif:bad", "pw_doctor_sarif:flaky"]) == 1
    )
    sarif = json.loads(capsys.readouterr().out)
    run = sarif["runs"][0]
    results = run["results"]
    assert any(r["ruleId"] == "PW001" and r["level"] == "error" for r in results)
    flaky_results = [r for r in results if "flaky" in r["message"]["text"]]
    assert flaky_results
    assert all(r["level"] in {"error", "warning", "note"} for r in results)
    assert (
        flaky_results[0]["locations"][0]["physicalLocation"]["artifactLocation"]["uri"].endswith(
            "test_doctor.py"
        )
    )
