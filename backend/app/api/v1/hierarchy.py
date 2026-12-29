"""Read-only administrative hierarchy lookup endpoints (PR3 Stage 2)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.api.dependencies import (
    get_authorization_service,
    get_hierarchy_repository,
    require_canonical_roles,
)
from app.core.security import ActorContext
from app.interfaces.hierarchy import HierarchyRepository
from app.models.enums import CanonicalRole
from app.models.hierarchy import (
    AdministrativeUnitRecord,
    AdministrativeUnitType,
    OfficeRecord,
    OfficeType,
)
from app.services.authorization_service import (
    _RURAL_UNIT_TYPES,
    _URBAN_UNIT_TYPES,
    HierarchicalAuthorizationService,
    ResolvedScope,
)

router = APIRouter(prefix="/hierarchy", tags=["hierarchy"])


class AdministrativeUnitItemResponse(BaseModel):
    """Sanitized administrative unit node returned to authenticated clients."""

    id: UUID
    unit_code: str
    name: str
    unit_type: AdministrativeUnitType
    parent_id: UUID | None = None
    is_active: bool
    is_synthetic: bool

    @classmethod
    def from_record(cls, record: AdministrativeUnitRecord) -> AdministrativeUnitItemResponse:
        return cls(
            id=record.id,
            unit_code=record.unit_code,
            name=record.name,
            unit_type=record.unit_type,
            parent_id=record.parent_id,
            is_active=record.is_active,
            is_synthetic=record.is_synthetic,
        )


class AdministrativeUnitListResponse(BaseModel):
    """Collection of administrative units matching filter criteria."""

    items: list[AdministrativeUnitItemResponse]


class OfficeItemResponse(BaseModel):
    """Sanitized office item returned to authenticated clients."""

    id: UUID
    office_code: str
    office_name: str
    office_type: OfficeType
    administrative_unit_id: UUID
    department_id: UUID | None = None
    is_active: bool
    is_synthetic: bool

    @classmethod
    def from_record(cls, record: OfficeRecord) -> OfficeItemResponse:
        return cls(
            id=record.id,
            office_code=record.office_code,
            office_name=record.office_name,
            office_type=record.office_type,
            administrative_unit_id=record.administrative_unit_id,
            department_id=record.department_id,
            is_active=record.is_active,
            is_synthetic=record.is_synthetic,
        )


class OfficeListResponse(BaseModel):
    """Collection of offices matching filter criteria."""

    items: list[OfficeItemResponse]


@router.get("/units", response_model=AdministrativeUnitListResponse)
async def list_administrative_units(
    actor: Annotated[
        ActorContext,
        Depends(
            require_canonical_roles(
                CanonicalRole.CITIZEN,
                CanonicalRole.LOCAL_OFFICER,
                CanonicalRole.LOCAL_SUPERVISOR,
                CanonicalRole.AUTHORITY_HEAD,
                CanonicalRole.COLLECTOR,
                CanonicalRole.SYSTEM_ADMIN,
            )
        ),
    ],
    hierarchy_repo: Annotated[HierarchyRepository, Depends(get_hierarchy_repository)],
    unit_type: Annotated[AdministrativeUnitType | None, Query()] = None,
    parent_id: Annotated[UUID | None, Query()] = None,
    active_only: Annotated[bool, Query()] = True,
) -> AdministrativeUnitListResponse:
    """List administrative units for cascading rural/urban jurisdiction selection."""
    effective_active_only = True if actor.canonical_role is CanonicalRole.CITIZEN else active_only
    units = await hierarchy_repo.list_units(
        unit_type=unit_type,
        parent_id=parent_id,
        active_only=effective_active_only,
    )
    return AdministrativeUnitListResponse(
        items=[AdministrativeUnitItemResponse.from_record(u) for u in units]
    )


async def _scope_allows_office(
    scope: ResolvedScope,
    office: OfficeRecord,
    office_unit_type: AdministrativeUnitType,
    hierarchy_repo: HierarchyRepository,
) -> bool:
    """Evaluate whether a single validated assignment scope grants visibility to an office."""
    if office.id == scope.office_id:
        return True

    in_subtree = await hierarchy_repo.is_unit_or_descendant(
        ancestor_unit_id=scope.jurisdiction_unit_id,
        candidate_unit_id=office.administrative_unit_id,
    )
    if not in_subtree:
        return False

    role = scope.assignment_role
    if role is CanonicalRole.COLLECTOR:
        return scope.jurisdiction_unit_type is AdministrativeUnitType.DISTRICT

    if role is CanonicalRole.AUTHORITY_HEAD:
        if scope.office_type is OfficeType.ZILLA_PARISHAD:
            return office_unit_type in _RURAL_UNIT_TYPES
        if scope.office_type is OfficeType.ULB_HQ:
            return office_unit_type in _URBAN_UNIT_TYPES
        return False

    if role in (CanonicalRole.LOCAL_SUPERVISOR, CanonicalRole.LOCAL_OFFICER):
        if scope.office_department_id is not None:
            return office.department_id == scope.office_department_id
        return True

    return False


@router.get("/offices", response_model=OfficeListResponse)
async def list_offices(
    actor: Annotated[
        ActorContext,
        Depends(
            require_canonical_roles(
                CanonicalRole.LOCAL_OFFICER,
                CanonicalRole.LOCAL_SUPERVISOR,
                CanonicalRole.AUTHORITY_HEAD,
                CanonicalRole.COLLECTOR,
                CanonicalRole.SYSTEM_ADMIN,
            )
        ),
    ],
    hierarchy_repo: Annotated[HierarchyRepository, Depends(get_hierarchy_repository)],
    auth_service: Annotated[
        HierarchicalAuthorizationService, Depends(get_authorization_service)
    ],
    administrative_unit_id: Annotated[UUID | None, Query()] = None,
    active_only: Annotated[bool, Query()] = True,
) -> OfficeListResponse:
    """List institutional offices scoped strictly to the caller's hierarchical assignments."""
    is_admin = actor.canonical_role is CanonicalRole.SYSTEM_ADMIN
    effective_active_only = active_only if is_admin else True
    offices = await hierarchy_repo.list_offices(
        administrative_unit_id=administrative_unit_id,
        active_only=effective_active_only,
    )
    if is_admin:
        return OfficeListResponse(items=[OfficeItemResponse.from_record(o) for o in offices])

    scopes = await auth_service.resolve_active_scopes(actor)
    if not scopes:
        return OfficeListResponse(items=[])

    unit_type_cache: dict[UUID, AdministrativeUnitType | None] = {}
    visible_offices: list[OfficeRecord] = []
    for office in offices:
        unit_id = office.administrative_unit_id
        if unit_id not in unit_type_cache:
            unit = await hierarchy_repo.get_unit_by_id(unit_id)
            unit_type_cache[unit_id] = unit.unit_type if unit is not None else None
        office_unit_type = unit_type_cache[unit_id]
        if office_unit_type is None:
            continue
        for scope in scopes:
            if await _scope_allows_office(scope, office, office_unit_type, hierarchy_repo):
                visible_offices.append(office)
                break

    return OfficeListResponse(items=[OfficeItemResponse.from_record(o) for o in visible_offices])
