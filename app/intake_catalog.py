from __future__ import annotations

from ipaddress import IPv6Address, ip_address
from pathlib import Path

from pydantic import BaseModel, ConfigDict, IPvAnyAddress, IPvAnyNetwork, model_validator


DEMO_CATALOG_PATH = Path(__file__).resolve().parents[1] / "data" / "demo_intake.json"


class CatalogEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Department(CatalogEntry):
    id: str
    name: str


class NetworkMapping(CatalogEntry):
    network: IPvAnyNetwork
    department_id: str


class DemoUser(CatalogEntry):
    id: str
    name: str
    account_id: str
    demo_ip: IPvAnyAddress
    department_ids: tuple[str, ...]
    archive_ids: tuple[str, ...]


class BaseArchive(CatalogEntry):
    id: str
    name: str
    department_id: str


class IssueType(CatalogEntry):
    id: str
    name: str
    error_codes: tuple[str, ...]


class IntakeCatalog(CatalogEntry):
    departments: tuple[Department, ...]
    network_mappings: tuple[NetworkMapping, ...]
    users: tuple[DemoUser, ...]
    archives: tuple[BaseArchive, ...]
    issue_types: tuple[IssueType, ...]

    @model_validator(mode="after")
    def validate_references(self) -> IntakeCatalog:
        for name in ("departments", "users", "archives", "issue_types"):
            entries = getattr(self, name)
            ids = [entry.id for entry in entries]
            if not entries or any(not entry.id or not entry.name for entry in entries):
                raise ValueError(f"{name} 必须包含有编号和名称的档案")
            if len(ids) != len(set(ids)):
                raise ValueError(f"{name} 存在重复编号")

        department_ids = {department.id for department in self.departments}
        archive_departments = {archive.id: archive.department_id for archive in self.archives}
        if not set(archive_departments.values()).issubset(department_ids):
            raise ValueError("基础档案引用了不存在的部门")

        networks = [mapping.network for mapping in self.network_mappings]
        if len(networks) != len(set(networks)):
            raise ValueError("网段映射存在重复网段")
        if any(mapping.department_id not in department_ids for mapping in self.network_mappings):
            raise ValueError("网段映射引用了不存在的部门")

        for user in self.users:
            allowed_departments = set(user.department_ids)
            allowed_archives = set(user.archive_ids)
            if not user.account_id or not allowed_departments or not allowed_departments.issubset(department_ids):
                raise ValueError(f"用户 {user.id} 的账户或部门配置无效")
            if not allowed_archives.issubset(archive_departments):
                raise ValueError(f"用户 {user.id} 引用了不存在的基础档案")
            if not {archive_departments[archive_id] for archive_id in allowed_archives}.issubset(allowed_departments):
                raise ValueError(f"用户 {user.id} 的基础档案与允许部门不一致")

        codes = [code for issue_type in self.issue_types for code in issue_type.error_codes]
        if any(not code for code in codes) or len(codes) != len(set(codes)):
            raise ValueError("问题分类的错误码必须非空且不得重复")
        return self

    def get_user(self, user_id: str) -> DemoUser:
        for user in self.users:
            if user.id == user_id:
                return user
        raise ValueError(f"未知演示用户：{user_id}")

    def department_options(self, user_id: str) -> tuple[Department, ...]:
        user = self.get_user(user_id)
        return tuple(department for department in self.departments if department.id in user.department_ids)

    def resolve_department(
        self,
        user_id: str,
        *,
        source_ip: str | None,
        manual_department_id: str | None = None,
    ) -> str | None:
        """Resolve a department from a trusted source IP or an allowed fallback choice."""
        user = self.get_user(user_id)
        if manual_department_id is not None and manual_department_id not in user.department_ids:
            raise ValueError("该用户不可选择此部门")

        detected_department = self._department_for_ip(source_ip)
        if detected_department in user.department_ids:
            if manual_department_id is not None and manual_department_id != detected_department:
                raise ValueError("所选部门与识别的部门不一致")
            return detected_department
        return manual_department_id

    def allowed_archives(self, user_id: str, department_id: str | None) -> tuple[BaseArchive, ...]:
        user = self.get_user(user_id)
        if department_id is None:
            return ()
        if department_id not in user.department_ids:
            raise ValueError("该用户不可访问此部门的基础档案")
        return tuple(
            archive
            for archive in self.archives
            if archive.department_id == department_id and archive.id in user.archive_ids
        )

    def _department_for_ip(self, source_ip: str | None) -> str | None:
        if not source_ip:
            return None
        try:
            address = ip_address(source_ip)
        except ValueError:
            return None
        if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address.is_loopback or address.is_unspecified or address.is_link_local or address.is_multicast:
            return None

        match = max(
            (mapping for mapping in self.network_mappings if address in mapping.network),
            key=lambda mapping: mapping.network.prefixlen,
            default=None,
        )
        return match.department_id if match else None


def load_intake_catalog(path: Path = DEMO_CATALOG_PATH) -> IntakeCatalog:
    return IntakeCatalog.model_validate_json(path.read_text(encoding="utf-8"))
