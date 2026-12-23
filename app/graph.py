import os

from langchain_anthropic import ChatAnthropic
from langgraph.prebuilt import create_react_agent

from app.history import limit_history
from app.prompts import SYSTEM_PROMPT
from app.tools_k8s import (
    get_deployment,
    get_pod,
    get_pod_logs,
    list_deployments,
    list_events,
    list_nodes,
    list_pods,
)
from app.tools_k8s_mutations import delete_pod, restart_deployment, scale_deployment

TOOLS = [
    list_pods,
    list_nodes,
    list_events,
    list_deployments,
    get_pod,
    get_deployment,
    get_pod_logs,
    restart_deployment,
    scale_deployment,
    delete_pod,
]


def build_agent(checkpointer=None):
    # LangFuse's LangChain callback records every model call. The Anthropic SDK's own
    # spans would reach LangFuse too and double all token counts.
    os.environ.setdefault("ANTHROPIC_OPEN_TELEMETRY", "false")
    # Each call in a question repeats the previous prompt and adds to it, so cache it.
    llm = ChatAnthropic(
        model="claude-haiku-5-5",
        model_kwargs={"cache_control": {"type": "ephemeral"}},
    )
    return create_react_agent(
        llm,
        TOOLS,
        prompt=SYSTEM_PROMPT,
        pre_model_hook=limit_history,
        checkpointer=checkpointer,
    )
