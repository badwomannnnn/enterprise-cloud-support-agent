import re
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app.models import Base, Ticket, TimelineEvent, utcnow
from app.intake_store import IntakeIssueTypeRow
from app.portal import app
from app.portal_admin import configure_account, create_department
from app.portal_auth import password_hash
from app.portal_db import portal_db
from app.portal_models import PortalAccount, Product, TicketOwnership
from app.portal_bootstrap import seed_manuals
from app.portal_knowledge import ask_public
from app import portal_knowledge
from app.portal_tickets import sla_snapshot


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    monkeypatch.setenv("PORTAL_KIMI_DAILY_CALLS", "0")
    pg_url = os.getenv("PORTAL_TEST_DATABASE_URL")
    if pg_url:
        schema = "portal_test_" + uuid4().hex
        admin = create_engine(pg_url)
        with admin.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
        engine = create_engine(pg_url, connect_args={"options": f"-c search_path={schema}"})
    else:
        engine = create_engine(f"sqlite:///{(tmp_path / 'pilot.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    password = "integration-test-passphrase"
    hashed = password_hash(password)
    with factory.begin() as db:
        db.add(IntakeIssueTypeRow(id="service", name="服务不可用", error_codes=["503"]))
        for dept in ("one", "two"):
            create_department(db, "test", dept, f"部门 {dept}", "业务系统")
        for name, dept, role in (
            ("reporter", "one", "employee"), ("peer-user", "one", "employee"),
            ("first-line", "one", "support"), ("other-first-line", "two", "support"),
            ("engineer", "one", "support2"), ("peer-eng", "one", "support2"),
            ("other-eng", "two", "support2"), ("manager", "one", "admin"),
        ):
            configure_account(db, name, dept, role, actor="test", action="create")
            account = db.get(PortalAccount, name)
            account.password_hash = hashed
            account.must_change = name == "reporter"
        db.add_all([Product(id="xueban", name="校园事务助手"), Product(id="graph", name="职业成长导航")])

    def dependency():
        with factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, portal_db, dependency)
    yield factory, password
    engine.dispose()
    if pg_url:
        with admin.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def field(response, name):
    match = re.search(f'name="{name}" value="([^"]+)"', response.text)
    assert match, (response.status_code, name, response.text[:200])
    return match.group(1)


def sign_in(name, password):
    client = TestClient(app, base_url="https://testserver", follow_redirects=False)
    login = client.get("/login")
    response = client.post("/login", data={
        "csrf": field(login, "csrf"), "username": name, "password": password,
    })
    assert response.status_code == 303
    return client


def post(client, url, **data):
    form = client.get(url)
    return client.post(url, data={"csrf": field(form, "csrf"), **data})


def report_data(client, description, owner="reporter"):
    form = client.get("/report")
    return {
        "csrf": field(form, "csrf"), "request_key": field(form, "request_key"),
        "archive_id": "one-general", "severity": "HIGH", "occurred_at": "2026-12-11T08:00:00",
        "issue_type_id": "service", "product_id": "xueban", "owner": owner,
        "description": description, "error_code": "503", "impact_scope": "关键系统暂不可用",
    }


def action(client, url, name, note="", **data):
    form = client.get(url)
    return client.post(url, data={
        "csrf": field(form, "csrf"), "version": field(form, "version"),
        "action": name, "note": note, **data,
    })


def test_portal_workflow_and_isolation(pilot):
    factory, password = pilot
    employee = sign_in("reporter", password)
    assert employee.get("/tickets").status_code == 403
    assert post(employee, "/password", current=password, new="employee-new-passphrase",
                confirm="employee-new-passphrase").status_code == 303
    assert TestClient(app, base_url="https://testserver").get("/tickets").status_code == 401
    assert employee.get("/admin/operations").status_code == 403
    assert employee.post("/report", data={}).status_code == 403

    first_line = sign_in("first-line", password)
    data = report_data(first_line, "系统故障，请恢复业务")
    created = first_line.post("/report", data=data)
    assert created.status_code == 303
    url = created.headers["location"]
    assert first_line.post("/report", data=data).headers["location"] == url
    assert first_line.post("/report", data={**data, "description": "不同内容"}).status_code == 409

    peer = sign_in("peer-user", password)
    other = sign_in("other-eng", password)
    assert peer.get(url).status_code == other.get(url).status_code == 404
    assert "系统故障" not in other.get("/tickets").text
    engineer = sign_in("engineer", password)
    manager = sign_in("manager", password)
    competing = sign_in("peer-eng", password)
    stale_form = competing.get(url)
    assert action(engineer, url, "ASSIGN").status_code == 303
    assert competing.post(url, data={
        "csrf": field(stale_form, "csrf"), "version": field(stale_form, "version"), "action": "ASSIGN",
    }).status_code == 409
    assert action(engineer, url, "INTERNAL_NOTE", "内部测试记录").status_code == 303
    assert "内部测试记录" in engineer.get(url).text
    assert "内部测试记录" not in employee.get(url).text
    assert action(engineer, url, "NEED_INFO", "请提供发生时间").status_code == 303
    assert action(employee, url, "EMPLOYEE_REPLY", "上午八点").status_code == 303
    assert action(engineer, url, "RESOLVE", "已重启服务").status_code == 303
    assert action(employee, url, "REOPEN", "还有问题").status_code == 303
    assert action(engineer, url, "RESOLVE", "已复核").status_code == 303
    assert action(employee, url, "CLOSE").status_code == 303
    assert "已关闭" in employee.get(url).text
    assert url in manager.get("/admin/operations").text
    with factory() as db:
        ticket = db.scalar(select(Ticket))
        ownership = db.get(TicketOwnership, ticket.id)
        assert ticket.status == "CLOSED"
        assert sla_snapshot(ticket, ownership, utcnow())["first_done"]

    assert post(manager, "/admin/accounts", action="disable", username="engineer").status_code == 303
    assert engineer.get("/tickets").status_code == 401


def test_handoff_and_public_knowledge(pilot):
    _, password = pilot
    employee = sign_in("peer-user", password)
    engineer = sign_in("engineer", password)
    manager = sign_in("manager", password)
    first_line = sign_in("first-line", password)
    ticket = first_line.post("/report", data=report_data(first_line, "请检查服务可用性", "peer-user")).headers["location"]
    assert action(engineer, ticket, "ASSIGN").status_code == 303
    now = utcnow()
    assert post(engineer, "/availability", start=(now-timedelta(minutes=15)).isoformat(),
                end=(now+timedelta(hours=1)).isoformat()).status_code == 303
    assert post(manager, "/availability", id="1", decision="APPROVED").status_code == 303
    assert ticket in manager.get("/tickets?queue=handoff").text
    assert action(manager, ticket, "RETURN").status_code == 303
    assert ticket in manager.get("/tickets?queue=p1").text
    assert action(engineer, ticket, "ASSIGN").status_code == 409
    assert action(manager, ticket, "ASSIGN", target="other-eng").status_code == 409
    assert action(manager, ticket, "ASSIGN", target="peer-eng").status_code == 303

    question = "如何检查公开状态"
    assert post(manager, "/knowledge", action="draft", question=question,
                excerpt="查看公开状态页。", source="https://example.com/status").status_code == 303
    assert question not in employee.get("/knowledge").text
    assert post(manager, "/knowledge", action="PUBLISHED", id="1").status_code == 303
    reply = post(employee, "/knowledge", action="ask", question=question)
    assert "查看公开状态页。" in reply.text
    assert "https://example.com/status" in reply.text
    assert post(manager, "/knowledge", action="WITHDRAWN", id="1").status_code == 303
    assert "没有匹配的公开条目" in post(employee, "/knowledge", action="ask", question=question).text


def test_public_model_input_and_budget(pilot, monkeypatch):
    from types import SimpleNamespace

    factory, password = pilot
    manager = sign_in("manager", password)
    question = "How do I check status?"
    assert post(manager, "/knowledge", action="draft", question=question,
                excerpt="Use the public status page.", source="https://example.com/status").status_code == 303
    assert post(manager, "/knowledge", action="PUBLISHED", id="1").status_code == 303
    sent = []

    class Model:
        def __init__(self, settings):
            pass

        def generate_answer(self, **payload):
            sent.append(payload)
            raise TimeoutError()

    monkeypatch.setattr(portal_knowledge, "KimiLLMClient", Model)
    monkeypatch.setattr(portal_knowledge, "get_settings", lambda: SimpleNamespace(
        kimi_api_key="test", kimi_base_url="https://api.moonshot.cn/v1",
    ))
    monkeypatch.setenv("PORTAL_KIMI_DAILY_CALLS", "1")
    with factory() as db:
        assert ask_public(db, f"{question} private report text") is None
        assert not sent
        assert ask_public(db, question.lower())["text"] == "Use the public status page."
        assert ask_public(db, question)["provider"] == "公开知识库"
    assert len(sent) == 1
    assert sent[0]["question"] == question
    assert sent[0]["citations"][0].excerpt == "Use the public status page."
    assert sent[0]["tool_calls"] == []


def test_resolution_clock_pauses_for_employee():
    start = utcnow()
    ticket = Ticket(created_at=start, events=[
        TimelineEvent(created_at=start + timedelta(minutes=15), event_type="ASSIGN", to_status="HUMAN_PROCESSING"),
        TimelineEvent(created_at=start + timedelta(minutes=20), event_type="NEED_INFO", to_status="NEED_INFO"),
        TimelineEvent(created_at=start + timedelta(minutes=35), event_type="RETURN", to_status="NEED_INFO"),
        TimelineEvent(created_at=start + timedelta(minutes=50), event_type="EMPLOYEE_REPLY", to_status="HUMAN_PROCESSING"),
    ])
    ownership = TicketOwnership(first_reply_minutes=30, resolution_minutes=30)
    assert sla_snapshot(ticket, ownership, start + timedelta(minutes=60)) == {
        "first_minutes": 20, "first_done": True, "resolution_minutes": 30, "late": False,
    }
    assert sla_snapshot(ticket, ownership, start + timedelta(minutes=61))["late"]


def test_default_entrypoint_and_audit_pages(pilot):
    from app.main import app as entry
    from app.portal_models import PortalAudit

    assert entry is app
    factory, password = pilot
    with factory.begin() as db:
        db.add_all(PortalAudit(actor="manager", event="LOGIN", subject=f"sample-{i}") for i in range(105))
    manager = sign_in("manager", password)
    page = manager.get("/admin/operations")
    assert f"<title>{entry.title}</title>" in page.text
    assert "最近 100 条审计记录" in page.text and "?audit_page=2" in page.text
    assert 'href="/tickets?queue=handoff"' in page.text
    assert 'href="/tickets?status=CLOSED"' in page.text
    assert "sample-104" in page.text and "sample-90" not in page.text
    assert "sample-90" in manager.get("/admin/operations?audit_page=2").text
    assert "第 10 / 10 页" in manager.get("/admin/operations?audit_page=99").text
    assert manager.get("/admin/operations?audit_page=0").status_code == 422
    user = sign_in("peer-user", password)
    assert user.get("/admin/operations").status_code == 403
    assert "产品提问" in user.get("/knowledge").text
