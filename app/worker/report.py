from typing import Any

from app.investigations.models import ToolExecution

_SUCCESS_STATUSES = {"SUCCEEDED", "SUCCESS"}


def build_report(
    executions: list[ToolExecution], tool_names: tuple[str, ...], *, partial: bool
) -> dict[str, Any]:
    """Summarise the latest execution of each tool into a report."""
    latest = {e.tool_name: e for e in executions if e.tool_name in tool_names}
    evidence: dict[str, Any] = {}
    failures: dict[str, str | None] = {}
    for name in tool_names:
        execution = latest.get(name)
        if execution is None:
            failures[name] = "not_run"
        elif execution.status in _SUCCESS_STATUSES:
            result = execution.result or {}
            items = result.get("items")
            evidence[name] = {
                "item_count": len(items) if isinstance(items, list) else 0,
                "truncated": bool(result.get("truncated", False)),
                "result": result,
            }
        else:
            failures[name] = execution.error
    summary = (
        f"Evidence collected from {len(evidence)} of {len(tool_names)} sources"
        + (f"; unavailable: {', '.join(sorted(failures))}." if failures else ".")
    )
    return {
        "partial": partial or bool(failures),
        "summary": summary,
        "sources_succeeded": sorted(evidence),
        "sources_failed": failures,
        "evidence": evidence,
    }
