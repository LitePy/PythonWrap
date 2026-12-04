"""The real provider models keep their configuration when rebuilt without SDK retries."""

from __future__ import annotations

from importlib import import_module

import pytest

from python_wrap.adapters.langchain import PythonWrapCallback, guard_chat_model
from python_wrap.events import listening
from python_wrap.llm import Budget
from python_wrap.testing import fake_clock

pytestmark = pytest.mark.sdk


@pytest.mark.parametrize(
    ("provider", "operation"),
    [("openai", "tools"), ("anthropic", "tools"), ("openai", "agent"), ("openai", "structured")],
    ids=["openai", "anthropic", "openai-agent", "openai-structured"],
)
def test_bound_provider_retries_and_charges_once(provider, operation):
    integration = pytest.importorskip(f"langchain_{provider}")
    agents = pytest.importorskip("langchain.agents") if operation == "agent" else None
    model_type = integration.ChatOpenAI if provider == "openai" else integration.ChatAnthropic
    sdk = import_module(provider)
    http = import_module(
        next(
            cls.__module__.split(".")[0]
            for cls in sdk.DefaultHttpxClient.__mro__
            if cls.__module__.startswith(("httpx.", "httpx2."))
        )
    )
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) <= 2:
            return http.Response(429, json={"error": {"message": "slow down"}})
        if provider == "openai":
            content = '{"answer":"done"}' if operation == "structured" else "done"
            return http.Response(
                200,
                json={
                    "id": "chatcmpl-test",
                    "object": "chat.completion",
                    "model": "gpt-4o-mini",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                },
            )
        return http.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "done"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    def lookup(city: str) -> str:
        """Look up a city."""
        return city

    with http.Client(transport=http.MockTransport(respond)) as client:
        model = model_type(
            model="gpt-4o-mini" if provider == "openai" else "claude-sonnet-4-6",
            api_key="test-key",
            base_url="https://provider.test",
            http_client=client,
            max_retries=None if provider == "openai" else 2,
        )
        budget = Budget(tokens=1000)
        guarded = guard_chat_model(model, budget=budget, attempts=3, retry={"delay": 0})
        events = []
        config = {"callbacks": [PythonWrapCallback(budget=budget)]}
        with fake_clock(), listening(events.append):
            if agents is not None:
                graph = agents.create_agent(guarded, tools=[lookup])
                outcome = graph.invoke({"messages": [{"role": "user", "content": "hello"}]}, config)
                result = outcome["messages"][-1]
            elif operation == "structured":
                from pydantic import BaseModel

                class Reply(BaseModel):
                    answer: str

                structured = guarded.with_structured_output(
                    Reply, method="json_mode", include_raw=True
                )
                parsed = structured.invoke("Return JSON", config=config)
                assert parsed["parsed"].answer == "done"
                result = parsed["raw"]
            else:
                result = guarded.bind_tools([lookup]).invoke("hello", config=config)

    assert result.usage_metadata["total_tokens"] == 15
    assert guarded.model.max_retries == 0
    assert len(requests) == 3
    assert sum(event.name == "retry.attempt_failed" for event in events) == 2
    assert all(request.url.host == "provider.test" for request in requests)
    for request in requests:
        if provider == "anthropic" and "x-api-key" in request.headers:
            assert request.headers["x-api-key"] == "test-key"
        else:
            assert request.headers["authorization"] == "Bearer test-key"
    assert budget.spent().tokens == 15
