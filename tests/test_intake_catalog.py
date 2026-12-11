import pytest
from pydantic import ValidationError

from app.intake_catalog import IntakeCatalog, load_intake_catalog


@pytest.mark.parametrize(
    ("user_id", "department_id", "archive_id"),
    [
        ("user-dev", "dept-dev", "asset-chat-api"),
        ("user-ops", "dept-ops", "asset-prod-gateway"),
    ],
)
def test_known_demo_ip_resolves_department_and_lists_archives(user_id, department_id, archive_id):
    catalog = load_intake_catalog()
    user = catalog.get_user(user_id)

    resolved = catalog.resolve_department(user_id, source_ip=str(user.demo_ip))

    assert resolved == department_id
    assert [archive.id for archive in catalog.allowed_archives(user_id, resolved)] == [archive_id]


def test_unknown_demo_ip_requires_allowed_department_selection():
    catalog = load_intake_catalog()
    user = catalog.get_user("user-unknown")

    assert catalog.resolve_department(user.id, source_ip=str(user.demo_ip)) is None
    assert catalog.allowed_archives(user.id, None) == ()
    assert [department.id for department in catalog.department_options(user.id)] == ["dept-dev", "dept-ops"]

    for department_id, archive_id in (("dept-dev", "asset-chat-api"), ("dept-ops", "asset-prod-gateway")):
        resolved = catalog.resolve_department(
            user.id, source_ip=str(user.demo_ip), manual_department_id=department_id
        )
        assert resolved == department_id
        assert [archive.id for archive in catalog.allowed_archives(user.id, resolved)] == [archive_id]


def test_archive_filter_requires_user_membership_within_department():
    data = load_intake_catalog().model_dump(mode="json")
    data["archives"].append({"id": "asset-private", "name": "仅内部使用", "department_id": "dept-dev"})
    catalog = IntakeCatalog.model_validate(data)

    assert [archive.id for archive in catalog.allowed_archives("user-dev", "dept-dev")] == ["asset-chat-api"]
    with pytest.raises(ValueError, match="不可访问此部门"):
        catalog.allowed_archives("user-dev", "dept-ops")


def test_ip_match_does_not_grant_department_membership():
    catalog = load_intake_catalog()

    assert catalog.resolve_department("user-dev", source_ip="198.51.100.20") is None
    with pytest.raises(ValueError, match="不可选择此部门"):
        catalog.resolve_department("user-dev", source_ip="198.51.100.20", manual_department_id="dept-ops")
    with pytest.raises(ValueError, match="与识别的部门不一致"):
        catalog.resolve_department("user-unknown", source_ip="192.0.2.10", manual_department_id="dept-ops")


@pytest.mark.parametrize("source_ip", [None, "127.0.0.1", "::1", "not-an-ip"])
def test_unavailable_ip_can_use_manual_department(source_ip):
    catalog = load_intake_catalog()

    assert catalog.resolve_department("user-dev", source_ip=source_ip) is None
    assert catalog.resolve_department("user-dev", source_ip=source_ip, manual_department_id="dept-dev") == "dept-dev"


def test_overlapping_ip_ranges_use_the_most_specific_match():
    data = load_intake_catalog().model_dump(mode="json")
    data["network_mappings"].append({"network": "192.0.2.0/28", "department_id": "dept-ops"})
    catalog = IntakeCatalog.model_validate(data)

    assert catalog.resolve_department("user-unknown", source_ip="192.0.2.10") == "dept-ops"
    assert catalog.resolve_department("user-unknown", source_ip="192.0.2.20") == "dept-dev"


def test_catalog_rejects_missing_archive_reference():
    data = load_intake_catalog().model_dump(mode="json")
    data["users"][0]["archive_ids"].append("asset-missing")

    with pytest.raises(ValidationError, match="引用了不存在的基础档案"):
        IntakeCatalog.model_validate(data)


def test_catalog_rejects_ambiguous_issue_error_code():
    data = load_intake_catalog().model_dump(mode="json")
    data["issue_types"][0]["error_codes"].append("429")

    with pytest.raises(ValidationError, match="错误码必须非空且不得重复"):
        IntakeCatalog.model_validate(data)
