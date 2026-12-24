from typing import NotRequired, TypedDict


class ToolResult(TypedDict):
    ok: bool
    items: list[dict]
    error: str | None
    healthy: NotRequired[dict[str, list[str]]]  # list_pods only
