"""Unit tests for forced final synthesis and _tool_node hardening in agent/relief_agent.py."""

from __future__ import annotations

import sys
import types

try:
    import pypdf as _pypdf  # noqa: F401
except ModuleNotFoundError:
    _stub = types.ModuleType("pypdf")
    _stub.PdfReader = object
    sys.modules["pypdf"] = _stub

from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool


class _FakeBoundModel:
    def __init__(self, responses: list[AIMessage], bound_calls: list[list]):
        self._responses = list(responses)
        self._bound_calls = bound_calls

    def invoke(self, messages):
        self._bound_calls.append(list(messages))
        if not self._responses:
            return AIMessage(content="default bound response")
        return self._responses.pop(0)


class _FakeModel:
    """Fake chat model that tracks bound vs unbound invocations separately."""

    def __init__(self, bound_responses: list[AIMessage], unbound_responses: list):
        self._bound_responses = list(bound_responses)
        self._unbound_responses = list(unbound_responses)
        self.bind_tools_calls: list[list] = []
        self.bound_invocations: list[list] = []
        self.unbound_invocations: list[list] = []

    def bind_tools(self, tools):
        self.bind_tools_calls.append(list(tools))
        return _FakeBoundModel(self._bound_responses, self.bound_invocations)

    def invoke(self, messages):
        self.unbound_invocations.append(list(messages))
        if not self._unbound_responses:
            return AIMessage(content="")
        nxt = self._unbound_responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _make_fake_tools():
    calls: list[tuple[str, dict]] = []

    @tool
    def alpha_tool(country: str, metric: str = "funding") -> str:
        """Return sample evidence for a country."""
        calls.append(("alpha_tool", {"country": country, "metric": metric}))
        return f"Evidence for {country} ({metric}): 42% funded [Source: FTS]."

    @tool
    def beta_tool(query: str) -> str:
        """Return sample search evidence."""
        calls.append(("beta_tool", {"query": query}))
        return f"Search result for {query}: 1.2M displaced [Source: UNHCR]."

    @tool
    def huge_tool(country: str) -> str:
        """Return an oversized payload."""
        calls.append(("huge_tool", {"country": country}))
        return "X" * 25_000

    return [alpha_tool, beta_tool, huge_tool], calls


def _build_with_fake_tools(monkeypatch, fake_model, tools, **kwargs):
    import agent.relief_agent as ra

    monkeypatch.setattr(ra, "get_tools_for_mode", lambda mode="analyst", role="free": list(tools))
    monkeypatch.setattr(ra, "_build_system_prompt", lambda **kw: "TEST SYSTEM PROMPT")
    return ra.build_agent(fake_model, **kwargs)


class TestForcedFinalSynthesis:
    def test_uses_unbound_model_and_trailing_human_message(self, monkeypatch):
        tools, tool_calls = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c1", "name": "alpha_tool", "args": {"country": "SDN"}}],
                )
            ],
            unbound_responses=[
                AIMessage(content="Sudan is 42% funded according to FTS."),
            ],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=1)
        result = graph.invoke({"messages": [HumanMessage(content="How funded is Sudan?")]})

        # bind_tools([]) must NOT be called
        assert len(fake_model.bind_tools_calls) == 1
        assert len(fake_model.bind_tools_calls[0]) == len(tools)

        # Unbound model was invoked with a trailing HumanMessage (not SystemMessage)
        assert len(fake_model.unbound_invocations) == 1
        synth_msgs = fake_model.unbound_invocations[0]
        assert isinstance(synth_msgs[-1], HumanMessage)
        assert not isinstance(synth_msgs[-1], SystemMessage)

        final_msg = result["messages"][-1]
        assert isinstance(final_msg, AIMessage)
        assert not final_msg.tool_calls
        assert "42% funded" in final_msg.content
        assert len(tool_calls) == 1

    def test_strips_residual_tool_calls_when_text_is_present(self, monkeypatch):
        tools, tool_calls = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c1", "name": "alpha_tool", "args": {"country": "SDN"}}],
                )
            ],
            unbound_responses=[
                AIMessage(
                    content=[{"type": "text", "text": "Sudan funding stands at 42% (FTS)."}],
                    tool_calls=[{"id": "c2", "name": "beta_tool", "args": {"query": "extra"}}],
                )
            ],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=1)
        result = graph.invoke({"messages": [HumanMessage(content="Sudan funding?")]})

        final_msg = result["messages"][-1]
        assert isinstance(final_msg, AIMessage)
        assert not final_msg.tool_calls
        assert "42%" in final_msg.content
        # Only the first tool ran; residual tool_call was stripped and never executed
        assert len(tool_calls) == 1
        assert len(fake_model.unbound_invocations) == 1

    def test_plain_text_retry_when_first_synthesis_returns_empty_text(self, monkeypatch):
        tools, _ = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c1", "name": "alpha_tool", "args": {"country": "SDN"}}],
                )
            ],
            unbound_responses=[
                # First unbound call emits only tool_calls with empty text
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c2", "name": "beta_tool", "args": {"query": "more"}}],
                ),
                # Second unbound call (clean plain-text retry) succeeds
                AIMessage(content="Clean synthesis: Sudan is 42% funded (FTS)."),
            ],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=1)
        result = graph.invoke({"messages": [HumanMessage(content="Sudan funding?")]})

        assert len(fake_model.unbound_invocations) == 2
        retry_msgs = fake_model.unbound_invocations[1]
        assert len(retry_msgs) == 2
        assert isinstance(retry_msgs[0], SystemMessage)
        assert isinstance(retry_msgs[1], HumanMessage)
        # Zero tool-call history in the clean retry
        assert not any(isinstance(m, ToolMessage) for m in retry_msgs)
        assert "Sudan funding?" in retry_msgs[1].content
        assert "42% funded" in retry_msgs[1].content

        final_msg = result["messages"][-1]
        assert not final_msg.tool_calls
        assert "Clean synthesis" in final_msg.content

    def test_plain_text_retry_when_first_synthesis_raises(self, monkeypatch):
        tools, _ = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c1", "name": "alpha_tool", "args": {"country": "SYR"}}],
                )
            ],
            unbound_responses=[
                RuntimeError("400: tool messages require tools"),
                AIMessage(content="Recovered synthesis: Syria is 42% funded (FTS)."),
            ],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=1)
        result = graph.invoke({"messages": [HumanMessage(content="Syria funding?")]})

        assert len(fake_model.unbound_invocations) == 2
        assert "Recovered synthesis" in result["messages"][-1].content

    def test_fallback_only_when_both_synthesis_attempts_fail(self, monkeypatch):
        tools, _ = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c1", "name": "alpha_tool", "args": {"country": "SDN"}}],
                )
            ],
            unbound_responses=[
                AIMessage(content="", tool_calls=[{"id": "c2", "name": "beta_tool", "args": {"query": "x"}}]),
                AIMessage(content="   "),
            ],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=1)
        result = graph.invoke({"messages": [HumanMessage(content="Sudan?")]})

        assert len(fake_model.unbound_invocations) == 2
        final_msg = result["messages"][-1]
        assert not final_msg.tool_calls
        assert "tool budget" in final_msg.content.lower()


class TestToolNodeHardening:
    def test_per_call_budget_cap_blocks_excess_parallel_calls(self, monkeypatch):
        tools, tool_calls = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "c1", "name": "alpha_tool", "args": {"country": "SDN"}},
                        {"id": "c2", "name": "alpha_tool", "args": {"country": "SYR"}},
                        {"id": "c3", "name": "beta_tool", "args": {"query": "Sudan"}},
                        {"id": "c4", "name": "beta_tool", "args": {"query": "Syria"}},
                    ],
                )
            ],
            unbound_responses=[AIMessage(content="Synthesized SDN + SYR from 2 calls.")],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=2)
        result = graph.invoke({"messages": [HumanMessage(content="Compare SDN and SYR")]})

        # Exactly 2 tools executed; excess 2 were skipped with budget ToolMessages
        assert len(tool_calls) == 2
        tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        assert len(tool_msgs) == 4
        assert "budget" in tool_msgs[2].content.lower()
        assert "budget" in tool_msgs[3].content.lower()
        assert tool_msgs[2].additional_kwargs.get("budget_skipped") is True
        assert tool_msgs[3].additional_kwargs.get("budget_skipped") is True
        assert "Synthesized SDN + SYR" in result["messages"][-1].content

    def test_each_executed_tool_carries_its_own_duration(self, monkeypatch):
        tools, _ = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "c1", "name": "alpha_tool", "args": {"country": "SDN"}},
                        {"id": "c2", "name": "beta_tool", "args": {"query": "Sudan"}},
                    ],
                )
            ],
            unbound_responses=[AIMessage(content="Done.")],
        )
        import agent.relief_agent as ra

        ticks = iter([0.0, 1.5, 10.0, 10.25])
        monkeypatch.setattr(ra, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=2)
        result = graph.invoke({"messages": [HumanMessage(content="Sudan")]})
        tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        assert [m.additional_kwargs.get("duration_ms") for m in tool_msgs] == [1500, 250]

    def test_deduplicates_identical_calls_in_same_batch_without_burning_budget(self, monkeypatch):
        tools, tool_calls = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "c1", "name": "alpha_tool", "args": {"country": "SDN", "metric": "funding"}},
                        # Same args in different key order -> canonical duplicate
                        {"id": "c2", "name": "alpha_tool", "args": {"metric": "funding", "country": "SDN"}},
                        # Second distinct call should still fit in budget=2 because c2 didn't burn budget
                        {"id": "c3", "name": "beta_tool", "args": {"query": "Sudan"}},
                    ],
                )
            ],
            unbound_responses=[AIMessage(content="Final answer using both distinct calls.")],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=2)
        result = graph.invoke({"messages": [HumanMessage(content="Sudan overview")]})

        assert len(tool_calls) == 2
        assert tool_calls[0][0] == "alpha_tool"
        assert tool_calls[1][0] == "beta_tool"

        tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        assert len(tool_msgs) == 3
        assert "duplicate" in tool_msgs[1].content.lower()
        assert tool_msgs[1].additional_kwargs.get("deduped") is True
        assert "1.2M displaced" in tool_msgs[2].content

    def test_deduplicates_identical_calls_across_rounds_in_same_turn(self, monkeypatch):
        tools, tool_calls = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c1", "name": "alpha_tool", "args": {"country": "SDN"}}],
                ),
                # Second round repeats the exact same call plus a new one
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "c2", "name": "alpha_tool", "args": {"country": "SDN"}},
                        {"id": "c3", "name": "beta_tool", "args": {"query": "SDN"}},
                    ],
                ),
            ],
            unbound_responses=[AIMessage(content="Done after 2 distinct calls.")],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=2)
        result = graph.invoke({"messages": [HumanMessage(content="Sudan")]})

        assert len(tool_calls) == 2
        tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        assert len(tool_msgs) == 3
        assert tool_msgs[1].additional_kwargs.get("deduped") is True
        assert "1.2M displaced" in tool_msgs[2].content

    def test_truncates_oversized_tool_output(self, monkeypatch):
        tools, tool_calls = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c1", "name": "huge_tool", "args": {"country": "SDN"}}],
                )
            ],
            unbound_responses=[AIMessage(content="Synthesized after truncation.")],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=1)
        result = graph.invoke({"messages": [HumanMessage(content="Get huge data")]})

        assert len(tool_calls) == 1
        tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        assert len(tool_msgs) == 1
        assert len(tool_msgs[0].content) <= 16_000
        assert "output truncated" in tool_msgs[0].content.lower()
        assert "characters omitted" in tool_msgs[0].content.lower()

    def test_repeated_identical_tool_calls_trigger_forced_synthesis_instead_of_looping(self, monkeypatch):
        tools, tool_calls = _make_fake_tools()
        # Model keeps repeating the exact same tool call well below max_tool_calls=8
        repeated_responses = [
            AIMessage(
                content="",
                tool_calls=[{"id": f"c{i}", "name": "alpha_tool", "args": {"country": "SDN"}}],
            )
            for i in range(1, 12)
        ]
        fake_model = _FakeModel(
            bound_responses=repeated_responses,
            unbound_responses=[AIMessage(content="Forced synthesis after duplicate loop: Sudan is 42% funded.")],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=8)
        result = graph.invoke(
            {"messages": [HumanMessage(content="Sudan funding?")]},
            config={"recursion_limit": 25},
        )

        # Underlying tool ran only once; forced synthesis broke the loop after 2 deduped rounds
        assert len(tool_calls) == 1
        assert len(fake_model.bound_invocations) == 3
        assert len(fake_model.unbound_invocations) == 1
        final_msg = result["messages"][-1]
        assert isinstance(final_msg, AIMessage)
        assert not final_msg.tool_calls
        assert "42% funded" in final_msg.content

    def test_all_deduped_multi_call_batch_triggers_forced_synthesis_immediately(self, monkeypatch):
        tools, tool_calls = _make_fake_tools()
        fake_model = _FakeModel(
            bound_responses=[
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c1", "name": "alpha_tool", "args": {"country": "SDN"}}],
                ),
                # Second round emits two duplicate calls and zero new calls
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "c2", "name": "alpha_tool", "args": {"country": "SDN"}},
                        {"id": "c3", "name": "alpha_tool", "args": {"country": "SDN"}},
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[{"id": "c4", "name": "alpha_tool", "args": {"country": "SDN"}}],
                ),
            ],
            unbound_responses=[AIMessage(content="Synthesized immediately after duplicate batch.")],
        )

        graph = _build_with_fake_tools(monkeypatch, fake_model, tools, max_tool_calls=8)
        result = graph.invoke(
            {"messages": [HumanMessage(content="Sudan funding?")]},
            config={"recursion_limit": 25},
        )

        assert len(tool_calls) == 1
        assert len(fake_model.bound_invocations) == 2
        assert len(fake_model.unbound_invocations) == 1
        assert "Synthesized immediately" in result["messages"][-1].content
