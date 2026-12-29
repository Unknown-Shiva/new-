"""RBAC-protected API endpoints for the AI Operations & Neural Network Observatory."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import desc, select

from app.api.dependencies import get_container, require_roles
from app.core.errors import AuthorizationError, NotFoundError
from app.core.security import ActorContext
from app.database.tables import policy_decisions_table
from app.models.enums import Role
from app.models.ids import parse_complaint_id
from app.schemas.observability import (
    ExecutionDetailResponse,
    ExecutionListResponse,
    ObservatoryTopologyResponse,
)

router = APIRouter(prefix="/observability", tags=["observability"])


def _require_observability_access(actor: ActorContext) -> None:
    # Block department-scoped non-admins to prevent cross-department trace replay.
    if actor.role != Role.ADMIN and actor.department_code is not None:
        raise AuthorizationError(
            "Department-scoped accounts are not permitted to access AI observability traces."
        )


@router.get("/topology", response_model=ObservatoryTopologyResponse)
async def get_observatory_topology(
    request: Request,
    actor: Annotated[
        ActorContext,
        Depends(require_roles(Role.SUPERVISOR, Role.ADMIN)),
    ],
) -> ObservatoryTopologyResponse:
    """Return real system graph nodes, edges, and live component telemetry."""
    _require_observability_access(actor)
    container = get_container(request)
    return await container.observability_service.get_topology()


@router.get("/executions", response_model=ExecutionListResponse)
async def list_observatory_executions(
    request: Request,
    actor: Annotated[
        ActorContext,
        Depends(require_roles(Role.SUPERVISOR, Role.ADMIN)),
    ],
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    complaint_id: Annotated[str | None, Query()] = None,
) -> ExecutionListResponse:
    """List recent correlated AI and complaint workflow executions."""
    _require_observability_access(actor)
    container = get_container(request)
    return await container.observability_service.list_executions(
        limit=limit,
        complaint_id=complaint_id,
    )


@router.get("/executions/{execution_id}", response_model=ExecutionDetailResponse)
async def get_observatory_execution_detail(
    execution_id: str,
    request: Request,
    actor: Annotated[
        ActorContext,
        Depends(require_roles(Role.SUPERVISOR, Role.ADMIN)),
    ],
) -> ExecutionDetailResponse:
    """Retrieve complete span timeline and active graph path for one execution."""
    _require_observability_access(actor)
    container = get_container(request)
    return await container.observability_service.get_execution_detail(execution_id)


class PublicAuditItem(BaseModel):
    """Redacted audit event safe for public judging trace inspection."""

    actor_type: str
    actor_id: str
    action: str
    timestamp: datetime
    confidence: float | None = None
    reason: str | None = None


class PublicPolicySummary(BaseModel):
    """Sanitized deterministic policy gate summary."""

    is_sensitive: bool
    identity_hiding_required: bool
    requires_human_review: bool
    route_type: str
    reason: str | None = None
    policy_version: str | None = None


class PublicComplaintTraceResponse(BaseModel):
    """Read-only public trace view with PII and secrets strictly redacted."""

    complaint_id: str
    status: str
    category_code: str
    category_label: str
    assigned_department_code: str | None = None
    created_at: datetime
    updated_at: datetime
    redacted_for_privacy: bool = True
    policy_summary: PublicPolicySummary | None = None
    ai_audit_events: list[PublicAuditItem] = Field(default_factory=list)
    executions: list[dict[str, Any]] = Field(default_factory=list)


@router.get(
    "/public/complaints/{complaint_id}",
    response_model=PublicComplaintTraceResponse,
)
async def get_public_complaint_trace(
    complaint_id: str,
    request: Request,
) -> PublicComplaintTraceResponse:
    """Public read-only trace view for judging with strict PII/secret redaction."""
    parse_complaint_id(complaint_id)
    cid = complaint_id.strip().upper()
    container = get_container(request)
    record = await container.complaint_repository.get_by_id(cid)
    if record is None:
        raise NotFoundError(f"Complaint '{cid}' not found.", code="complaint_not_found")

    policy_summary: PublicPolicySummary | None = None
    db = container.database_manager
    if db is not None:
        async with db.session_scope() as (session, _):
            pol = (
                await session.execute(
                    select(policy_decisions_table)
                    .where(policy_decisions_table.c.complaint_id == cid)
                    .order_by(desc(policy_decisions_table.c.created_at))
                    .limit(1)
                )
            ).mappings().first()
            if pol is not None:
                reasons = pol["decision_reasons"] or []
                reason_text = (
                    "; ".join(str(r) for r in reasons)
                    if isinstance(reasons, list)
                    else str(reasons)
                )
                req_human = bool(pol["requires_human_review"])
                policy_summary = PublicPolicySummary(
                    is_sensitive=bool(pol["sensitive"]),
                    identity_hiding_required=bool(pol["identity_hiding_required"]),
                    requires_human_review=req_human,
                    route_type="human_review" if req_human else "auto_eligible",
                    reason=reason_text or None,
                    policy_version=(
                        str(pol["policy_version"]) if pol["policy_version"] is not None else None
                    ),
                )

    audits = await container.audit_sink.list_entries(complaint_id=cid)
    audit_items = [
        PublicAuditItem(
            actor_type=a.actor_type.value,
            actor_id=a.actor_id,
            action=a.action,
            timestamp=a.timestamp,
            confidence=a.confidence,
            reason=a.reason,
        )
        for a in audits
    ]

    exec_list = await container.observability_service.list_executions(
        limit=10,
        complaint_id=cid,
    )
    exec_dicts = [e.model_dump(mode="json") for e in exec_list.items]

    return PublicComplaintTraceResponse(
        complaint_id=record.complaint_id,
        status=record.status.value,
        category_code=record.category_code,
        category_label=record.category_label,
        assigned_department_code=record.assigned_department_code,
        created_at=record.created_at,
        updated_at=record.updated_at,
        redacted_for_privacy=True,
        policy_summary=policy_summary,
        ai_audit_events=audit_items,
        executions=exec_dicts,
    )
