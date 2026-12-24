"""Walk a flaky paginated API, shadow a new implementation, and cap LLM spend and context.

`paginate()` over a `@retry` page fetcher (instant under `fast_mode()`); `shadow_call()` runs a
candidate beside the primary and reports differences; `Budget(shadow=True, soft_ratio=)` warns
without refusing; `llm_retry(on_context_overflow=)` shrinks a prompt that does not fit.
"""

from python_wrap import retry
from python_wrap.llm import Budget, llm_retry
from python_wrap.shadow import ShadowDiff, shadow_call
from python_wrap.streaming import paginate
from python_wrap.testing import fast_mode

# --- paginate + retry + fast_mode -------------------------------------------------------
PAGES = {None: ([1, 2], "b"), "b": ([3, 4], "c"), "c": ([5], None)}
failures = {"b": 1}  # the second page fails once, then succeeds


@retry(max_attempts=3, delay=5, on=ConnectionError)
def fetch_page(cursor):
    if failures.get(cursor):
        failures[cursor] -= 1
        raise ConnectionError("blip")
    return PAGES[cursor]


with fast_mode():  # the 5 s backoff does not really sleep
    got = list(paginate(fetch_page, next_cursor=lambda p: p[1], items=lambda p: p[0]))
print("items:", got)
assert got == [1, 2, 3, 4, 5]

# --- shadow_call ------------------------------------------------------------------------
diffs: list[ShadowDiff] = []


def price_v1(qty: int) -> int:
    return qty * 10


def price_v2(qty: int) -> int:
    return qty * 10 + (1 if qty > 5 else 0)  # a bug only large orders reveal


priced = shadow_call(price_v1, price_v2, on_diff=diffs.append)
assert [priced(2), priced(9)] == [20, 90]  # callers only ever see the primary's result
priced.wait()
print("diffs:", [(d.primary_result, d.candidate_result) for d in diffs])
assert len(diffs) == 1 and (diffs[0].primary_result, diffs[0].candidate_result) == (90, 91)

# --- Budget(shadow=True, soft_ratio=) ---------------------------------------------------
warned: list[str] = []
budget = Budget(
    tokens=100,
    shadow=True,
    soft_ratio=0.5,
    on_soft_limit=lambda scope, spend: warned.append(f"{spend.tokens} tokens"),
    name="demo-budget",
)
budget.record((60, 0))  # 60 % of the budget: the soft limit fires once
budget.record((60, 0))  # over the hard limit: shadow mode reports it but does not refuse
print("soft limit:", warned, "| exhausted:", budget.exhausted())
assert warned == ["60 tokens"] and budget.exhausted()


# --- llm_retry(on_context_overflow=) ----------------------------------------------------
class ContextLengthError(Exception):
    code = "context_length_exceeded"


def shrink(args, kwargs):
    (prompt,) = args
    return (prompt[-10:],), kwargs


@llm_retry(max_attempts=2, delay=0, on_context_overflow=shrink)
def complete(prompt: str) -> str:
    if len(prompt) > 10:
        raise ContextLengthError("maximum context length exceeded")
    return f"answered {len(prompt)} chars"


result = complete("x" * 500)
print(result)
assert result == "answered 10 chars"
