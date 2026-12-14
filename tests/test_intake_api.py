from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker

import app.legacy_api as main
import app.intake_reports as reports
from app.database import get_db
from app.intake_store import seed_intake_catalog
from app.models import Base


@pytest.fixture
def intake_client(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'intake.db').as_posix()}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)
    with factory() as db:
        seed_intake_catalog(db)

    def override_db():
        with factory() as db:
            yield db

    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setitem(main.app.dependency_overrides, get_db, override_db)
    with TestClient(main.app) as client:
        yield client, factory
    engine.dispose()


def report_payload(**changes):
    return {
        "request_key": "test-intake-001",
        "user_id": "user-dev",
        "archive_id": "asset-chat-api",
        "severity": "MEDIUM",
        "occurred_at": "2026-11-11T15:30:00+08:00",
        "description": "部分请求返回 429，联系邮箱 demo@example.test",
        **changes,
    }


def test_intake_options_resolve_department_and_filter_archives(intake_client):
    client, _ = intake_client
    path = "/api/v1/intake/options"
    directory = client.get(path).json()
    assert {user["user_id"] for user in directory["users"]} == {"user-dev", "user-ops", "user-unknown"}

    dev = client.get(path, params={"user_id": "user-dev"}).json()
    assert (dev["department_id"], dev["department_source"], dev["demo_ip"]) == ("dept-dev", "AUTO", "192.0.2.10")
    assert [row["id"] for row in dev["archives"]] == ["asset-chat-api"]

    unknown = client.get(path, params={"user_id": "user-unknown"}).json()
    assert (unknown["department_id"], unknown["department_source"], unknown["archives"]) == (None, "UNRESOLVED", [])
    manual = client.get(path, params={"user_id": "user-unknown", "department_id": "dept-ops"}).json()
    assert (manual["department_id"], manual["department_source"]) == ("dept-ops", "MANUAL")
    assert [row["id"] for row in manual["archives"]] == ["asset-prod-gateway"]
    assert client.get(path, params={"user_id": "user-dev", "department_id": "dept-ops"}).status_code == 422
    assert client.get(path, params={"user_id": "missing"}).status_code == 404


def test_replay_conflict_and_persisted_count(intake_client):
    client, factory = intake_client
    path = "/api/v1/reports"
    payload = report_payload()
    created = client.post(path, json=payload)
    assert created.status_code == 201
    saved = created.json()
    assert saved["archive_status"] == "PENDING"
    assert saved["occurred_at"] == "2026-11-11T07:30:00Z"
    assert saved["demo_ip"] == "192.0.2.10"
    assert "demo@example.test" not in saved["description"]
    assert "***@***.***" in saved["description"]

    replay = client.post(path, json={**payload, "occurred_at": "2026-11-11T07:30:00Z"})
    assert replay.status_code == 200
    assert replay.json() == saved
    assert client.post(path, json={**payload, "severity": "HIGH"}).status_code == 409
    listed = client.get(path, params={"user_id": payload["user_id"], "request_key": payload["request_key"]})
    assert listed.json() == {"total": 1, "items": [saved]}
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(reports.IntakeReport)) == 1


def test_reports_validate_choices_and_accept_manual_department(intake_client):
    client, _ = intake_client
    path = "/api/v1/reports"
    assert client.post(path, json=report_payload(archive_id="asset-prod-gateway")).status_code == 422
    assert client.post(path, json=report_payload(user_id="user-unknown")).status_code == 422
    assert client.post(path, json=report_payload(occurred_at="2026-11-11T15:30:00")).status_code == 422
    assert client.post(path, json=report_payload(issue_type_id="missing")).status_code == 422
    created = client.post(path, json=report_payload(
        user_id="user-unknown", department_id="dept-ops", archive_id="asset-prod-gateway", issue_type_id="issue-503",
    ))
    assert created.status_code == 201
    assert created.json()["archive_status"] == "CLASSIFIED"
    assert created.json()["department_id"] == "dept-ops"
    # Keys belong to a user, not the entire directory.
    assert client.post(path, json=report_payload()).status_code == 201


def test_two_overlapping_requests_create_one_record(intake_client, monkeypatch):
    client, factory = intake_client
    original = reports._existing_report
    after_lookup = Barrier(2)

    def simultaneous_lookup(db, payload):
        found = original(db, payload)
        if found is None:
            after_lookup.wait(timeout=5)
        return found

    monkeypatch.setattr(reports, "_existing_report", simultaneous_lookup)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(
            lambda _: client.post("/api/v1/reports", json=report_payload()),
            range(2),
        ))
    assert sorted(response.status_code for response in responses) == [200, 201]
    assert len({response.json()["report_id"] for response in responses}) == 1
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(reports.IntakeReport)) == 1


def test_department_and_user_imports_link_independent_records(intake_client):
    client, _ = intake_client
    path = "/api/v1/intake"
    assert client.post(f"{path}/sync/departments").json()["source_system"] == "demo-org"
    assert client.post(f"{path}/sync/users").json()["source_system"] == "demo-directory"
    organization = {"departments": [{"id": "dept-qa", "name": "质量部"}]}
    person = {"users": [{
        "id": "user-qa", "name": "质量演示用户", "account_id": "demo-account",
        "demo_ip": "203.0.113.50", "department_ids": ["dept-qa"], "archive_ids": [],
    }]}
    assert client.post(f"{path}/sync/users", json=person).status_code == 422
    assert client.post(f"{path}/sync/departments", json=organization).json()["created"] == 1
    assert client.post(f"{path}/sync/users", json=person).json()["created"] == 1
    assert client.post(f"{path}/sync/users", json=person).json()["unchanged"] == 1
    options = client.get(f"{path}/options", params={"user_id": "user-qa", "department_id": "dept-qa"}).json()
    assert options["department_id"] == "dept-qa" and options["archives"] == []
    assert client.post("/api/v1/reports", json=report_payload(user_id="user-qa", department_id="dept-qa")).status_code == 422
    catalog = client.get(f"{path}/catalog").json()
    assert any(user["id"] == "user-qa" for user in catalog["users"])
