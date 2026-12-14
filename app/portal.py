import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from secrets import token_urlsafe
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app import PORTAL_TITLE
from app.intake_reports import ReportCreate, ReportReplayConflict
from app.intake_store import IntakeArchiveRow, IntakeDepartmentRow, IntakeIssueTypeRow
from app.models import utcnow
from app.portal_admin import configure_account, create_department, review_availability
from app.portal_auth import (
    HTTPS, LOGIN_COOKIE, SESSION_COOKIE, authenticate, audit, check_form, csrf_token,
    current_account, fail, issue_session, password_hash, revoke, token_digest, utc,
)
from app.portal_db import portal_db, validate_database
from app.portal_knowledge import ask_public, publish_article, retrieve_product_answer, save_article
from app.portal_models import (
    Availability, PortalAccount, PortalAudit, PortalSession, Product, ProductQuestion, PublicArticle,
)
from app.portal_questions import add_message, change_question, clean_message, get_question, product_or_fail, question_query
from app.portal_tickets import (
    EVENT_NAMES, PUBLIC_EVENTS, STATUS, add_ticket_action, eligible_query, linked_report,
    open_report, sla_snapshot, ticket_detail, ticket_list,
)

ROOT = Path(__file__).with_name("portal_ui")
ZONE = ZoneInfo("Asia/Shanghai")


@asynccontextmanager
async def lifespan(_):
    validate_database()
    yield


app = FastAPI(title=PORTAL_TITLE, version="2.0.0", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
templates = Jinja2Templates(directory=ROOT)
templates.env.filters["local"] = lambda value: utc(value).astimezone(ZONE).strftime("%m-%d %H:%M") if value else "—"
templates.env.filters["status"] = lambda value: STATUS.get(value, value)
templates.env.filters["utc"] = utc


def page(request, view, account=None, status=200, **data):
    response = templates.TemplateResponse(request=request, name="portal.html", context={
        "view": view, "account": account, "csrf": csrf_token(request), **data,
    }, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; form-action 'self'"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def go(url):
    return RedirectResponse(url, status_code=303)


@app.get("/static/portal.css")
def stylesheet():
    return FileResponse(ROOT / "portal.css", media_type="text/css", headers={"Cache-Control": "no-cache"})


@app.get("/static/portal.js")
def portal_script():
    return FileResponse(ROOT / "portal.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.exception_handler(HTTPException)
async def render_error(request, exc):
    return page(request, "error", status=exc.status_code, error=exc.detail)


@app.exception_handler(IntegrityError)
@app.exception_handler(StaleDataError)
async def render_conflict(request, exc):
    return page(request, "error", status=409, error="记录已变化，请刷新后重试")


async def values(request, *, login=False):
    form = await request.form(max_fields=25, max_files=0)
    check_form(request, form.get("csrf"), login=login)
    return form


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return utc(parsed if parsed.tzinfo else parsed.replace(tzinfo=ZONE))
    except ValueError:
        fail(422, "请选择有效时间")


def integer(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        fail(422, "无效的记录编号")


@app.get("/")
def home(request: Request, db=Depends(portal_db)):
    try:
        account = current_account(request, db, allow_temporary=True)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        return go("/login")
    if account.must_change:
        return go("/password")
    return go({"employee": "/knowledge", "support": "/questions", "support2": "/tickets?queue=queue",
               "admin": "/admin/operations"}[account.role])


@app.get("/login")
def login_form(request: Request):
    token = token_urlsafe(32)
    response = page(request, "login", login_csrf=token)
    response.set_cookie(LOGIN_COOKIE, token, secure=HTTPS, httponly=True, samesite="strict", max_age=900)
    return response


@app.post("/login")
async def login(request: Request, db=Depends(portal_db)):
    form = await values(request, login=True)
    account = authenticate(db, form.get("username", ""), form.get("password", ""))
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        previous = db.get(PortalSession, token_digest(token))
        if previous:
            db.delete(previous)
    response = go("/")
    response.delete_cookie(LOGIN_COOKIE, secure=HTTPS, httponly=True, samesite="strict")
    issue_session(db, account, response)
    db.commit()
    return response


@app.post("/logout")
async def logout(request: Request, db=Depends(portal_db)):
    account = current_account(request, db, allow_temporary=True)
    await values(request)
    db.delete(db.get(PortalSession, token_digest(request.cookies[SESSION_COOKIE])))
    audit(db, account.username, "LOGOUT", "session")
    db.commit()
    response = go("/login")
    response.delete_cookie(SESSION_COOKIE, secure=HTTPS, httponly=True, samesite="strict")
    return response


@app.get("/password")
def password_form(request: Request, db=Depends(portal_db)):
    return page(request, "password", current_account(request, db, allow_temporary=True))


@app.post("/password")
async def change_password(request: Request, db=Depends(portal_db)):
    current = current_account(request, db, allow_temporary=True)
    form = await values(request)
    account = authenticate(db, current.username, form.get("current", ""))
    if form.get("new") != form.get("confirm") or form.get("new") == form.get("current"):
        fail(422, "新密码须与原密码不同，两次输入须一致")
    account.password_hash = password_hash(form.get("new", ""))
    account.must_change = False
    revoke(db, account.username)
    response = go("/")
    issue_session(db, account, response)
    audit(db, account.username, "PASSWORD_CHANGED", account.username)
    db.commit()
    return response


@app.get("/questions")
def questions(request: Request, db=Depends(portal_db)):
    account = current_account(request, db)
    rows = db.scalars(question_query(account).order_by(ProductQuestion.id.desc())).all()
    return page(request, "questions", account, rows=rows, products=product_names(db))


def product_names(db):
    return {item.id: item.name for item in db.scalars(select(Product).order_by(Product.id))}


@app.get("/questions/{number}")
def question_detail(request: Request, number: int, db=Depends(portal_db)):
    account = current_account(request, db)
    item = get_question(db, account, number)
    ticket_data = ticket_detail(db, account, item.ticket_id) if item.ticket_id and account.role == "employee" else None
    return page(request, "question", account, item=item, product=db.get(Product, item.product_id),
                linked_ticket=ticket_data[0] if ticket_data else None,
                ticket_events=[e for e in ticket_data[0].events if e.event_type in PUBLIC_EVENTS] if ticket_data else [],
                ticket_version=ticket_data[1].version if ticket_data else None, event_names=EVENT_NAMES)


@app.post("/questions/{number}")
async def question_action(request: Request, number: int, db=Depends(portal_db)):
    account = current_account(request, db)
    form = await values(request)
    action = form.get("action")
    if action == "ask_more":
        item = get_question(db, account, number)
        if account.role != "employee" or item.status != "ANSWERED":
            fail(403, "当前问题无法继续向助手提问")
        version = item.version
        question = clean_message(form.get("message"))
        previous = next((message["text"] for message in reversed(item.messages) if message["kind"] == "用户提问"), "")
        answer = await run_in_threadpool(retrieve_product_answer, db, item.product_id, question, previous)
        item = get_question(db, account, number, lock=True)
        if item.version != version:
            fail(409, "问题已更新，请刷新后重试")
        add_message(item, account.username, "用户提问", question)
        record_answer(item, answer)
        db.commit()
    else:
        change_question(db, account, number, action, form.get("message"))
    return go(f"/questions/{number}")


def record_answer(item, answer):
    if answer:
        add_message(item, answer["provider"], "资料回答", answer["text"],
                    citations=answer["citations"], usage=answer["usage"])
    else:
        add_message(item, "产品支持助手", "资料回答", "需要工作人员核实。可点击「未解决，交给工作人员」。")


@app.get("/report")
def report_form(request: Request, question: int | None = None, db=Depends(portal_db)):
    account = current_account(request, db, role="support")
    item = get_question(db, account, question) if question is not None else None
    if item and item.ticket_id:
        return go(f"/questions/{item.id}")
    assets = db.scalars(select(IntakeArchiveRow).where(
        IntakeArchiveRow.department_id == account.department_id,
    ).order_by(IntakeArchiveRow.name)).all()
    users = db.scalars(select(PortalAccount).where(
        PortalAccount.department_id == account.department_id, PortalAccount.role == "employee",
        PortalAccount.active.is_(True),
    ).order_by(PortalAccount.username)).all()
    return page(request, "report", account, assets=assets, users=users, item=item,
                products=product_names(db), request_key=f"report-{token_urlsafe(24)}",
                types=db.scalars(select(IntakeIssueTypeRow).order_by(IntakeIssueTypeRow.name)).all())


@app.post("/report")
async def submit_report(request: Request, db=Depends(portal_db)):
    account = current_account(request, db, role="support")
    form = await values(request)
    item = get_question(db, account, integer(form.get("question_id")), lock=True) if form.get("question_id") else None
    if item and item.ticket_id:
        ticket_detail(db, account, item.ticket_id)
        return go(f"/tickets/{item.ticket_id}")
    if item and item.status != "REVIEW":
        fail(409, "仅待核实问题可以上报")
    product = product_or_fail(db, item.product_id if item else form.get("product_id"))
    owner_name = item.owner if item else form.get("owner")
    owner = db.get(PortalAccount, owner_name) if owner_name else None
    if not owner or owner.department_id != account.department_id or owner.role != "employee" or not owner.active:
        fail(422, "请选择本部门的有效用户")
    if not form.get("issue_type_id"):
        fail(422, "请选择问题类别")
    try:
        payload = ReportCreate(
            request_key=f"question-{item.id}" if item else form.get("request_key"),
            user_id=owner.person_id, department_id=account.department_id,
            archive_id=form.get("archive_id"), issue_type_id=form.get("issue_type_id") or None,
            severity=form.get("severity"), occurred_at=timestamp(form.get("occurred_at", "")),
            description=clean_message(form.get("description")), error_code=form.get("error_code") or None,
            impact_scope=clean_message(form.get("impact_scope"), 500),
        )
        if item is None:
            item = ProductQuestion(owner=owner.username, department_id=owner.department_id, product_id=product.id,
                                   request_key=f"delegate-{payload.request_key}"[:100], messages=[])
            add_message(item, account.username, "一级代为登记", payload.description)
        report, _ = open_report(db, account, payload, owner=owner, product_id=product.id, question=item)
    except ReportReplayConflict as exc:
        fail(409, str(exc))
    except (ValidationError, ValueError):
        fail(422, "请检查上报字段和可选档案")
    return go(f"/tickets/{report.ticket_id}")


@app.get("/tickets")
def tickets(request: Request, queue: str = "", product: str = "", priority: str = "", status: str = "",
            db=Depends(portal_db)):
    account = current_account(request, db)
    allowed = {"employee": {""}, "support": {""}, "support2": {"", "queue", "mine"},
               "admin": {"", "queue", "handoff", "p1", "late"}}
    if queue not in allowed[account.role]:
        fail(403, "当前账号无法查看该队列")
    now = utcnow()
    products = product_names(db)
    if product not in {"", "legacy", *products} or priority not in {"", "P1", "P2", "P3"} or status not in {"", *STATUS}:
        fail(422, "工单筛选条件无效")
    rows = [(t, ownership, sla_snapshot(t, ownership, now)) for t, ownership in
            ticket_list(db, account, queue, product_id=product, priority=priority, status=status)]
    if queue == "late":
        rows = [row for row in rows if row[0].status != "CLOSED" and row[2]["late"]]
    return page(request, "tickets", account, rows=rows, queue=queue, products=products,
                selected_product=product, priority=priority, selected_status=status, states=STATUS)


@app.get("/tickets/{number}")
def detail(request: Request, number: str, db=Depends(portal_db)):
    account = current_account(request, db)
    ticket, ownership = ticket_detail(db, account, number)
    report = linked_report(db, ticket)
    now = utcnow()
    evidence = json.loads(ownership.evidence) if account.role in {"support2", "admin"} else None
    origin = db.scalar(select(ProductQuestion).where(ProductQuestion.ticket_id == number))
    return page(request, "ticket", account, ticket=ticket, ownership=ownership, report=report,
                products=product_names(db), origin=origin,
                asset=db.get(IntakeArchiveRow, report.archive_id) if report else None,
                issue=db.get(IntakeIssueTypeRow, report.issue_type_id) if report and report.issue_type_id else None,
                events=[e for e in ticket.events if account.role in {"support2", "admin"} or e.event_type in PUBLIC_EVENTS],
                event_names=EVENT_NAMES, evidence=evidence, sla=sla_snapshot(ticket, ownership, now),
                assignees=db.scalars(eligible_query(ownership.department_id, now)).all() if account.role == "admin" else [])


@app.post("/tickets/{number}")
async def ticket_action(request: Request, number: str, db=Depends(portal_db)):
    account = current_account(request, db)
    form = await values(request)
    add_ticket_action(db, account, number, form.get("action"), form.get("note", ""),
                      form.get("target", ""), integer(form.get("version")))
    if account.role == "employee" and form.get("return_question"):
        item = db.scalar(select(ProductQuestion).where(ProductQuestion.ticket_id == number))
        if item:
            return go(f"/questions/{item.id}")
    return go(f"/tickets/{number}")


@app.get("/availability")
def availability(request: Request, db=Depends(portal_db)):
    account = current_account(request, db)
    if account.role not in {"support2", "admin"}:
        fail(403, "当前账号无法查看可用时段")
    query = select(Availability).order_by(Availability.starts_at.desc())
    if account.role == "support2":
        query = query.where(Availability.username == account.username)
    return page(request, "availability", account, rows=db.scalars(query).all(), now=utcnow())


@app.post("/availability")
async def save_availability(request: Request, db=Depends(portal_db)):
    account = current_account(request, db)
    form = await values(request)
    if account.role == "support2":
        start, end = timestamp(form.get("start", "")), timestamp(form.get("end", ""))
        if start >= end or end <= utcnow():
            fail(422, "结束时间须晚于开始时间及当前时间")
        item = Availability(username=account.username, starts_at=start, ends_at=end)
        db.add(item)
        db.flush()
        audit(db, account.username, "AVAILABILITY_REQUEST", item.id)
    elif account.role == "admin":
        review_availability(db, account.username, integer(form.get("id")), form.get("decision"))
    else:
        fail(403, "当前账号无法操作可用时段")
    db.commit()
    return go("/availability")


@app.get("/admin/accounts")
def accounts(request: Request, db=Depends(portal_db)):
    account = current_account(request, db, role="admin")
    return account_page(request, db, account)


def account_page(request, db, account, **kwargs):
    return page(request, "accounts", account,
                people=db.scalars(select(PortalAccount).order_by(PortalAccount.username)).all(),
                departments=db.scalars(select(IntakeDepartmentRow).order_by(IntakeDepartmentRow.id)).all(),
                **kwargs)


@app.post("/admin/accounts")
async def manage_account(request: Request, db=Depends(portal_db)):
    account = current_account(request, db, role="admin")
    form = await values(request)
    if form.get("action") == "department":
        create_department(db, account.username, form.get("code", ""), form.get("name", ""), form.get("asset", ""))
        temporary = None
    else:
        temporary = configure_account(db, form.get("username", ""), form.get("department", ""),
                                      form.get("role", ""), actor=account.username, action=form.get("action"))
    db.commit()
    if temporary:
        # An administrator resetting their own password immediately loses the session.
        return page(request, "temporary", temporary=temporary, username=form.get("username"))
    return go("/admin/accounts")


@app.get("/knowledge")
def knowledge(request: Request, db=Depends(portal_db)):
    account = current_account(request, db)
    if account.role == "employee":
        return page(request, "ask", account, products=product_names(db), request_key=f"ask-{token_urlsafe(24)}")
    return knowledge_page(request, db, account)


def knowledge_page(request, db, account, **kwargs):
    query = select(PublicArticle).order_by(PublicArticle.id.desc())
    if account.role != "admin":
        query = query.where(PublicArticle.status == "PUBLISHED")
    return page(request, "knowledge", account, articles=db.scalars(query).all(), products=product_names(db), **kwargs)


@app.post("/knowledge")
async def knowledge_action(request: Request, db=Depends(portal_db)):
    account = current_account(request, db)
    form = await values(request)
    action = form.get("action")
    if action == "product_ask":
        if account.role != "employee":
            fail(403, "请使用用户账号提问")
        product = product_or_fail(db, form.get("product_id"))
        question = clean_message(form.get("question"), 1000)
        key = form.get("request_key", "")
        if not 8 <= len(key) <= 100:
            fail(422, "提问表单无效，请刷新")
        existing = db.scalar(select(ProductQuestion).where(
            ProductQuestion.owner == account.username, ProductQuestion.request_key == key,
        ))
        if existing:
            if existing.product_id != product.id or existing.messages[0]["text"] != question:
                fail(409, "该表单已提交，请打开新提问页面")
            return go(f"/questions/{existing.id}")
        answer = await run_in_threadpool(retrieve_product_answer, db, product.id, question)
        existing = ProductQuestion(owner=account.username, department_id=account.department_id,
                                   product_id=product.id, request_key=key, messages=[])
        add_message(existing, account.username, "用户提问", question)
        record_answer(existing, answer)
        db.add(existing)
        db.commit()
        return go(f"/questions/{existing.id}")
    if action == "ask":
        question = form.get("question", "")
        if not 1 <= len(question.strip()) <= 200:
            fail(422, "请输入 1 至 200 字的公开问题")
        answer = await run_in_threadpool(ask_public, db, question)
        return knowledge_page(request, db, account, asked=True, answer=answer)
    if account.role != "admin":
        fail(403, "仅管理员可发布公开知识")
    if action == "draft":
        code = form.get("product_id")
        if code:
            product_or_fail(db, code)
        save_article(db, account.username, form.get("question", ""), form.get("excerpt", ""), form.get("source", ""),
                     product_id=code or None, aliases=form.get("aliases", ""), audience=form.get("audience", ""))
    elif action in {"PUBLISHED", "WITHDRAWN"}:
        publish_article(db, account.username, integer(form.get("id")), action)
    else:
        fail(422, "未知知识操作")
    db.commit()
    return go("/knowledge")


@app.get("/admin/operations")
def operations(request: Request, audit_page: int = Query(1, ge=1), db=Depends(portal_db)):
    account = current_account(request, db, role="admin")
    now = utcnow()
    rows = ticket_list(db, account, "")
    active = [(ticket, owner) for ticket, owner in rows if ticket.status != "CLOSED"]
    metrics = [
        ("未分派", sum(owner.assignee is None for _, owner in active), "queue", "stack"),
        ("待分派 P1", sum(owner.assignee is None and ticket.priority == "P1" for ticket, owner in active), "p1", "flag"),
        ("逾期未关闭", sum(sla_snapshot(ticket, owner, now)["late"] for ticket, owner in active), "late", "time"),
        ("待交接", len(ticket_list(db, account, "handoff")), "handoff", "swap"),
    ]
    stages = [(state, label, sum(ticket.status == state for ticket, _ in rows)) for state, label in STATUS.items()]
    recent = db.scalars(select(PortalAudit).order_by(PortalAudit.id.desc()).limit(100)).all()
    page_size = 10
    total_pages = max(1, (len(recent) + page_size - 1) // page_size)
    page_number = min(audit_page, total_pages)
    start = (page_number - 1) * page_size
    return page(
        request, "operations", account, metrics=metrics, stages=stages, ticket_total=len(rows),
        audit=recent[start:start + page_size], audit_page=page_number, audit_pages=total_pages,
        audit_total=len(recent), event_names=EVENT_NAMES,
        audit_labels={
            "TICKET_CREATED": "创建工单", "LOGIN": "登录", "LOGIN_FAILED": "登录失败", "LOGOUT": "退出登录",
            "PASSWORD_CHANGED": "修改密码", "LOCAL_PASSWORD_SET": "设置验收密码", "ACCOUNT_CREATE": "创建账号",
            "ACCOUNT_UPDATE": "更新账号权限", "ACCOUNT_DISABLE": "停用账号", "ACCOUNT_ENABLE": "启用账号",
            "ACCOUNT_RESET": "重置密码", "DEPARTMENT_CREATED": "新增部门", "ARTICLE_DRAFTED": "创建知识草稿",
            "ARTICLE_PUBLISHED": "发布知识", "ARTICLE_WITHDRAWN": "下架知识", "AVAILABILITY_REQUEST": "提交时段申请",
            "AVAILABILITY_APPROVED": "批准时段", "AVAILABILITY_REJECTED": "驳回时段", "QUESTION_REVIEW": "请求人工核实",
            "QUESTION_RESOLVED": "确认问题解决", "QUESTION_SUPPLEMENT": "补充问题", "QUESTION_REPLY": "一级回复",
        },
    )
