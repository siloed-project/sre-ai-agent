import sqlite3
from unittest.mock import patch

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from app.graph import build_agent
from app.history import (
    MAX_PAST_TURNS,
    MAX_TURN_TOKENS,
    TokenBudgetExceeded,
    limit_history,
)


def _usage(total: int) -> dict:
    return {"input_tokens": total, "output_tokens": 0, "total_tokens": total}


def _call(name="list_pods", args=None, call_id="c1", tokens=0):
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args or {}, "id": call_id}],
        usage_metadata=_usage(tokens),
    )


def _turn(n: int, answer: str | None = None) -> list:
    return [
        HumanMessage(content=f"question {n}"),
        _call(call_id=f"call-{n}"),
        ToolMessage(content=f"raw pods {n}", tool_call_id=f"call-{n}", name="list_pods"),
        AIMessage(content=answer or f"answer {n}"),
    ]


def _view(messages: list) -> list:
    return limit_history({"messages": messages})["llm_input_messages"]


def test_past_turns_keep_only_question_and_answer():
    view = _view(_turn(1) + [HumanMessage(content="question 2")])

    assert [(m.type, m.content) for m in view] == [
        ("human", "question 1"),
        ("ai", "answer 1"),
        ("human", "question 2"),
    ]


def test_past_answer_drops_thinking_blocks():
    past = [
        HumanMessage(content="question 1"),
        AIMessage(content=[
            {"type": "thinking", "thinking": "hmm", "signature": "sig"},
            {"type": "text", "text": "answer 1"},
        ]),
    ]
    assert _view(past + [HumanMessage(content="question 2")])[1].content == "answer 1"


def test_current_turn_is_never_trimmed():
    current = [
        HumanMessage(content="question 2"),
        _call(call_id="now"),
        ToolMessage(content="x" * 500_000, tool_call_id="now", name="list_pods"),
    ]
    assert _view(_turn(1) + current)[-3:] == current


def test_unanswered_past_turns_are_dropped():
    failed = [HumanMessage(content="API call failed")]
    unresolved_approval = [
        HumanMessage(content="restart it"),
        _call("restart_deployment", {"namespace": "demo", "name": "api"}, "expired"),
    ]
    view = _view(failed + unresolved_approval + [HumanMessage(content="next")])

    assert [m.content for m in view] == ["next"]


def test_only_recent_past_turns_are_kept():
    messages = [m for n in range(MAX_PAST_TURNS + 5) for m in _turn(n)]
    view = _view(messages + [HumanMessage(content="now")])

    assert len(view) == 2 * MAX_PAST_TURNS + 1
    assert view[0].content == "question 5"


def test_oversized_past_answers_are_dropped_oldest_first():
    messages = _turn(1, "a" * 30_000) + _turn(2, "b" * 30_000)
    view = _view(messages + [HumanMessage(content="now")])

    assert [m.content[:10] for m in view] == ["question 2", "b" * 10, "now"]


def test_budget_counts_only_the_current_turn():
    past = [HumanMessage(content="old"), _call(tokens=MAX_TURN_TOKENS)]
    past += [ToolMessage(content="r", tool_call_id="c1"), AIMessage(content="done")]

    assert _view(past + [HumanMessage(content="new")])[-1].content == "new"


def test_budget_stops_the_turn():
    messages = [
        HumanMessage(content="q"),
        _call(tokens=MAX_TURN_TOKENS),
        ToolMessage(content="r", tool_call_id="c1", name="list_pods"),
    ]
    with pytest.raises(TokenBudgetExceeded) as exc:
        limit_history({"messages": messages})
    assert "restart_deployment" not in str(exc.value)


def test_budget_message_reports_a_mutation_that_already_ran():
    messages = [
        HumanMessage(content="q"),
        _call("restart_deployment", tokens=MAX_TURN_TOKENS),
        ToolMessage(
            content='{"ok": true}', tool_call_id="c1", name="restart_deployment"
        ),
    ]
    with pytest.raises(TokenBudgetExceeded, match=r'restart_deployment: {"ok": true}'):
        limit_history({"messages": messages})


class ScriptedModel(BaseChatModel):
    """Replays scripted responses and records the messages it was sent."""

    responses: list
    seen: list = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(messages)
        return ChatResult(
            generations=[ChatGeneration(message=self.responses[len(self.seen) - 1])]
        )


def _agent(responses):
    model = ScriptedModel(responses=responses, seen=[])
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    with patch("app.graph.ChatAnthropic", return_value=model):
        return build_agent(checkpointer=SqliteSaver(conn)), model


CONFIG = {"configurable": {"thread_id": "t"}}


def _ask(agent, text):
    return agent.invoke({"messages": [HumanMessage(content=text)]}, config=CONFIG)


@patch("app.tools_k8s.client.CoreV1Api")
def test_agent_sends_trimmed_history_but_stores_all_of_it(core):
    core.return_value.list_pod_for_all_namespaces.return_value.items = []
    agent, model = _agent([_call(), AIMessage(content="one"), AIMessage(content="two")])

    _ask(agent, "first")
    _ask(agent, "second")

    assert [m.type for m in model.seen[1]] == ["system", "human", "ai", "tool"]
    assert [m.type for m in model.seen[2]] == ["system", "human", "ai", "human"]
    assert isinstance(model.seen[2][0], SystemMessage)
    stored = agent.get_state(CONFIG).values["messages"]
    assert [m.type for m in stored] == ["human", "ai", "tool", "ai", "human", "ai"]


@pytest.mark.parametrize("approved", [True, False])
@patch("app.tools_k8s_mutations.client.AppsV1Api")
def test_approval_survives_trimming(apps, approved):
    mutation = _call("restart_deployment", {"namespace": "demo", "name": "api"}, "m1")
    agent, model = _agent([AIMessage(content="one"), mutation, AIMessage(content="ok")])

    _ask(agent, "first")
    assert _ask(agent, "restart api")["__interrupt__"]
    result = agent.invoke(Command(resume=approved), config=CONFIG)

    assert result["messages"][-1].content == "ok"
    assert apps.return_value.patch_namespaced_deployment.call_count == int(approved)
    assert model.seen[2][-1].type == "tool"
    assert model.seen[2][-2].tool_calls[0]["id"] == "m1"
