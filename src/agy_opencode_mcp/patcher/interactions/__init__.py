"""Decoupled approval interaction adapters for the patcher."""

from __future__ import annotations

from .auto import AutoApproveInteractor
from .cli import CliApprovalInteractor
from .mcp_elicitation import McpElicitationInteractor
from .tk_window import TkApprovalWindow

__all__ = [
    "AutoApproveInteractor",
    "CliApprovalInteractor",
    "McpElicitationInteractor",
    "TkApprovalWindow",
]
