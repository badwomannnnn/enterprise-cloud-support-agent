from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import TypedDict

from sqlalchemy import JSON, Column, ForeignKey, String, Table, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.intake_catalog import (
    BaseArchive,
    DemoUser,
    Department,
    IntakeCatalog,
    IssueType,
    NetworkMapping,
    load_intake_catalog,
)
from app.models import Base


class IntakeDepartmentRow(Base):
    __tablename__ = "intake_departments"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))


class IntakeUserRow(Base):
    __tablename__ = "intake_users"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    account_id: Mapped[str] = mapped_column(String(100))
    demo_ip: Mapped[str] = mapped_column(String(45))


class IntakeArchiveRow(Base):
    __tablename__ = "intake_archives"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    department_id: Mapped[str] = mapped_column(ForeignKey("intake_departments.id"), index=True)


class IntakeIssueTypeRow(Base):
    __tablename__ = "intake_issue_types"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    error_codes: Mapped[list[str]] = mapped_column(JSON)


class IntakeNetworkMappingRow(Base):
    __tablename__ = "intake_network_mappings"

    network: Mapped[str] = mapped_column(String(50), primary_key=True)
    department_id: Mapped[str] = mapped_column(ForeignKey("intake_departments.id"), index=True)


intake_user_departments = Table(
    "intake_user_departments",
    Base.metadata,
    Column("user_id", ForeignKey("intake_users.id"), primary_key=True),
    Column("department_id", ForeignKey("intake_departments.id"), primary_key=True),
)

intake_user_archives = Table(
    "intake_user_archives",
    Base.metadata,
    Column("user_id", ForeignKey("intake_users.id"), primary_key=True),
    Column("archive_id", ForeignKey("intake_archives.id"), primary_key=True),
)


class SyncResult(TypedDict):
    source_system: str
    created: int
    updated: int
    unchanged: int


def load_db_catalog(db: Session) -> IntakeCatalog:
    if db.get_bind().dialect.name == "sqlite":
        # SQLite's default driver mode does not open a transaction for SELECT alone.
        # A read savepoint keeps catalog rows and memberships in the same snapshot.
        with db.connection().begin_nested():
            return _read_catalog(db)
    return _read_catalog(db)


def _read_catalog(db: Session) -> IntakeCatalog:
    user_departments: dict[str, list[str]] = defaultdict(list)
    for user_id, department_id in db.execute(select(intake_user_departments)):
        user_departments[user_id].append(department_id)

    user_archives: dict[str, list[str]] = defaultdict(list)
    for user_id, archive_id in db.execute(select(intake_user_archives)):
        user_archives[user_id].append(archive_id)

    return IntakeCatalog(
        departments=tuple(
            Department(id=row.id, name=row.name)
            for row in db.scalars(select(IntakeDepartmentRow).order_by(IntakeDepartmentRow.id))
        ),
        users=tuple(
            DemoUser(
                id=row.id,
                name=row.name,
                account_id=row.account_id,
                demo_ip=row.demo_ip,
                department_ids=tuple(sorted(user_departments[row.id])),
                archive_ids=tuple(sorted(user_archives[row.id])),
            )
            for row in db.scalars(select(IntakeUserRow).order_by(IntakeUserRow.id))
        ),
        archives=tuple(
            BaseArchive(id=row.id, name=row.name, department_id=row.department_id)
            for row in db.scalars(select(IntakeArchiveRow).order_by(IntakeArchiveRow.id))
        ),
        issue_types=tuple(
            IssueType(id=row.id, name=row.name, error_codes=tuple(row.error_codes))
            for row in db.scalars(select(IntakeIssueTypeRow).order_by(IntakeIssueTypeRow.id))
        ),
        network_mappings=tuple(
            NetworkMapping(network=row.network, department_id=row.department_id)
            for row in db.scalars(select(IntakeNetworkMappingRow).order_by(IntakeNetworkMappingRow.network))
        ),
    )


def _add_memberships(db: Session, user: DemoUser) -> None:
    db.execute(
        intake_user_departments.insert(),
        [{"user_id": user.id, "department_id": department_id} for department_id in user.department_ids],
    )
    if user.archive_ids:
        db.execute(
            intake_user_archives.insert(),
            [{"user_id": user.id, "archive_id": archive_id} for archive_id in user.archive_ids],
        )


def seed_intake_catalog(db: Session) -> None:
    """Populate the initial demo master data in one transaction."""
    if db.scalar(select(IntakeDepartmentRow.id).limit(1)) is not None:
        return

    catalog = load_intake_catalog()
    try:
        db.add_all([IntakeDepartmentRow(**row.model_dump()) for row in catalog.departments])
        db.flush()
        db.add_all([IntakeArchiveRow(**row.model_dump()) for row in catalog.archives])
        db.add_all([
            IntakeIssueTypeRow(id=row.id, name=row.name, error_codes=list(row.error_codes))
            for row in catalog.issue_types
        ])
        db.add_all([
            IntakeNetworkMappingRow(network=str(row.network), department_id=row.department_id)
            for row in catalog.network_mappings
        ])
        db.add_all([
            IntakeUserRow(id=row.id, name=row.name, account_id=row.account_id, demo_ip=str(row.demo_ip))
            for row in catalog.users
        ])
        db.flush()
        for user in catalog.users:
            _add_memberships(db, user)
        db.commit()
    except IntegrityError:
        db.rollback()
        if db.scalar(select(IntakeDepartmentRow.id).limit(1)) is None:
            raise
    except Exception:
        db.rollback()
        raise


def sync_departments(db: Session, departments: Sequence[Department] | None = None) -> SyncResult:
    result: SyncResult = {
        "source_system": "demo-org" if departments is None else "org-import",
        "created": 0,
        "updated": 0,
        "unchanged": 0,
    }
    try:
        incoming = tuple(load_intake_catalog().departments if departments is None else departments)
        if len({row.id for row in incoming}) != len(incoming):
            raise ValueError("同步批次包含重复部门编号")

        catalog = load_db_catalog(db)
        existing = {row.id: row for row in catalog.departments}
        merged = existing | {row.id: row for row in incoming}
        IntakeCatalog.model_validate({**catalog.model_dump(), "departments": tuple(merged.values())})

        for department in incoming:
            current = db.get(IntakeDepartmentRow, department.id)
            if current is None:
                db.add(IntakeDepartmentRow(id=department.id, name=department.name))
                result["created"] += 1
            elif current.name != department.name:
                current.name = department.name
                result["updated"] += 1
            else:
                result["unchanged"] += 1
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError("部门同步违反数据约束") from exc
    except Exception:
        db.rollback()
        raise
    return result


def sync_users(db: Session, users: Sequence[DemoUser] | None = None) -> SyncResult:
    result: SyncResult = {
        "source_system": "demo-directory" if users is None else "directory-import",
        "created": 0,
        "updated": 0,
        "unchanged": 0,
    }
    try:
        incoming = tuple(load_intake_catalog().users if users is None else users)
        if len({row.id for row in incoming}) != len(incoming):
            raise ValueError("同步批次包含重复用户编号")

        normalized_users: list[DemoUser] = []
        for user in incoming:
            if (
                len(set(user.department_ids)) != len(user.department_ids)
                or len(set(user.archive_ids)) != len(user.archive_ids)
            ):
                raise ValueError(f"用户 {user.id} 包含重复部门或基础档案")
            normalized_users.append(user.model_copy(update={
                "department_ids": tuple(sorted(user.department_ids)),
                "archive_ids": tuple(sorted(user.archive_ids)),
            }))

        catalog = load_db_catalog(db)
        existing = {row.id: row for row in catalog.users}
        merged = existing | {row.id: row for row in normalized_users}
        IntakeCatalog.model_validate({**catalog.model_dump(), "users": tuple(merged.values())})

        for user in normalized_users:
            previous = existing.get(user.id)
            if previous == user:
                result["unchanged"] += 1
                continue

            current = db.get(IntakeUserRow, user.id)
            if current is None:
                db.add(IntakeUserRow(
                    id=user.id, name=user.name, account_id=user.account_id, demo_ip=str(user.demo_ip),
                ))
                db.flush()
                result["created"] += 1
            else:
                current.name = user.name
                current.account_id = user.account_id
                current.demo_ip = str(user.demo_ip)
                db.execute(delete(intake_user_departments).where(intake_user_departments.c.user_id == user.id))
                db.execute(delete(intake_user_archives).where(intake_user_archives.c.user_id == user.id))
                result["updated"] += 1
            _add_memberships(db, user)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError("用户同步违反数据约束") from exc
    except Exception:
        db.rollback()
        raise
    return result
