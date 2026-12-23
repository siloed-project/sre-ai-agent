from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from app.tools_k8s_mutations import delete_pod, restart_deployment, scale_deployment

MAX_PAST_TURNS = 10
MAX_PAST_TOKENS = 20_000
MAX_TURN_TOKENS = 200_000

_MUTATIONS = {t.name for t in (restart_deployment, scale_deployment, delete_pod)}


class TokenBudgetExceeded(RuntimeError):
    """The current question used its token budget. The message is shown to the user."""


def _split_turns(messages: list) -> list[list]:
    """Group messages into turns, each starting at a user message."""
    turns: list[list] = []
    for message in messages:
        if isinstance(message, HumanMessage) or not turns:
            turns.append([])
        turns[-1].append(message)
    return turns


def _question_and_answer(turn: list) -> list:
    """Reduce a finished turn to its question and final answer; [] if unanswered."""
    last = turn[-1]
    if not isinstance(last, AIMessage) or last.tool_calls or not last.text:
        return []
    return [turn[0], AIMessage(content=str(last.text), id=last.id)]


def _check_budget(turn: list) -> None:
    used = sum(
        m.usage_metadata["total_tokens"]
        for m in turn
        if isinstance(m, AIMessage) and m.usage_metadata
    )
    if used < MAX_TURN_TOKENS:
        return
    text = (
        f"Stopped: this question used {used:,} tokens (limit {MAX_TURN_TOKENS:,}). "
        "Try a narrower question."
    )
    mutations = [
        f"{m.name}: {m.content}"
        for m in turn
        if isinstance(m, ToolMessage) and m.name in _MUTATIONS
    ]
    if mutations:
        text += "\n\nMutation results before stopping:\n" + "\n".join(mutations)
    raise TokenBudgetExceeded(text)


def limit_history(state: dict) -> dict:
    """Pre-model hook: bound what the model sees without changing stored history.

    The current turn is always sent whole, so tool calls stay paired with their
    results, including a mutation resumed after approval. Because past turns are
    trimmed independently of it, the prompt prefix is stable within a turn.
    """
    *past, current = _split_turns(state["messages"])
    _check_budget(current)

    kept: list = []
    answered = [pair for pair in map(_question_and_answer, past) if pair]
    for pair in reversed(answered[-MAX_PAST_TURNS:]):
        # Two characters per token overestimates on purpose: Kubernetes names and
        # JSON tokenize far less efficiently than prose.
        if count_tokens_approximately(pair + kept, chars_per_token=2) > MAX_PAST_TOKENS:
            break
        kept = pair + kept
    return {"llm_input_messages": kept + current}
