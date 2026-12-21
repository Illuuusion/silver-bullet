"""Presentation-only contracts and precedence; no durable product state."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.decision.presentation import CreatorDecisionViewV1
from app.social.application.browser_connections import BrowserConnectionStatus

AnalysisState = Literal["queued", "running", "completed", "failed", "waiting"]


class WorkspaceContent(BaseModel):
    content_id: UUID | None = None
    source_token: str | None = None
    permalink: str | None = None
    caption: str | None
    published_at: datetime | None
    analysis_state: AnalysisState
    failure_category: Literal["acquisition", "analysis"] | None = None
    retry_available: bool = False
    representation_available: bool


class WorkspaceImport(BaseModel):
    state: Literal["idle", "importing", "completed", "partial", "failed"] = "idle"
    error: str | None = None
    metrics_available: bool = False
    recovery_available: bool = False
    discovered_count: int = 0
    imported_count: int = 0
    skipped_count: int = 0
    last_completed_at: datetime | None = None


class WorkspaceAnalysis(BaseModel):
    # Explicit bounded denominator: recent canonical account content, at most 50.
    scope: Literal["recent_account_content"] = "recent_account_content"
    limit: Literal[50] = 50
    total_imported: int = 0
    queued_count: int = 0
    running_count: int = 0
    completed_count: int = 0
    failed_count: int = 0
    waiting_count: int = 0
    latest_completed_at: datetime | None = None


class WorkspaceResults(BaseModel):
    decision_available: bool = False
    representation_count: int = 0
    decision: CreatorDecisionViewV1 | None = None
    decision_preparing: bool = False


class CreatorWorkspace(BaseModel):
    state: str
    connection: BrowserConnectionStatus
    import_status: WorkspaceImport = Field(default_factory=WorkspaceImport)
    analysis: WorkspaceAnalysis = Field(default_factory=WorkspaceAnalysis)
    results: WorkspaceResults = Field(default_factory=WorkspaceResults)
    content: tuple[WorkspaceContent, ...] = ()
    next_action: str
    poll_after_seconds: int | None = None


def workspace_state(
    connection: BrowserConnectionStatus,
    imported: WorkspaceImport,
    analysis: WorkspaceAnalysis,
    results: WorkspaceResults,
) -> tuple[str, str]:
    if connection.state in {"not_connected", "disconnected"}:
        return "no_instagram", "connect_instagram"
    if connection.state == "reconnect_required":
        return "connection_error", "retry_connection"
    if connection.state == "requires_credential_upgrade":
        return "requires_credential_upgrade", "wait_for_credential_upgrade"
    if connection.state in {"upgrading", "upgrade_retry"}:
        return connection.state, "wait_for_connection"
    if connection.state == "connecting":
        return "connecting", "wait_for_connection"
    if imported.state == "importing":
        return "importing", "wait_for_analysis"
    if results.decision_available and (
        not analysis.total_imported or analysis.completed_count == analysis.total_imported
    ):
        return "ready_for_results", "view_results"
    if analysis.total_imported:
        if analysis.completed_count == analysis.total_imported:
            return "analysis_complete", "refresh_results"
        if analysis.failed_count == analysis.total_imported:
            return "analysis_failed", "contact_support"
        if analysis.completed_count or analysis.failed_count:
            return "partially_analyzed", "wait_for_analysis" if (
                analysis.running_count or analysis.queued_count
            ) else "view_results" if results.decision_available else (
                "contact_support" if analysis.failed_count else "refresh_results"
            )
        if analysis.running_count:
            return "analyzing", "wait_for_analysis"
        if analysis.queued_count:
            return "analysis_queued", "wait_for_analysis"
        return "analysis_waiting", "refresh_results"
    if imported.state in {"failed", "partial"}:
        return "import_failed", "import_content"
    if imported.state == "completed":
        return "no_eligible_content", "import_content"
    return "connected_no_import", "import_content"
