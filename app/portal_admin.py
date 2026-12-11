import re
from secrets import token_urlsafe

from sqlalchemy import delete, select

from app.intake_store import (
    IntakeArchiveRow, IntakeDepartmentRow, IntakeUserRow, intake_user_archives, intake_user_departments,
)
from app.models import utcnow
from app.portal_auth import ROLES, audit, fail, password_hash, revoke, utc
from app.portal_models import Availability, PortalAccount


def configure_account(db, username, department, role, *, actor, action):
    username = username.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{2,63}", username):
        fail(422, "账号须为 3 至 64 位字母、数字或 ._-")
    account = db.scalar(select(PortalAccount).where(PortalAccount.username == username).with_for_update())
    temporary = None
    if action == "create":
        if account:
            fail(409, "账号已存在")
        if role not in ROLES or not db.get(IntakeDepartmentRow, department):
            fail(422, "请选择有效的角色和部门")
        person_id = f"portal:{username}"
        db.add(IntakeUserRow(id=person_id, name=username, account_id=username, demo_ip="0.0.0.0"))
        db.flush()
        account = PortalAccount(username=username, person_id=person_id, department_id=department, role=role)
        db.add(account)
    elif not account:
        fail(404, "账号不存在")
    elif action == "update":
        if role not in ROLES or not db.get(IntakeDepartmentRow, department):
            fail(422, "请选择有效的角色和部门")
        if username == actor and role != "admin":
            fail(409, "当前管理员不能移除自己的管理权限")
        account.role = role
        account.department_id = department
        assign_membership(db, account)
    elif action in {"disable", "enable"}:
        if username == actor and action == "disable":
            fail(409, "当前管理员不能停用自己的账号")
        account.active = action == "enable"
    elif action != "reset":
        fail(422, "未知账号操作")

    if action in {"create", "reset"}:
        temporary = token_urlsafe(18)
        account.password_hash = password_hash(temporary)
        account.must_change = True
        account.failed_logins = 0
        account.locked_until = None
    if action == "create":
        assign_membership(db, account)
    if action != "create":
        revoke(db, username)
    audit(db, actor, f"ACCOUNT_{action.upper()}", username)
    return temporary


def assign_membership(db, account):
    db.execute(delete(intake_user_departments).where(intake_user_departments.c.user_id == account.person_id))
    db.execute(delete(intake_user_archives).where(intake_user_archives.c.user_id == account.person_id))
    db.execute(intake_user_departments.insert().values(
        user_id=account.person_id, department_id=account.department_id,
    ))
    archives = db.scalars(select(IntakeArchiveRow.id).where(
        IntakeArchiveRow.department_id == account.department_id,
    ))
    values = [{"user_id": account.person_id, "archive_id": item} for item in archives]
    if values:
        db.execute(intake_user_archives.insert(), values)


def create_department(db, actor, code, name, asset):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,39}", code) or not name.strip() or not asset.strip():
        fail(422, "请填写部门编号、名称和首个资产")
    if len(name) > 200 or len(asset) > 200:
        fail(422, "名称最多 200 字")
    if db.get(IntakeDepartmentRow, code):
        fail(409, "部门编号已存在")
    db.add(IntakeDepartmentRow(id=code, name=name.strip()))
    db.flush()
    db.add(IntakeArchiveRow(id=f"{code}-general", name=asset.strip(), department_id=code))
    audit(db, actor, "DEPARTMENT_CREATED", code)


def review_availability(db, actor, request_id, decision):
    if decision not in {"APPROVED", "REJECTED"}:
        fail(422, "请选择审批结论")
    item = db.scalar(select(Availability).where(Availability.id == request_id).with_for_update())
    if not item:
        fail(404, "申请不存在")
    if item.status != "PENDING" or utc(item.ends_at) <= utcnow():
        fail(409, "申请已处理或时段已结束")
    db.scalar(select(PortalAccount).where(PortalAccount.username == item.username).with_for_update())
    item.status = decision
    item.reviewed_by = actor
    item.reviewed_at = utcnow()
    audit(db, actor, f"AVAILABILITY_{decision}", item.id)
