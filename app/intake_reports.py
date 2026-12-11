from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from enum import StrEnum
from collections.abc import Callable
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.intake_store import load_db_catalog
from app.models import Base, utcnow
from app.security import redact_sensitive_data


class Severity(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class ReportCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={"examples": [{
            "request_key": "day2-video-001",
            "user_id": "user-dev",
            "archive_id": "asset-chat-api",
            "severity": "MEDIUM",
            "occurred_at": "2026-11-11T15:30:00+08:00",
            "description": "部分请求返回 429，需登记排查",
        }]},
    )

    request_key: str = Field(min_length=3, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    user_id: str = Field(min_length=1, max_length=100)
    department_id: str | None = Field(default=None, min_length=1, max_length=100)
    archive_id: str = Field(min_length=1, max_length=100)
    issue_type_id: str | None = Field(default=None, min_length=1, max_length=100)
    severity: Severity
    occurred_at: AwareDatetime
    description: str = Field(min_length=1, max_length=8_000)
    error_code: str | None = Field(default=None, max_length=30)
    impact_scope: str | None = Field(default=None, max_length=500)


class ReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    report_id: str
    request_key: str
    user_id: str
    department_id: str
    archive_id: str
    issue_type_id: str | None
    archive_status: str
    severity: Severity
    occurred_at: datetime
    created_at: datetime
    description: str
    demo_ip: str
    ticket_id: str | None

    @field_validator("occurred_at", "created_at")
    @classmethod
    def normalize_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class ReportList(BaseModel):
    items: list[ReportOut]
    total: int


class IntakeReport(Base):
    __tablename__ = "intake_reports"
    __table_args__ = (UniqueConstraint("user_id", "request_key", name="uq_intake_report_user_request"),)

    report_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(100))
    request_digest: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(ForeignKey("intake_users.id"), index=True)
    department_id: Mapped[str] = mapped_column(ForeignKey("intake_departments.id"))
    archive_id: Mapped[str] = mapped_column(ForeignKey("intake_archives.id"))
    issue_type_id: Mapped[str | None] = mapped_column(ForeignKey("intake_issue_types.id"), nullable=True)
    ticket_id: Mapped[str | None] = mapped_column(ForeignKey("tickets.ticket_id"), nullable=True)
    severity: Mapped[str] = mapped_column(String(10))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    description: Mapped[str] = mapped_column(Text)
    demo_ip: Mapped[str] = mapped_column(String(45))

    @property
    def archive_status(self) -> str:
        return "CLASSIFIED" if self.issue_type_id else "PENDING"


class ReportReplayConflict(ValueError):
    pass


def _request_digest(payload: ReportCreate) -> str:
    canonical = payload.model_dump(mode="json", exclude={"request_key", "user_id"})
    for optional in ("error_code", "impact_scope"):
        if canonical[optional] is None:
            del canonical[optional]
    canonical["occurred_at"] = payload.occurred_at.astimezone(timezone.utc).isoformat()
    body = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _existing_report(db: Session, payload: ReportCreate) -> IntakeReport | None:
    return db.scalar(select(IntakeReport).where(
        IntakeReport.user_id == payload.user_id,
        IntakeReport.request_key == payload.request_key,
    ))


def _replay(report: IntakeReport, digest: str) -> tuple[ReportOut, bool]:
    if report.request_digest != digest:
        raise ReportReplayConflict("同一用户的 request_key 已用于不同的上报内容")
    return ReportOut.model_validate(report), False


def register_report(
    db: Session, payload: ReportCreate, *, verified_identity: bool = False,
    link_ticket: Callable[[IntakeReport], None] | None = None,
    request_context: str = "",
) -> tuple[ReportOut, bool]:
    digest = _request_digest(payload)
    if request_context:
        digest = hashlib.sha256(f"{digest}:{request_context}".encode()).hexdigest()
    existing = _existing_report(db, payload)
    if existing is not None:
        return _replay(existing, digest)

    catalog = load_db_catalog(db)
    user = catalog.get_user(payload.user_id)
    ip = str(user.demo_ip)
    if verified_identity:
        department_id = payload.department_id
        if department_id not in user.department_ids:
            raise ValueError("所选部门不属于当前用户")
    else:
        department_id = catalog.resolve_department(
            user.id, source_ip=ip, manual_department_id=payload.department_id,
        )
    if department_id is None:
        raise ValueError("模拟 IP 未识别部门，请先补选 department_id")
    if payload.archive_id not in {archive.id for archive in catalog.allowed_archives(user.id, department_id)}:
        raise ValueError("所选基础档案不属于当前用户和部门")
    if payload.issue_type_id and payload.issue_type_id not in {issue.id for issue in catalog.issue_types}:
        raise ValueError("所选问题档案不存在")

    description, _ = redact_sensitive_data(payload.description)
    report = IntakeReport(
        report_id=f"RPT-{uuid4().hex.upper()}",
        request_key=payload.request_key,
        request_digest=digest,
        user_id=user.id,
        department_id=department_id,
        archive_id=payload.archive_id,
        issue_type_id=payload.issue_type_id,
        severity=payload.severity.value,
        occurred_at=payload.occurred_at.astimezone(timezone.utc),
        description=description,
        demo_ip="" if verified_identity else ip,
    )
    db.add(report)
    try:
        if link_ticket is not None:
            link_ticket(report)
        db.commit()
    except IntegrityError:
        db.rollback()
        # Another request may have committed the same key after our initial read.
        existing = _existing_report(db, payload)
        if existing is None:
            raise
        return _replay(existing, digest)
    return ReportOut.model_validate(report), True


def list_reports(
    db: Session, *, user_id: str | None, request_key: str | None, limit: int,
) -> ReportList:
    filters = []
    if user_id is not None:
        filters.append(IntakeReport.user_id == user_id)
    if request_key is not None:
        filters.append(IntakeReport.request_key == request_key)
    total = db.scalar(select(func.count()).select_from(IntakeReport).where(*filters))
    rows = db.scalars(
        select(IntakeReport).where(*filters)
        .order_by(IntakeReport.created_at.desc(), IntakeReport.report_id.desc()).limit(limit)
    )
    return ReportList(items=[ReportOut.model_validate(row) for row in rows], total=total or 0)
