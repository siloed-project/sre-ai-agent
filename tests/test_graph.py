from unittest.mock import MagicMock, patch


@patch("app.graph.create_react_agent")
@patch("app.graph.ChatAnthropic")
def test_build_agent_returns_runnable(mock_anthropic_cls, mock_create_react):
    mock_anthropic_cls.return_value = MagicMock()
    mock_create_react.return_value = MagicMock()
    from app.graph import build_agent

    agent = build_agent()

    assert hasattr(agent, "invoke")
    mock_anthropic_cls.assert_called_once_with(
        model="claude-haiku-5-5",
        model_kwargs={"cache_control": {"type": "ephemeral"}},
    )
    mock_create_react.assert_called_once()


@patch("app.graph.ChatAnthropic")
def test_build_agent_registers_all_tools(mock_anthropic_cls):
    mock_anthropic_cls.return_value = MagicMock()
    from app.graph import TOOLS

    assert len(TOOLS) == 10
    tool_names = {t.name for t in TOOLS}
    assert tool_names == {
        "list_pods",
        "list_nodes",
        "list_events",
        "list_deployments",
        "get_pod",
        "get_deployment",
        "get_pod_logs",
        "restart_deployment",
        "scale_deployment",
        "delete_pod",
    }


@patch("app.graph.create_react_agent")
@patch("app.graph.ChatAnthropic")
def test_build_agent_passes_checkpointer(mock_anthropic_cls, mock_create_react):
    mock_anthropic_cls.return_value = MagicMock()
    mock_cp = MagicMock()
    from app.graph import build_agent

    build_agent(checkpointer=mock_cp)

    _, kwargs = mock_create_react.call_args
    assert kwargs["checkpointer"] is mock_cp


@patch("app.graph.create_react_agent")
def test_build_agent_disables_sdk_tracing(mock_create_react, monkeypatch):
    """LangFuse already records each call; SDK spans would count tokens twice."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("ANTHROPIC_OPEN_TELEMETRY", raising=False)
    from app.graph import build_agent

    build_agent()

    llm = mock_create_react.call_args.args[0]
    assert llm._client.open_telemetry["traces"]["enabled"] is False
