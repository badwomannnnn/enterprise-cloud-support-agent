from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, utcnow


class PortalAccount(Base):
    __tablename__ = "portal_accounts"

    username: Mapped[str] = mapped_column(String(64), primary_key=True)
    person_id: Mapped[str] = mapped_column(ForeignKey("intake_users.id"), unique=True)
    department_id: Mapped[str] = mapped_column(ForeignKey("intake_departments.id"), index=True)
    role: Mapped[str] = mapped_column(String(16))
    password_hash: Mapped[str] = mapped_column(String(256))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    must_change: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PortalSession(Base):
    __tablename__ = "portal_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("portal_accounts.username"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class TicketOwnership(Base):
    __tablename__ = "portal_ticket_ownership"

    ticket_pk: Mapped[int] = mapped_column(ForeignKey("tickets.id"), primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("portal_accounts.username"), index=True)
    department_id: Mapped[str] = mapped_column(ForeignKey("intake_departments.id"), index=True)
    assignee: Mapped[str | None] = mapped_column(ForeignKey("portal_accounts.username"), index=True)
    product_id: Mapped[str | None] = mapped_column(ForeignKey("portal_products.id"), index=True)
    reported_by: Mapped[str | None] = mapped_column(ForeignKey("portal_accounts.username"), index=True)
    evidence: Mapped[str] = mapped_column(Text)
    first_reply_minutes: Mapped[int] = mapped_column(Integer)
    resolution_minutes: Mapped[int] = mapped_column(Integer)
    version: Mapped[int] = mapped_column(Integer, default=1)

    __mapper_args__ = {"version_id_col": version}


class Availability(Base):
    __tablename__ = "portal_availability"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("portal_accounts.username"), index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    reviewed_by: Mapped[str | None] = mapped_column(ForeignKey("portal_accounts.username"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PublicArticle(Base):
    __tablename__ = "portal_public_articles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    question: Mapped[str] = mapped_column(String(200))
    excerpt: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(16), default="DRAFT")
    author: Mapped[str] = mapped_column(ForeignKey("portal_accounts.username"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    product_id: Mapped[str | None] = mapped_column(ForeignKey("portal_products.id"), index=True)
    audience: Mapped[str | None] = mapped_column(String(40))
    version: Mapped[str | None] = mapped_column(String(40))
    aliases: Mapped[list | None] = mapped_column(JSON)


class Product(Base):
    __tablename__ = "portal_products"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)


class ProductQuestion(Base):
    __tablename__ = "portal_questions"
    __table_args__ = (UniqueConstraint("owner", "request_key", name="uq_portal_question_owner_request"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("portal_accounts.username"), index=True)
    department_id: Mapped[str] = mapped_column(ForeignKey("intake_departments.id"), index=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("portal_products.id"), index=True)
    request_key: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(24), default="ANSWERED")
    ticket_id: Mapped[str | None] = mapped_column(ForeignKey("tickets.ticket_id"), unique=True)
    messages: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    version: Mapped[int] = mapped_column(Integer, default=1)

    __mapper_args__ = {"version_id_col": version}


class PortalAudit(Base):
    __tablename__ = "portal_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor: Mapped[str] = mapped_column(String(100))
    event: Mapped[str] = mapped_column(String(50))
    subject: Mapped[str] = mapped_column(String(150))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class KimiDailyUsage(Base):
    __tablename__ = "portal_kimi_daily_usage"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, default=0)
