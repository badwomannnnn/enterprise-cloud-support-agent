from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from streamlit.testing.v1 import AppTest

from app import legacy_api as main
from app.database import get_db
from app.intake_store import seed_intake_catalog
from app.models import Base


APP_PATH = Path(__file__).resolve().parents[1] / "ui" / "streamlit_app.py"


@pytest.fixture
def intake_ui(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    with factory() as db:
        seed_intake_catalog(db)

    def override_db():
        with factory() as db:
            yield db

    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setitem(main.app.dependency_overrides, get_db, override_db)
    try:
        with TestClient(main.app) as client:
            def relay(method, url, *, params=None, json=None, **kwargs):
                return client.request(method, httpx.URL(url).path, params=params, json=json)

            monkeypatch.setattr(httpx, "request", relay)
            monkeypatch.setattr(httpx, "get", lambda url, **kwargs: relay("GET", url, **kwargs))
            yield client
    finally:
        engine.dispose()


def open_intake():
    app = AppTest.from_file(str(APP_PATH), default_timeout=15)
    app.session_state["support_workspace"] = "问题上报"
    app.run()
    assert not app.exception
    return app


def select_user(app, user_id):
    app.selectbox(key="intake_user").select(user_id).run()
    assert not app.exception
    assert not app.error


def select_department(app, department_id):
    app.selectbox(key="intake_manual_department").select(department_id).run()
    assert not app.exception
    assert not app.error


def by_label(elements, label):
    return next(item for item in elements if item.label == label)


def test_switching_department_or_user_clears_unsubmitted_choices(intake_ui):
    app = open_intake()
    select_user(app, "user-dev")
    assert by_label(app.metric, "部门来源").value == "自动识别"
    assert by_label(app.selectbox, "基础档案").options == ["对话 API"]

    select_user(app, "user-unknown")
    assert by_label(app.metric, "部门来源").value == "待补选"
    assert all(item.label != "基础档案" for item in app.selectbox)
    assert all(item.label != "提交问题" for item in app.button)

    select_department(app, "dept-ops")
    assert by_label(app.metric, "部门来源").value == "手动补选"
    archive = by_label(app.selectbox, "基础档案")
    assert archive.options == ["生产网关"]
    assert archive.value is None
    archive.select("asset-prod-gateway")
    by_label(app.button, "提交问题").click().run()
    assert not app.exception
    assert by_label(app.selectbox, "基础档案").value == "asset-prod-gateway"
    assert intake_ui.get("/api/v1/reports").json()["total"] == 0

    select_department(app, "dept-dev")
    assert by_label(app.selectbox, "基础档案").options == ["对话 API"]
    select_department(app, "dept-ops")
    assert by_label(app.selectbox, "基础档案").value is None
    select_user(app, "user-dev")
    select_user(app, "user-unknown")
    assert app.selectbox(key="intake_manual_department").value is None
    assert by_label(app.metric, "部门来源").value == "待补选"


def test_user_with_no_archive_cannot_submit(intake_ui):
    source = "/api/v1/intake/sync"
    assert intake_ui.post(f"{source}/departments", json={
        "departments": [{"id": "dept-qa", "name": "质量部"}],
    }).status_code == 200
    assert intake_ui.post(f"{source}/users", json={"users": [{
        "id": "user-qa", "name": "质量演示用户", "account_id": "demo-account",
        "demo_ip": "203.0.113.50", "department_ids": ["dept-qa"], "archive_ids": [],
    }]}).status_code == 200

    app = open_intake()
    select_user(app, "user-qa")
    select_department(app, "dept-qa")
    assert any("没有可用" in alert.value for alert in app.warning)
    assert all(item.label != "基础档案" for item in app.selectbox)
    assert all(item.label != "提交问题" for item in app.button)


def test_receipt_survives_scope_change_and_exact_replay(intake_ui):
    app = open_intake()
    select_user(app, "user-unknown")
    select_department(app, "dept-ops")
    by_label(app.selectbox, "基础档案").select("asset-prod-gateway")
    by_label(app.text_area, "问题描述").set_value("Day 3 演示 503")
    by_label(app.button, "提交问题").click().run()
    assert not app.exception
    assert not app.error
    rows = intake_ui.get("/api/v1/reports").json()
    assert rows["total"] == 1
    report_id = rows["items"][0]["report_id"]
    assert any(alert.value.startswith("201") and report_id in alert.value for alert in app.success)

    select_department(app, "dept-dev")
    assert all(report_id not in alert.value for alert in app.success)
    select_department(app, "dept-ops")
    assert any(report_id in alert.value for alert in app.success)
    by_label(app.button, "重放同一次提交").click().run()
    assert not app.exception
    assert not app.error
    assert any(alert.value.startswith("200") and report_id in alert.value for alert in app.success)
    assert by_label(app.metric, "当前请求键匹配记录数").value == "1"
    assert intake_ui.get("/api/v1/reports").json() == rows
