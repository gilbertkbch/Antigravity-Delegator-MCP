"""Async approval interactor using MCP Elicitation form checkboxes."""

from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any

from ..interfaces import ApprovalDecision, ComponentVersionStatus, UpdatePlan

SELECTION_MODEL_NAME = "UpdateSelection"
_COMPONENT_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _truncate(text: str | None, limit: int = 500) -> str:
    if not text:
        return ""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 1:
        return "…"
    return cleaned[: limit - 1].rstrip() + "…"


def _component_description(status: ComponentVersionStatus) -> str:
    installed = status.installed_version or "unknown"
    latest = status.latest_version or "unknown"
    parts = [f"Update {status.component} from {installed} to {latest}."]
    if status.release_notes:
        parts.append(f"Notes: {_truncate(status.release_notes)}")
    if status.release_url:
        parts.append(f"Release: {status.release_url}")
    return " ".join(parts)


def build_update_elicitation(plan: UpdatePlan) -> tuple[str, dict[str, Any]]:
    """Build the elicitation message and boolean-checkbox schema for ``plan``."""

    updatable = [status for status in plan.components if status.update_available]
    lines = ["The following component updates are available:"]
    properties: dict[str, dict[str, Any]] = {}
    required: list[str] = []
    for status in updatable:
        installed = status.installed_version or "unknown"
        latest = status.latest_version or "unknown"
        lines.append(f"- {status.component}: {installed} -> {latest}")
        if status.release_notes:
            lines.append(f"  Notes: {_truncate(status.release_notes)}")
        if status.release_url:
            lines.append(f"  Release: {status.release_url}")
        properties[status.component] = {
            "type": "boolean",
            "title": f"Update {status.component}",
            "description": _component_description(status),
            "default": True,
        }
        required.append(status.component)
    lines.append("")
    lines.append(
        "Check the components to update and accept, or decline/cancel to skip."
    )
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
    }
    if required:
        schema["required"] = required
    return "\n".join(lines), schema


def _extract_content(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        nested = result.get("content")
        if isinstance(nested, dict):
            return nested
        if "action" in result and isinstance(result.get("data"), dict):
            return result["data"]
        return result
    content = getattr(result, "content", None)
    if isinstance(content, dict):
        return content
    data = getattr(result, "data", None)
    if data is not None:
        dump = getattr(data, "model_dump", None)
        if callable(dump):
            try:
                dumped = dump()
                if isinstance(dumped, dict):
                    return dumped
            except Exception:
                pass
        fallback = getattr(data, "dict", None)
        if callable(fallback):
            try:
                dumped = fallback()
                if isinstance(dumped, dict):
                    return dumped
            except Exception:
                pass
        if isinstance(data, dict):
            return data
    return {}


async def _maybe_await(outcome: Any) -> Any:
    if inspect.isawaitable(outcome):
        return await outcome
    return outcome


def _schema_kwargs(fn: Any, message: str, schema: dict[str, Any]) -> dict[str, Any]:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    if "requested_schema" in params:
        return {"message": message, "requested_schema": schema}
    if "schema" in params:
        return {"message": message, "schema": schema}
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        return {"message": message, "requested_schema": schema}
    return {"message": message, "requested_schema": schema}


class McpElicitationInteractor:
    """Present update checkboxes through an MCP context's elicitation form."""

    source = "mcp_elicitation"

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx

    async def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
        updatable = [status for status in plan.components if status.update_available]
        if not updatable:
            return ApprovalDecision(
                approved=False,
                selected_components=(),
                reason="No updates available",
                source=self.source,
            )
        message, schema = build_update_elicitation(plan)
        try:
            result = await self._elicit(message, schema, updatable)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return ApprovalDecision(
                approved=False,
                selected_components=(),
                reason=f"Elicitation failed: {exc}",
                source=self.source,
            )
        if result is None:
            return ApprovalDecision(
                approved=False,
                selected_components=(),
                reason="Elicitation unavailable",
                source=self.source,
            )
        action = getattr(result, "action", None)
        if action is None and isinstance(result, dict):
            action = result.get("action")
        if action != "accept":
            if action == "decline":
                reason = "declined"
            elif action == "cancel":
                reason = "cancelled"
            else:
                reason = f"elicitation returned {action!r}"
            return ApprovalDecision(
                approved=False,
                selected_components=(),
                reason=reason,
                source=self.source,
            )
        content = _extract_content(result)
        selected = tuple(
            status.component
            for status in updatable
            if content.get(status.component) is True
        )
        if not selected:
            return ApprovalDecision(
                approved=False,
                selected_components=(),
                reason="No components selected",
                source=self.source,
            )
        return ApprovalDecision(
            approved=True,
            selected_components=selected,  # type: ignore[arg-type]
            reason="approved via MCP elicitation",
            source=self.source,
        )

    async def _elicit(
        self,
        message: str,
        schema: dict[str, Any],
        updatable: list[ComponentVersionStatus],
    ) -> Any:
        ctx = self._ctx
        elicit_form = getattr(ctx, "elicit_form", None)
        if callable(elicit_form):
            kwargs = _schema_kwargs(elicit_form, message, schema)
            return await _maybe_await(elicit_form(**kwargs))
        elicit = getattr(ctx, "elicit", None)
        if callable(elicit):
            model = self._build_pydantic_model(updatable)
            return await _maybe_await(elicit(message, schema=model))
        session = None
        request_context = getattr(ctx, "request_context", None)
        if request_context is not None:
            session = getattr(request_context, "session", None)
        if session is None:
            session = getattr(ctx, "session", None)
        session_elicit = getattr(session, "elicit_form", None)
        if callable(session_elicit):
            related_id = getattr(ctx, "request_id", None)
            try:
                outcome = session_elicit(
                    message=message,
                    requested_schema=schema,
                    related_request_id=related_id,
                )
            except TypeError:
                outcome = session_elicit(message=message, requested_schema=schema)
            return await _maybe_await(outcome)
        raise RuntimeError("MCP context does not support form elicitation")

    @staticmethod
    def _build_pydantic_model(updatable: list[ComponentVersionStatus]) -> Any:
        from pydantic import Field, create_model

        fields: dict[str, Any] = {}
        for status in updatable:
            key = status.component
            if not _COMPONENT_KEY_RE.match(key):
                continue
            fields[key] = (
                bool,
                Field(
                    default=True,
                    title=f"Update {key}",
                    description=_component_description(status),
                ),
            )
        return create_model(SELECTION_MODEL_NAME, **fields)


__all__ = [
    "McpElicitationInteractor",
    "SELECTION_MODEL_NAME",
    "build_update_elicitation",
]
