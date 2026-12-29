"""Work orders, mock webhook sink/delivery history, priority breakdown, and AI resolution draft."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, select, update

from app.ai.sentiment import PriorityBreakdown, SentimentAnalyzer, compute_priority_breakdown
from app.api.dependencies import (
    get_app_settings,
    get_audit_sink,
    get_clock,
    get_complaint_repository,
    get_container,
    get_historical_retrieval_service,
    get_master_data_repository,
    require_roles,
)
from app.core.config import Settings
from app.core.errors import AuthorizationError, NotFoundError
from app.core.logging import request_id_var
from app.core.security import ActorContext
from app.database.tables import (
    department_webhook_deliveries_table,
    policy_decisions_table,
    work_orders_table,
)
from app.historical.services.retrieval_service import HistoricalRetrievalService
from app.interfaces.audit import AuditSink
from app.interfaces.clock import Clock
from app.interfaces.complaint import ComplaintRepository
from app.interfaces.master_data import MasterDataRepository
from app.models.audit import AuditEntry
from app.models.enums import ActorType, Role, SentimentLabel
from app.models.ids import parse_complaint_id

router = APIRouter(tags=["work_orders_and_webhooks"])


class WorkOrderCreateRequest(BaseModel):
    """Typed request to create and dispatch a department work order."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=3, max_length=255)
    instructions: str = Field(min_length=5, max_length=4000)
    priority: str = Field(default="normal", pattern="^(low|normal|high|urgent)$")
    assigned_officer_id: str | None = Field(default=None, max_length=128)
    idempotency_key: str | None = Field(default=None, max_length=160)


class WorkOrderResponse(BaseModel):
    """Persisted work order record."""

    work_order_id: UUID
    work_order_ref: str
    complaint_id: str
    department_code: str
    assigned_officer_id: str | None = None
    title: str
    instructions: str
    status: str
    priority: str
    created_by: str
    is_mock_dispatch: bool = True
    dispatched_at: datetime | None = None
    created_at: datetime


class WebhookDeliveryResponse(BaseModel):
    """Persisted mock webhook delivery attempt."""

    delivery_id: UUID
    complaint_id: str
    department_code: str
    event_type: str
    endpoint_url: str
    delivery_status: str
    attempt_count: int
    http_status: int | None = None
    error_code: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    delivered_at: datetime | None = None


class MockWebhookSinkRequest(BaseModel):
    """Payload accepted by the local mock webhook sink receiver."""

    event_id: str | None = None
    complaint_id: str
    department_code: str
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)


class MockWebhookSinkResponse(BaseModel):
    """Acknowledgement returned by the mock webhook sink."""

    received: bool = True
    sink: str = "takrarsetu_mock_webhook_sink"
    event_id: str
    http_status: int = 200
    received_at: datetime


class AIResolutionDraftResponse(BaseModel):
    """AI-proposed resolution draft (never auto-closes; requires human & citizen confirmation)."""

    complaint_id: str
    is_ai_generated: bool = True
    model: str
    confidence: float
    proposed_summary: str
    recommended_steps: list[str]
    precedent_refs: list[str] = Field(default_factory=list)
    requires_supervisor_closure: bool = False
    disclaimer: str


class PriorityBreakdownResponse(BaseModel):
    """Explainable priority breakdown using severity, urgency, sentiment, and population."""

    complaint_id: str
    sentiment_label: SentimentLabel | None = None
    sentiment_confidence: float | None = None
    breakdown: PriorityBreakdown


_IN_MEMORY_WORK_ORDERS: dict[str, list[tuple[str, WorkOrderResponse]]] = {}
_IN_MEMORY_WEBHOOK_DELIVERIES: list[tuple[str, WebhookDeliveryResponse]] = []


def _canonical_id(raw_id: str) -> str:
    parse_complaint_id(raw_id)
    return raw_id.strip().upper()


def _enforce_dept_scope(actor: ActorContext, complaint_dept: str | None) -> None:
    if (
        actor.role == Role.OFFICER
        and actor.department_code
        and complaint_dept
        and complaint_dept.lower() != actor.department_code.lower()
    ):
        raise AuthorizationError(
            "Officer cannot access complaints outside their assigned department.",
            code="department_scope_violation",
        )


async def _dispatch_mock_webhook(
    *,
    container: Any,
    complaint_id: str,
    department_code: str,
    event_type: str,
    endpoint_url: str,
    payload: dict[str, Any],
    idempotency_key: str,
    now: datetime,
) -> WebhookDeliveryResponse:
    db = container.database_manager
    delivery_id = uuid4()
    if db is not None:
        async with db.session_scope() as (session, _):
            existing = (
                await session.execute(
                    select(department_webhook_deliveries_table).where(
                        department_webhook_deliveries_table.c.idempotency_key == idempotency_key
                    )
                )
            ).mappings().first()
            if existing is not None:
                return WebhookDeliveryResponse(
                    delivery_id=existing["delivery_id"],
                    complaint_id=existing["complaint_id"],
                    department_code=existing["department_code"],
                    event_type=existing["event_type"],
                    endpoint_url=existing["endpoint_url"],
                    delivery_status=existing["delivery_status"],
                    attempt_count=existing["attempt_count"],
                    http_status=existing["http_status"],
                    error_code=existing["error_code"],
                    payload=dict(existing["payload"] or {}),
                    created_at=existing["created_at"],
                    delivered_at=existing["delivered_at"],
                )
            stmt = (
                department_webhook_deliveries_table.insert()
                .values(
                    delivery_id=delivery_id,
                    complaint_id=complaint_id,
                    department_code=department_code,
                    event_type=event_type,
                    endpoint_url=endpoint_url,
                    delivery_status="delivered",
                    attempt_count=1,
                    max_attempts=3,
                    http_status=200,
                    error_code=None,
                    idempotency_key=idempotency_key,
                    payload=payload,
                    created_at=now,
                    updated_at=now,
                    delivered_at=now,
                )
                .returning(*department_webhook_deliveries_table.c)
            )
            row = (await session.execute(stmt)).mappings().one()
            return WebhookDeliveryResponse(
                delivery_id=row["delivery_id"],
                complaint_id=row["complaint_id"],
                department_code=row["department_code"],
                event_type=row["event_type"],
                endpoint_url=row["endpoint_url"],
                delivery_status=row["delivery_status"],
                attempt_count=row["attempt_count"],
                http_status=row["http_status"],
                error_code=row["error_code"],
                payload=dict(row["payload"] or {}),
                created_at=row["created_at"],
                delivered_at=row["delivered_at"],
            )

    for existing_key, item in _IN_MEMORY_WEBHOOK_DELIVERIES:
        if existing_key == idempotency_key:
            return item
    resp = WebhookDeliveryResponse(
        delivery_id=delivery_id,
        complaint_id=complaint_id,
        department_code=department_code,
        event_type=event_type,
        endpoint_url=endpoint_url,
        delivery_status="delivered",
        attempt_count=1,
        http_status=200,
        error_code=None,
        payload=payload,
        created_at=now,
        delivered_at=now,
    )
    _IN_MEMORY_WEBHOOK_DELIVERIES.insert(0, (idempotency_key, resp))
    return resp


@router.post(
    "/staff/complaints/{complaint_id}/work-orders",
    response_model=WorkOrderResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_work_order(
    complaint_id: str,
    payload: WorkOrderCreateRequest,
    request: Request,
    actor: Annotated[
        ActorContext,
        Depends(require_roles(Role.OFFICER, Role.SUPERVISOR, Role.ADMIN)),
    ],
    complaint_repo: Annotated[ComplaintRepository, Depends(get_complaint_repository)],
    master_data_repo: Annotated[MasterDataRepository, Depends(get_master_data_repository)],
    audit_sink: Annotated[AuditSink, Depends(get_audit_sink)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> WorkOrderResponse:
    """Create a department work order and dispatch an observable mock webhook event."""
    cid = _canonical_id(complaint_id)
    record = await complaint_repo.get_by_id(cid)
    if record is None:
        raise NotFoundError(f"Complaint '{cid}' not found.", code="complaint_not_found")
    _enforce_dept_scope(actor, record.assigned_department_code)

    dept_code = record.assigned_department_code or actor.department_code or "d001"
    dept = await master_data_repo.get_department(dept_code)
    endpoint_url = (
        dept.mock_webhook_endpoint
        if dept is not None and dept.mock_webhook_endpoint
        else f"mock://webhook/{dept_code.upper()}"
    )
    now = clock.now_utc()
    wo_id = uuid4()
    wo_ref = f"WO-{now.year}-{wo_id.hex[:8].upper()}"
    idem_key = payload.idempotency_key or f"wo:{cid}:{wo_ref}"
    container = get_container(request)
    db = container.database_manager

    if db is not None:
        async with db.session_scope() as (session, _):
            if payload.idempotency_key:
                existing = (
                    await session.execute(
                        select(work_orders_table).where(
                            work_orders_table.c.idempotency_key == payload.idempotency_key
                        )
                    )
                ).mappings().first()
                if existing is not None:
                    return WorkOrderResponse(
                        work_order_id=existing["work_order_id"],
                        work_order_ref=existing["work_order_ref"],
                        complaint_id=existing["complaint_id"],
                        department_code=existing["department_code"],
                        assigned_officer_id=existing["assigned_officer_id"],
                        title=existing["title"],
                        instructions=existing["instructions"],
                        status=existing["status"],
                        priority=existing["priority"],
                        created_by=existing["created_by"],
                        is_mock_dispatch=existing["is_mock_dispatch"],
                        dispatched_at=existing["dispatched_at"],
                        created_at=existing["created_at"],
                    )
            stmt = (
                work_orders_table.insert()
                .values(
                    work_order_id=wo_id,
                    work_order_ref=wo_ref,
                    complaint_id=cid,
                    department_code=dept_code,
                    assigned_officer_id=payload.assigned_officer_id or record.assigned_officer_id,
                    title=payload.title.strip(),
                    instructions=payload.instructions.strip(),
                    status="dispatched",
                    priority=payload.priority,
                    created_by=actor.actor_id,
                    is_mock_dispatch=True,
                    idempotency_key=idem_key,
                    dispatched_at=now,
                    created_at=now,
                    updated_at=now,
                )
                .returning(*work_orders_table.c)
            )
            row = (await session.execute(stmt)).mappings().one()
            wo_resp = WorkOrderResponse(
                work_order_id=row["work_order_id"],
                work_order_ref=row["work_order_ref"],
                complaint_id=row["complaint_id"],
                department_code=row["department_code"],
                assigned_officer_id=row["assigned_officer_id"],
                title=row["title"],
                instructions=row["instructions"],
                status=row["status"],
                priority=row["priority"],
                created_by=row["created_by"],
                is_mock_dispatch=row["is_mock_dispatch"],
                dispatched_at=row["dispatched_at"],
                created_at=row["created_at"],
            )
    else:
        existing_list = _IN_MEMORY_WORK_ORDERS.setdefault(cid, [])
        for existing_key, existing_wo in existing_list:
            if payload.idempotency_key and existing_key == payload.idempotency_key:
                return existing_wo
        wo_resp = WorkOrderResponse(
            work_order_id=wo_id,
            work_order_ref=wo_ref,
            complaint_id=cid,
            department_code=dept_code,
            assigned_officer_id=payload.assigned_officer_id or record.assigned_officer_id,
            title=payload.title.strip(),
            instructions=payload.instructions.strip(),
            status="dispatched",
            priority=payload.priority,
            created_by=actor.actor_id,
            is_mock_dispatch=True,
            dispatched_at=now,
            created_at=now,
        )
        existing_list.insert(0, (idem_key, wo_resp))

    await _dispatch_mock_webhook(
        container=container,
        complaint_id=cid,
        department_code=dept_code,
        event_type="work_order_dispatched",
        endpoint_url=endpoint_url,
        payload={
            "work_order_ref": wo_resp.work_order_ref,
            "title": wo_resp.title,
            "priority": wo_resp.priority,
            "department_code": dept_code,
        },
        idempotency_key=f"wh:{idem_key}",
        now=now,
    )
    await audit_sink.record(
        AuditEntry(
            complaint_id=cid,
            actor_type=ActorType.USER,
            actor_id=actor.actor_id,
            action="work_order_dispatched",
            timestamp=now,
            reason=f"Work order {wo_resp.work_order_ref} dispatched to {dept_code}.",
            request_id=request_id_var.get(),
            metadata={
                "work_order_ref": wo_resp.work_order_ref,
                "department_code": dept_code,
                "priority": wo_resp.priority,
                "mock_webhook_endpoint": endpoint_url,
            },
        )
    )
    return wo_resp


@router.get(
    "/staff/complaints/{complaint_id}/work-orders",
    response_model=list[WorkOrderResponse],
)
async def list_work_orders(
    complaint_id: str,
    request: Request,
    actor: Annotated[
        ActorContext,
        Depends(require_roles(Role.OFFICER, Role.SUPERVISOR, Role.ADMIN)),
    ],
    complaint_repo: Annotated[ComplaintRepository, Depends(get_complaint_repository)],
) -> list[WorkOrderResponse]:
    """List work orders for a complaint."""
    cid = _canonical_id(complaint_id)
    record = await complaint_repo.get_by_id(cid)
    if record is None:
        raise NotFoundError(f"Complaint '{cid}' not found.", code="complaint_not_found")
    _enforce_dept_scope(actor, record.assigned_department_code)

    db = get_container(request).database_manager
    if db is not None:
        async with db.session_scope() as (session, _):
            rows = (
                await session.execute(
                    select(work_orders_table)
                    .where(work_orders_table.c.complaint_id == cid)
                    .order_by(desc(work_orders_table.c.created_at))
                )
            ).mappings().all()
            return [
                WorkOrderResponse(
                    work_order_id=r["work_order_id"],
                    work_order_ref=r["work_order_ref"],
                    complaint_id=r["complaint_id"],
                    department_code=r["department_code"],
                    assigned_officer_id=r["assigned_officer_id"],
                    title=r["title"],
                    instructions=r["instructions"],
                    status=r["status"],
                    priority=r["priority"],
                    created_by=r["created_by"],
                    is_mock_dispatch=r["is_mock_dispatch"],
                    dispatched_at=r["dispatched_at"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]
    return [wo for _, wo in _IN_MEMORY_WORK_ORDERS.get(cid, [])]


@router.post("/webhooks/mock-sink", response_model=MockWebhookSinkResponse)
async def receive_mock_webhook(
    payload: MockWebhookSinkRequest,
    clock: Annotated[Clock, Depends(get_clock)],
) -> MockWebhookSinkResponse:
    """Observable mock webhook sink receiver for department & work-order events."""
    return MockWebhookSinkResponse(
        received=True,
        event_id=payload.event_id or str(uuid4()),
        http_status=200,
        received_at=clock.now_utc(),
    )


@router.get(
    "/staff/webhooks/deliveries",
    response_model=list[WebhookDeliveryResponse],
)
async def list_webhook_deliveries(
    request: Request,
    actor: Annotated[
        ActorContext,
        Depends(require_roles(Role.OFFICER, Role.SUPERVISOR, Role.ADMIN)),
    ],
    complaint_id: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[WebhookDeliveryResponse]:
    """List mock webhook delivery attempts for inspection in dashboard/admin."""
    db = get_container(request).database_manager
    dept_filter = actor.department_code if actor.role == Role.OFFICER else None
    if db is not None:
        async with db.session_scope() as (session, _):
            stmt = select(department_webhook_deliveries_table)
            if complaint_id:
                stmt = stmt.where(
                    department_webhook_deliveries_table.c.complaint_id
                    == _canonical_id(complaint_id)
                )
            if dept_filter:
                stmt = stmt.where(
                    department_webhook_deliveries_table.c.department_code == dept_filter
                )
            rows = (
                await session.execute(
                    stmt.order_by(desc(department_webhook_deliveries_table.c.created_at)).limit(
                        limit
                    )
                )
            ).mappings().all()
            return [
                WebhookDeliveryResponse(
                    delivery_id=r["delivery_id"],
                    complaint_id=r["complaint_id"],
                    department_code=r["department_code"],
                    event_type=r["event_type"],
                    endpoint_url=r["endpoint_url"],
                    delivery_status=r["delivery_status"],
                    attempt_count=r["attempt_count"],
                    http_status=r["http_status"],
                    error_code=r["error_code"],
                    payload=dict(r["payload"] or {}),
                    created_at=r["created_at"],
                    delivered_at=r["delivered_at"],
                )
                for r in rows
            ]
    items = [resp for _, resp in _IN_MEMORY_WEBHOOK_DELIVERIES]
    if complaint_id:
        cid = _canonical_id(complaint_id)
        items = [i for i in items if i.complaint_id == cid]
    if dept_filter:
        items = [i for i in items if i.department_code == dept_filter]
    return items[:limit]


@router.post(
    "/staff/webhooks/deliveries/{delivery_id}/retry",
    response_model=WebhookDeliveryResponse,
)
async def retry_webhook_delivery(
    delivery_id: UUID,
    request: Request,
    actor: Annotated[
        ActorContext,
        Depends(require_roles(Role.OFFICER, Role.SUPERVISOR, Role.ADMIN)),
    ],
    clock: Annotated[Clock, Depends(get_clock)],
) -> WebhookDeliveryResponse:
    """Retry a webhook delivery to the mock sink and record updated attempt count."""
    _ = actor
    now = clock.now_utc()
    db = get_container(request).database_manager
    if db is not None:
        async with db.session_scope() as (session, _):
            row = (
                await session.execute(
                    update(department_webhook_deliveries_table)
                    .where(department_webhook_deliveries_table.c.delivery_id == delivery_id)
                    .values(
                        delivery_status="delivered",
                        attempt_count=department_webhook_deliveries_table.c.attempt_count + 1,
                        http_status=200,
                        error_code=None,
                        updated_at=now,
                        delivered_at=now,
                    )
                    .returning(*department_webhook_deliveries_table.c)
                )
            ).mappings().first()
            if row is None:
                raise NotFoundError("Webhook delivery not found.", code="delivery_not_found")
            return WebhookDeliveryResponse(
                delivery_id=row["delivery_id"],
                complaint_id=row["complaint_id"],
                department_code=row["department_code"],
                event_type=row["event_type"],
                endpoint_url=row["endpoint_url"],
                delivery_status=row["delivery_status"],
                attempt_count=row["attempt_count"],
                http_status=row["http_status"],
                error_code=row["error_code"],
                payload=dict(row["payload"] or {}),
                created_at=row["created_at"],
                delivered_at=row["delivered_at"],
            )
    for idx, (k, item) in enumerate(_IN_MEMORY_WEBHOOK_DELIVERIES):
        if item.delivery_id == delivery_id:
            updated = item.model_copy(
                update={
                    "delivery_status": "delivered",
                    "attempt_count": item.attempt_count + 1,
                    "http_status": 200,
                    "delivered_at": now,
                }
            )
            _IN_MEMORY_WEBHOOK_DELIVERIES[idx] = (k, updated)
            return updated
    raise NotFoundError("Webhook delivery not found.", code="delivery_not_found")


@router.get(
    "/complaints/{complaint_id}/priority",
    response_model=PriorityBreakdownResponse,
)
async def get_complaint_priority(
    complaint_id: str,
    request: Request,
    complaint_repo: Annotated[ComplaintRepository, Depends(get_complaint_repository)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> PriorityBreakdownResponse:
    """Return explainable priority breakdown (severity, urgency, sentiment, population)."""
    cid = _canonical_id(complaint_id)
    record = await complaint_repo.get_by_id(cid)
    if record is None:
        raise NotFoundError(f"Complaint '{cid}' not found.", code="complaint_not_found")

    sentiment_label = record.sentiment_label
    sentiment_conf = record.sentiment_confidence
    if sentiment_label is None:
        res = SentimentAnalyzer(settings=settings, clock=clock).analyze(record.description)
        if res is not None:
            sentiment_label = res.label
            sentiment_conf = res.confidence

    is_sensitive = False
    db = get_container(request).database_manager
    if db is not None:
        async with db.session_scope() as (session, _):
            pol = (
                await session.execute(
                    select(policy_decisions_table.c.sensitive)
                    .where(policy_decisions_table.c.complaint_id == cid)
                    .order_by(desc(policy_decisions_table.c.created_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            is_sensitive = bool(pol)

    breakdown = compute_priority_breakdown(
        urgency=record.urgency,
        sentiment=sentiment_label,
        text=record.description,
        is_sensitive=is_sensitive,
    )
    return PriorityBreakdownResponse(
        complaint_id=cid,
        sentiment_label=sentiment_label,
        sentiment_confidence=sentiment_conf,
        breakdown=breakdown,
    )


@router.post(
    "/staff/complaints/{complaint_id}/ai-resolution-draft",
    response_model=AIResolutionDraftResponse,
)
async def generate_ai_resolution_draft(
    complaint_id: str,
    request: Request,
    actor: Annotated[
        ActorContext,
        Depends(require_roles(Role.OFFICER, Role.SUPERVISOR, Role.ADMIN)),
    ],
    complaint_repo: Annotated[ComplaintRepository, Depends(get_complaint_repository)],
    retrieval_service: Annotated[
        HistoricalRetrievalService, Depends(get_historical_retrieval_service)
    ],
    audit_sink: Annotated[AuditSink, Depends(get_audit_sink)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    clock: Annotated[Clock, Depends(get_clock)],
) -> AIResolutionDraftResponse:
    """Generate an AI-proposed resolution draft for officer review (never auto-closes)."""
    cid = _canonical_id(complaint_id)
    record = await complaint_repo.get_by_id(cid)
    if record is None:
        raise NotFoundError(f"Complaint '{cid}' not found.", code="complaint_not_found")
    _enforce_dept_scope(actor, record.assigned_department_code)

    is_sensitive = False
    db = get_container(request).database_manager
    if db is not None:
        async with db.session_scope() as (session, _):
            pol = (
                await session.execute(
                    select(policy_decisions_table.c.sensitive)
                    .where(policy_decisions_table.c.complaint_id == cid)
                    .order_by(desc(policy_decisions_table.c.created_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            is_sensitive = bool(pol)

    evidence = await retrieval_service.retrieve_evidence(
        query_text=record.description,
        actor_id=actor.actor_id,
        category_code=record.category_code,
        complaint_id=cid,
        sensitive_mode=is_sensitive,
        request_id=request_id_var.get(),
    )
    precedent_refs = (
        [str(c.historical_case_id) for c in evidence.results[:3]] if evidence.results else []
    )
    dept_label = record.assigned_department_code or "assigned department"

    steps = [
        f"Dispatch field inspection team from {dept_label} to {record.location}.",
        f"Verify and remediate reported issue under category '{record.category_label}'.",
        "Upload inspection photo/verification note and submit resolution for citizen confirmation.",
    ]
    if is_sensitive:
        steps.append(
            "Sensitive case: supervisor sign-off is mandatory after citizen confirmation."
        )

    summary = (
        f"[AI-Generated Draft] Inspected reported {record.category_label} issue at "
        f"{record.location} ({dept_label}). Field team dispatched to resolve the root cause "
        f"and restore normal service. Please review and confirm once verified on-site."
    )
    now = clock.now_utc()
    await audit_sink.record(
        AuditEntry(
            complaint_id=cid,
            actor_type=ActorType.AI_SYSTEM,
            actor_id="ai_system:resolution_assistant",
            component_id="ai_resolution_assistant",
            action="ai_resolution_draft_generated",
            timestamp=now,
            confidence=0.78,
            reason="Generated resolution draft from department context and historical precedents.",
            request_id=request_id_var.get(),
            metadata={
                "model": f"{settings.ai_provider}/{settings.ai_model}",
                "precedent_count": len(precedent_refs),
                "requires_supervisor_closure": is_sensitive,
            },
        )
    )
    return AIResolutionDraftResponse(
        complaint_id=cid,
        is_ai_generated=True,
        model=f"{settings.ai_provider}/{settings.ai_model}",
        confidence=0.78,
        proposed_summary=summary,
        recommended_steps=steps,
        precedent_refs=precedent_refs,
        requires_supervisor_closure=is_sensitive,
        disclaimer=(
            "AI-generated draft only. Officer review and citizen confirmation are required; "
            "sensitive cases cannot be auto-closed."
        ),
    )
