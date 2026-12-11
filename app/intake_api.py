from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.intake_catalog import BaseArchive, DemoUser, Department, IntakeCatalog, IssueType
from app.intake_reports import ReportCreate, ReportList, ReportOut, ReportReplayConflict, list_reports, register_report
from app.intake_store import load_db_catalog, sync_departments, sync_users


router = APIRouter(prefix="/api/v1")
DbSession = Annotated[Session, Depends(get_db)]


class UserOption(BaseModel):
    user_id: str
    name: str


class UserOptions(BaseModel):
    users: list[UserOption]


class IntakeOptions(BaseModel):
    user_id: str
    account_id: str
    demo_ip: str
    department_id: str | None
    department_source: Literal["AUTO", "MANUAL", "UNRESOLVED"]
    department_options: list[Department]
    archives: list[BaseArchive]
    issue_types: list[IssueType]


class DepartmentBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    departments: list[Department] = Field(min_length=1, max_length=500)


class UserBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    users: list[DemoUser] = Field(min_length=1, max_length=500)


class SyncResult(BaseModel):
    source_system: str
    created: int
    updated: int
    unchanged: int


@router.get("/intake/options", tags=["问题上报"], summary="获取上报选项")
def get_intake_options(
    db: DbSession,
    user_id: str | None = Query(default=None, min_length=1, max_length=100),
    department_id: str | None = Query(default=None, min_length=1, max_length=100),
) -> UserOptions | IntakeOptions:
    catalog = load_db_catalog(db)
    if user_id is None:
        if department_id is not None:
            raise HTTPException(status_code=422, detail="补选部门前请先提供 user_id")
        return UserOptions(users=[UserOption(user_id=user.id, name=user.name) for user in catalog.users])

    try:
        user = catalog.get_user(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="演示用户不存在") from exc
    ip = str(user.demo_ip)
    automatic = catalog.resolve_department(user_id, source_ip=ip)
    try:
        resolved = catalog.resolve_department(user_id, source_ip=ip, manual_department_id=department_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    source = "AUTO" if automatic is not None else "MANUAL" if resolved is not None else "UNRESOLVED"
    return IntakeOptions(
        user_id=user.id,
        account_id=user.account_id,
        demo_ip=ip,
        department_id=resolved,
        department_source=source,
        department_options=list(catalog.department_options(user.id)),
        archives=list(catalog.allowed_archives(user.id, resolved)),
        issue_types=list(catalog.issue_types),
    )


@router.post(
    "/reports", status_code=201, tags=["问题上报"], summary="登记问题",
    responses={
        200: {"model": ReportOut, "description": "同一用户用相同 request_key 和内容重试，返回原记录"},
        409: {"description": "同一用户用相同 request_key 提交了不同内容"},
    },
)
def create_report(payload: ReportCreate, response: Response, db: DbSession) -> ReportOut:
    try:
        report, created = register_report(db, payload)
    except ReportReplayConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response.status_code = 201 if created else 200
    return report


@router.get("/reports", tags=["问题上报"], summary="查看上报记录")
def get_reports(
    db: DbSession,
    user_id: str | None = Query(default=None, min_length=1, max_length=100),
    request_key: str | None = Query(default=None, min_length=3, max_length=100),
    limit: int = Query(default=30, ge=1, le=100),
) -> ReportList:
    return list_reports(db, user_id=user_id, request_key=request_key, limit=limit)


@router.get("/intake/catalog", tags=["基础数据"], summary="查看基础数据")
def get_intake_catalog(db: DbSession) -> IntakeCatalog:
    return load_db_catalog(db)


@router.post(
    "/intake/sync/departments", tags=["基础数据"], summary="导入或同步部门",
    description="接收组织系统的部门 JSON。省略请求体时，读取本地模拟组织系统。",
)
def import_departments(db: DbSession, batch: DepartmentBatch | None = None) -> SyncResult:
    try:
        return SyncResult(**sync_departments(db, batch.departments if batch is not None else None))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post(
    "/intake/sync/users", tags=["基础数据"], summary="导入或同步人员",
    description="接收人员系统的用户 JSON。省略请求体时，读取本地模拟人员系统。部门和档案须已存在。",
)
def import_users(db: DbSession, batch: UserBatch | None = None) -> SyncResult:
    try:
        return SyncResult(**sync_users(db, batch.users if batch is not None else None))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
