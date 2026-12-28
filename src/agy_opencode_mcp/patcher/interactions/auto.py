"""Auto-approval interactor driven by an explicit auto-approve flag."""

from __future__ import annotations

from ..interfaces import ApprovalDecision, UpdatePlan


class AutoApproveInteractor:
    """Approve every updatable component without prompting."""

    source = "auto_flag"

    def request_approval(self, plan: UpdatePlan) -> ApprovalDecision:
        return ApprovalDecision(
            approved=True,
            selected_components=plan.updatable_components,
            reason="auto-approved",
            source="auto_flag",
        )


__all__ = ["AutoApproveInteractor"]
