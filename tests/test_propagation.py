"""Tests for cross-service context and budget propagation."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from python_wrap import agents, genai
from python_wrap.deadline import deadline, remaining
from python_wrap.llm import Budget
from python_wrap.logs import current_log_context, log_context
from python_wrap.propagation import (
    PropagatedContext,
    all_header_names,
    budget_headers,
    deadline_budget,
    header_names,
    incoming_context,
    outgoing_headers,
    parse_headers,
    run_id_header,
    set_headers,
)


@pytest.fixture(autouse=True)
def _restore_headers() -> Iterator[None]:
    original = all_header_names()
    try:
        yield
    finally:
        set_headers(
            request_id=original["request_id"],
            deadline=original["deadline"],
            run_id=original["run_id"],
            budget_tokens=original["budget_tokens"],
            budget_usd=original["budget_usd"],
        )


def test_header_configuration_and_backwards_compat() -> None:
    assert header_names() == ("X-Request-ID", "X-Request-Deadline")
    assert run_id_header() == "X-Run-ID"
    names = all_header_names()
    assert names["request_id"] == "X-Request-ID"
    assert names["deadline"] == "X-Request-Deadline"
    assert names["run_id"] == "X-Run-ID"
    assert names["budget_tokens"] == "X-Budget-Remaining-Tokens"
    assert names["budget_usd"] == "X-Budget-Remaining-USD"

    # Mutating the returned copy must not affect internal state.
    names["run_id"] = "X-Mutated"
    assert run_id_header() == "X-Run-ID"

    set_headers(request_id="X-Req", deadline="X-Dl", run_id="X-Agent-Run")
    assert header_names() == ("X-Req", "X-Dl")
    assert run_id_header() == "X-Agent-Run"
    assert all_header_names()["run_id"] == "X-Agent-Run"


def test_outgoing_headers_with_log_context_deadline_and_genai() -> None:
    assert outgoing_headers() == {}

    with (
        log_context(request_id="req-42"),
        deadline(2.5),
        genai.context(run_id="run-99"),
    ):
        headers = outgoing_headers()

    assert headers["X-Request-ID"] == "req-42"
    assert 0 < int(headers["X-Request-Deadline"]) <= 2500
    assert headers["X-Run-ID"] == "run-99"
    assert outgoing_headers() == {}


def test_outgoing_headers_reads_agents_run_id() -> None:
    with agents.agent_run(run_id="agent-run-7"):
        headers = outgoing_headers()
    assert headers == {"X-Run-ID": "agent-run-7"}


def test_propagation_does_not_eagerly_import_genai_or_agents() -> None:
    code = (
        "import sys\n"
        "from python_wrap import propagation\n"
        "from python_wrap.logs import log_context\n"
        "from python_wrap.deadline import deadline\n"
        "assert 'python_wrap.genai' not in sys.modules\n"
        "assert 'python_wrap.agents' not in sys.modules\n"
        "with log_context(request_id='r1'), deadline(1.0):\n"
        "    hdrs = propagation.outgoing_headers()\n"
        "assert hdrs['X-Request-ID'] == 'r1'\n"
        "assert 'X-Run-ID' not in hdrs\n"
        "with propagation.incoming_context({'X-Request-ID': 'r2'}):\n"
        "    pass\n"
        "assert 'python_wrap.genai' not in sys.modules\n"
        "assert 'python_wrap.agents' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_budget_headers_tokens_usd_and_exhausted() -> None:
    token_budget = Budget(tokens=1000)
    assert budget_headers(token_budget) == {"X-Budget-Remaining-Tokens": "1000"}
    token_budget.record({"input_tokens": 250, "output_tokens": 150})
    assert budget_headers(token_budget) == {"X-Budget-Remaining-Tokens": "600"}
    # Overspending clamps to 0.
    token_budget.record({"input_tokens": 800, "output_tokens": 200})
    assert budget_headers(token_budget) == {"X-Budget-Remaining-Tokens": "0"}

    usd_budget = Budget(usd=0.05, prices={"m-1": (1.0, 4.0)}, model="m-1")
    assert budget_headers(usd_budget) == {"X-Budget-Remaining-USD": "0.05"}
    # 2000 in ($0.002) + 1000 out ($0.004) = $0.006 -> $0.044 remaining
    usd_budget.record({"input_tokens": 2000, "output_tokens": 1000})
    assert float(budget_headers(usd_budget)["X-Budget-Remaining-USD"]) == pytest.approx(0.044)
    # Exhausted -> clamped to 0
    usd_budget.record({"input_tokens": 0, "output_tokens": 20_000})
    assert float(budget_headers(usd_budget)["X-Budget-Remaining-USD"]) == 0.0

    both = Budget(tokens=5000, usd=1.0, prices={"m-1": (2.0, 8.0)}, model="m-1")
    both.record({"input_tokens": 1000, "output_tokens": 500})
    hdrs = budget_headers(both)
    assert hdrs["X-Budget-Remaining-Tokens"] == "3500"
    assert float(hdrs["X-Budget-Remaining-USD"]) == pytest.approx(0.994)


def test_budget_headers_per_key_per_run_and_custom_remaining() -> None:
    keyed = Budget(tokens=500, per="key", key=lambda u: u)
    keyed.record({"input_tokens": 100, "output_tokens": 50}, key="alice")
    assert budget_headers(keyed, key="alice") == {"X-Budget-Remaining-Tokens": "350"}
    assert budget_headers(keyed, key="bob") == {"X-Budget-Remaining-Tokens": "500"}

    per_run = Budget(tokens=200, per="run")
    with per_run.run() as run_scope:
        per_run.record({"input_tokens": 40, "output_tokens": 10})
        assert budget_headers(per_run) == {"X-Budget-Remaining-Tokens": "150"}
        assert budget_headers(per_run, run=run_scope._run) == {"X-Budget-Remaining-Tokens": "150"}

    class CustomBudget:
        tokens = 100
        usd = 2.0

        def remaining(
            self, *, key: str | None = None, run: str | None = None
        ) -> SimpleNamespace:
            assert key == "k1" and run == "r1"
            return SimpleNamespace(tokens=-5, usd=1.25)

    assert budget_headers(CustomBudget(), key="k1", run="r1") == {
        "X-Budget-Remaining-Tokens": "0",
        "X-Budget-Remaining-USD": "1.25",
    }


def test_parse_headers_dicts_mixed_case_and_asgi_pairs() -> None:
    plain = {
        "X-Request-ID": "req-1",
        "X-Request-Deadline": "1500",
        "X-Run-ID": "run-1",
        "X-Budget-Remaining-Tokens": "4000",
        "X-Budget-Remaining-USD": "0.75",
    }
    ctx = parse_headers(plain, budget=5.0, trust_deadline=True)
    assert ctx == PropagatedContext(
        request_id="req-1",
        deadline=1.5,
        run_id="run-1",
        budget_tokens=4000,
        budget_usd=0.75,
    )
    with pytest.raises(AttributeError):
        ctx.run_id = "other"  # type: ignore[misc]

    # Without trust_deadline, deadline header is ignored and budget is preserved.
    untrusted = parse_headers(plain, budget=5.0, trust_deadline=False)
    assert untrusted.deadline == 5.0
    assert parse_headers(plain).deadline is None

    # Client cannot extend budget.
    clamped = parse_headers({"X-Request-Deadline": "9000"}, budget=2.0, trust_deadline=True)
    assert clamped.deadline == 2.0

    # Mixed-case mapping keys.
    mixed = {
        "x-request-id": "req-mixed",
        "X-rUn-iD": "run-mixed",
        "x-budget-remaining-tokens": "42",
        "X-BUDGET-REMAINING-USD": "0.125",
        "x-request-deadline": "500",
    }
    assert parse_headers(mixed, trust_deadline=True) == PropagatedContext(
        request_id="req-mixed",
        deadline=0.5,
        run_id="run-mixed",
        budget_tokens=42,
        budget_usd=0.125,
    )

    # ASGI-style list of (bytes, bytes) pairs.
    asgi_headers = [
        (b"x-request-id", b"req-asgi"),
        (b"x-request-deadline", b"2000"),
        (b"x-run-id", b"run-asgi"),
        (b"x-budget-remaining-tokens", b"900"),
        (b"x-budget-remaining-usd", b"1.5"),
    ]
    assert parse_headers(asgi_headers, trust_deadline=True) == PropagatedContext(
        request_id="req-asgi",
        deadline=2.0,
        run_id="run-asgi",
        budget_tokens=900,
        budget_usd=1.5,
    )

    assert parse_headers(None, budget=3.0) == PropagatedContext(deadline=3.0)


@pytest.mark.parametrize(
    "bad_deadline,bad_tokens,bad_usd",
    [
        ("not-a-number", "abc", "xyz"),
        ("-100", "-1", "-0.5"),
        ("nan", "nan", "nan"),
        ("NaN", "12.5", "inf"),
        ("inf", "inf", "-inf"),
        ("-inf", "", "   "),
    ],
)
def test_parse_headers_ignores_malformed_negative_and_nonfinite_values(
    bad_deadline: str,
    bad_tokens: str,
    bad_usd: str,
) -> None:
    headers = {
        "X-Request-ID": "   ",
        "X-Run-ID": "",
        "X-Request-Deadline": bad_deadline,
        "X-Budget-Remaining-Tokens": bad_tokens,
        "X-Budget-Remaining-USD": bad_usd,
    }
    ctx = parse_headers(headers, budget=4.0, trust_deadline=True)
    assert ctx == PropagatedContext(
        request_id=None,
        deadline=4.0,
        run_id=None,
        budget_tokens=None,
        budget_usd=None,
    )
    assert deadline_budget(bad_deadline, 4.0, trust=True) == 4.0


def test_incoming_context_binds_and_restores_on_exit_and_exception() -> None:
    assert current_log_context() == {}
    assert remaining() is None
    assert genai.current_context().run_id is None

    headers = {
        "X-Request-ID": "req-in-1",
        "X-Request-Deadline": "3000",
        "X-Run-ID": "run-in-1",
        "X-Budget-Remaining-Tokens": "1200",
        "X-Budget-Remaining-USD": "0.5",
    }

    with incoming_context(headers, budget=10.0, trust_deadline=True) as ctx:
        assert ctx == PropagatedContext(
            request_id="req-in-1",
            deadline=3.0,
            run_id="run-in-1",
            budget_tokens=1200,
            budget_usd=0.5,
        )
        assert current_log_context() == {"request_id": "req-in-1"}
        left = remaining()
        assert left is not None and 0 < left <= 3.0
        assert genai.current_context().run_id == "run-in-1"

    assert current_log_context() == {}
    assert remaining() is None
    assert genai.current_context().run_id is None

    # Exception inside incoming_context still restores outer context cleanly.
    with (
        log_context(request_id="outer-req"),
        deadline(20.0),
        genai.context(run_id="outer-run"),
    ):
        with (
            pytest.raises(RuntimeError, match="boom"),
            incoming_context(headers, trust_deadline=True),
        ):
            assert current_log_context()["request_id"] == "req-in-1"
            assert genai.current_context().run_id == "run-in-1"
            left_inner = remaining()
            assert left_inner is not None and left_inner <= 3.0
            raise RuntimeError("boom")

        assert current_log_context()["request_id"] == "outer-req"
        assert genai.current_context().run_id == "outer-run"
        left_outer = remaining()
        assert left_outer is not None and left_outer > 3.0

    assert current_log_context() == {}
    assert remaining() is None
    assert genai.current_context().run_id is None
