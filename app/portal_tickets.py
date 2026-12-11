import json
from datetime import timedelta

from sqlalchemy import case, exists, or_, select
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.exc import StaleDataError

from app.intake_reports import IntakeReport, register_report
from app.models import Ticket, TimelineEvent, utcnow
from app.portal_auth import audit, fail, utc
from app.portal_models import Availability, PortalAccount, TicketOwnership
from app.repository import ALLOWED_TRANSITIONS, stage_ticket
from app.schemas import IntentType, Priority, TicketCreate, TicketStatus
from app.security import redact_sensitive_data
from app.tools import ERROR_CODES

STATUS = {
    "NEW": "待接单", "HUMAN_PROCESSING": "处理中", "NEED_INFO": "待员工补充",
    "RESOLVED": "待员工确认", "CLOSED": "已关闭",
}
PUBLIC_EVENTS = {"CREATED", "PUBLIC_REPLY", "EMPLOYEE_REPLY", "NEED_INFO", "RESOLVE", "CLOSE", "REOPEN"}
SLA = {"P1": (30, 240), "P2": (240, 1440), "P3": (480, 2880)}
EVENT_NAMES = {
    "CREATED": "提交工单", "PUBLIC_REPLY": "公开回复", "EMPLOYEE_REPLY": "员工补充",
    "NEED_INFO": "请补充信息", "RESOLVE": "处理方案", "CLOSE": "确认关闭",
    "REOPEN": "反馈未解决", "INTERNAL_NOTE": "内部备注", "ASSIGN": "领取或分派", "RETURN": "退回队列",
}


def ticket_query(account):
    query = select(Ticket, TicketOwnership).join(TicketOwnership)
    if account.role == "employee":
        return query.where(TicketOwnership.owner == account.username)
    if account.role == "support":
        return query.where(TicketOwnership.department_id == account.department_id,
                           TicketOwnership.reported_by == account.username)
    if account.role == "support2":
        return query.where(TicketOwnership.department_id == account.department_id)
    if account.role == "admin":
        return query
    fail(403, "当前账号无法查看工单")


def ticket_detail(db, account, number):
    row = db.execute(ticket_query(account).where(Ticket.ticket_id == number)).first()
    if row is None:
        fail(404, "工单不存在")
    return row


def ticket_list(db, account, queue, *, product_id="", priority="", status=""):
    query = ticket_query(account).options(selectinload(Ticket.events))
    if product_id:
        query = query.where(TicketOwnership.product_id == product_id) if product_id != "legacy" else query.where(
            TicketOwnership.product_id.is_(None)
        )
    if priority:
        query = query.where(Ticket.priority == priority)
    if status:
        query = query.where(Ticket.status == status)
    if queue == "queue":
        query = query.where(TicketOwnership.assignee.is_(None), Ticket.status != "CLOSED")
    elif queue == "mine":
        query = query.where(TicketOwnership.assignee == account.username, Ticket.status != "CLOSED")
    elif queue == "handoff":
        eligible_assignee = exists(select(PortalAccount.username).where(
            PortalAccount.username == TicketOwnership.assignee,
            PortalAccount.department_id == TicketOwnership.department_id,
            PortalAccount.role == "support2", PortalAccount.active.is_(True),
        )).correlate(TicketOwnership)
        query = query.where(
            TicketOwnership.assignee.is_not(None), Ticket.status != "CLOSED",
            or_(unavailable_at(TicketOwnership.assignee, utcnow()), ~eligible_assignee),
        )
    elif queue == "p1":
        query = query.where(Ticket.priority == "P1", TicketOwnership.assignee.is_(None), Ticket.status != "CLOSED")
    priority_order = case({"P1": 0, "P2": 1, "P3": 2}, value=Ticket.priority, else_=3)
    return db.execute(query.order_by(priority_order, Ticket.created_at.desc(), Ticket.id.desc())).all()


def open_report(db, account, payload, *, owner=None, product_id=None, question=None):
    owner = owner or account
    def link(report):
        priority = {"HIGH": Priority.P1, "MEDIUM": Priority.P2, "LOW": Priority.P3}[report.severity]
        error = redact_sensitive_data(payload.error_code or "")[0] or None
        impact = redact_sensitive_data(payload.impact_scope or "")[0] or None
        if error and not error.isascii():
            fail(422, "请填写标准错误码")
        ticket = stage_ticket(db, TicketCreate(
            title=report.description[:100] if len(report.description) >= 3 else f"问题：{report.description}",
            description=report.description if len(report.description) >= 3 else f"问题：{report.description}",
            priority=priority, error_code=error, impact_scope=impact,
            problem_type=IntentType.SERVICE_INCIDENT if priority == Priority.P1 else IntentType.API_ERROR,
            source="product-feedback" if product_id else "employee-portal",
        ), account.username)
        report.ticket_id = ticket.ticket_id
        first_reply, resolution = SLA[priority.value]
        db.add(TicketOwnership(
            ticket_pk=ticket.id, owner=owner.username, department_id=report.department_id,
            product_id=product_id, reported_by=account.username if product_id else None,
            first_reply_minutes=first_reply, resolution_minutes=resolution,
            evidence=json.dumps({
                "rule": "PILOT-1", "severity": report.severity, "error_hint": ERROR_CODES.get(error, {}).get("meaning"),
            }, ensure_ascii=False),
        ))
        if question is not None:
            question.ticket_id = ticket.ticket_id
            question.status = "ESCALATED"
            db.add(question)
        audit(db, account.username, "TICKET_CREATED", ticket.ticket_id)

    return register_report(db, payload, verified_identity=True, link_ticket=link,
                           request_context=f"{account.username}:{product_id}" if product_id else "")


def unavailable_at(username, now):
    return exists(select(Availability.id).where(
        Availability.username == username, Availability.status == "APPROVED",
        Availability.starts_at <= now, Availability.ends_at > now,
    )).correlate(TicketOwnership, PortalAccount)


def eligible_query(department_id, now):
    return select(PortalAccount).where(
        PortalAccount.active.is_(True), PortalAccount.role == "support2",
        PortalAccount.department_id == department_id, ~unavailable_at(PortalAccount.username, now),
    ).order_by(PortalAccount.username)


def transition(ticket, status):
    if status != ticket.status and TicketStatus(status) not in ALLOWED_TRANSITIONS[TicketStatus(ticket.status)]:
        fail(409, "当前状态无法执行该操作")
    ticket.status = status


def add_ticket_action(db, account, number, action, note="", target="", expected_version=None):
    ticket, ownership = ticket_detail(db, account, number)
    if account.role == "support":
        fail(403, "一级工作人员只能查看上报进度")
    if expected_version != ownership.version or ticket.status == "CLOSED":
        fail(409, "工单状态已变化，请刷新后重试")
    previous = ticket.status
    note = redact_sensitive_data(note.strip())[0]
    if len(note) > 8000:
        fail(422, "单条消息最多 8000 字")
    if action in {"ASSIGN", "RETURN"}:
        if account.role == "support2" and action == "ASSIGN" and ownership.assignee is None:
            target = account.username
        elif account.role != "admin":
            fail(403, "当前账号无法分派或退回工单")
        if action == "ASSIGN":
            assignee = db.scalar(select(PortalAccount).where(
                PortalAccount.username == target,
            ).with_for_update().execution_options(populate_existing=True))
            if not assignee or db.scalar(
                eligible_query(ownership.department_id, utcnow()).where(PortalAccount.username == target)
            ) is None:
                fail(409, "负责人必须具备部门权限且当前可用")
            ownership.assignee = target
            if ticket.status == "NEW":
                transition(ticket, "HUMAN_PROCESSING")
            note = f"负责人更新为 {target}"
        else:
            if ownership.assignee is None:
                fail(409, "工单已经在待分派队列")
            ownership.assignee = None
            note = "已退回原部门队列"
        ticket.assignee = ownership.assignee
    elif account.role == "support2" and ownership.assignee == account.username:
        if action not in {"PUBLIC_REPLY", "INTERNAL_NOTE", "NEED_INFO", "RESOLVE"}:
            fail(403, "当前账号无法执行该操作")
        if not note:
            fail(422, "请填写处理内容")
        if action in {"NEED_INFO", "RESOLVE"} and ticket.status != "HUMAN_PROCESSING":
            fail(409, "只有处理中工单可以请求补充或提交方案")
        if action == "NEED_INFO":
            transition(ticket, "NEED_INFO")
        if action == "RESOLVE":
            ticket.solution = note
            transition(ticket, "RESOLVED")
    elif account.role == "employee":
        if action == "EMPLOYEE_REPLY" and ticket.status in {"NEW", "HUMAN_PROCESSING", "NEED_INFO"}:
            if not note:
                fail(422, "请填写补充信息")
            if ticket.status == "NEED_INFO":
                transition(ticket, "HUMAN_PROCESSING")
        elif action in {"CLOSE", "REOPEN"} and ticket.status == "RESOLVED":
            if action == "REOPEN" and not note:
                fail(422, "请说明仍存在的问题")
            transition(ticket, "CLOSED" if action == "CLOSE" else "HUMAN_PROCESSING")
            if action == "REOPEN":
                ticket.solution = None
        else:
            fail(403, "当前状态不允许该员工操作")
    else:
        fail(403, "当前账号无法更新这张工单")
    ownership.version += 1
    db.add(TimelineEvent(
        ticket_pk=ticket.id, actor=account.username, event_type=action,
        from_status=previous, to_status=ticket.status, note=note,
    ))
    audit(db, account.username, action, number)
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        fail(409, "工单已被其他人更新，请刷新后重试")


def sla_snapshot(ticket, ownership, now):
    created = utc(ticket.created_at)
    first_reply = None
    handling = timedelta()
    cursor = created
    status = "NEW"
    for event in ticket.events:
        moment = min(now, max(cursor, utc(event.created_at)))
        if status in {"NEW", "HUMAN_PROCESSING"}:
            handling += moment - cursor
        if first_reply is None and event.event_type in {"PUBLIC_REPLY", "NEED_INFO", "RESOLVE"}:
            first_reply = moment
        status = event.to_status or status
        cursor = moment
    if status in {"NEW", "HUMAN_PROCESSING"}:
        handling += max(now - cursor, timedelta())
    reply = max((first_reply or now) - created, timedelta())
    return {
        "first_minutes": int(reply.total_seconds() // 60),
        "first_done": first_reply is not None,
        "resolution_minutes": int(handling.total_seconds() // 60),
        "late": (reply > timedelta(minutes=ownership.first_reply_minutes)
                 or handling > timedelta(minutes=ownership.resolution_minutes)),
    }


def linked_report(db, ticket):
    return db.scalar(select(IntakeReport).where(IntakeReport.ticket_id == ticket.ticket_id))
