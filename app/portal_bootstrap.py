import argparse
import json
import sys
from pathlib import Path

from sqlalchemy import select

from app.intake_store import IntakeDepartmentRow, IntakeIssueTypeRow
from app.portal_admin import configure_account, create_department
from app.portal_db import SessionLocal, validate_database
from app.models import utcnow
from app.portal_auth import PASSWORDS, revoke
from app.portal_models import PortalAccount, Product, PublicArticle
from app.config import PROJECT_ROOT
from app.portal_db import engine

LOCAL_ACCOUNTS = {"user": "employee", "support": "support", "support2": "support2", "admin": "admin"}
ACCOUNTS = {f"pilot-{name}": role for name, role in LOCAL_ACCOUNTS.items()}


def seed_manuals(db, author):
    rows = json.loads((PROJECT_ROOT / "knowledge" / "portal_products.json").read_text(encoding="utf-8"))
    for data in rows:
        versions = db.scalars(select(PublicArticle).where(
            PublicArticle.product_id == data["product_id"], PublicArticle.source == data["source"],
        )).all()
        if any(article.version == data["version"] for article in versions):
            continue
        previous = max(versions, key=lambda article: article.id, default=None)
        status = "PUBLISHED"
        if previous is not None:
            if previous.status != "PUBLISHED":
                status = previous.status
            else:
                previous.status = "WITHDRAWN"
        db.add(PublicArticle(**data, status=status, author=author,
                             published_at=utcnow() if status == "PUBLISHED" else None))


def provision(*, reissue_unclaimed=False, local_demo=False):
    validate_database()
    if local_demo and (engine.dialect.name != "sqlite" or Path(engine.url.database).resolve()
                       != (PROJECT_ROOT / "data" / "enterprise.db").resolve()):
        raise SystemExit("简易验收账号仅可初始化到本机默认数据库")
    issued = {}
    accounts = LOCAL_ACCOUNTS if local_demo else ACCOUNTS
    with SessionLocal.begin() as db:
        for code, name in (("xueban", "校园事务助手"), ("graph", "职业成长导航")):
            if not db.get(Product, code):
                db.add(Product(id=code, name=name))
        if not db.get(IntakeDepartmentRow, "pilot"):
            create_department(db, "bootstrap", "pilot", "试点部门", "企业业务系统")
        if db.scalar(select(IntakeIssueTypeRow.id).limit(1)) is None:
            db.add_all([
                IntakeIssueTypeRow(id="service", name="服务不可用", error_codes=["500", "502", "503", "504"]),
                IntakeIssueTypeRow(id="access", name="访问与账号", error_codes=["401", "403"]),
                IntakeIssueTypeRow(id="usage", name="操作与额度", error_codes=["429"]),
            ])
        for username, role in accounts.items():
            account = db.get(PortalAccount, username)
            if account is None or (reissue_unclaimed and account.must_change and account.active):
                issued[username] = configure_account(
                    db, username, "pilot", role, actor="bootstrap", action="create" if account is None else "reset",
                )
            if local_demo:
                account = db.get(PortalAccount, username)
                if account.must_change or not account.active or account.role != role or username in issued:
                    account.password_hash = PASSWORDS.hash("123456")
                    account.role = role
                    account.must_change = False
                    account.active = True
                    revoke(db, username)
        seed_manuals(db, "admin" if local_demo else "pilot-admin")
    return issued


def main():
    parser = argparse.ArgumentParser(description="初始化四个试点账号及虚拟手册")
    parser.add_argument("--local-demo", action="store_true", help="在本机默认数据库初始化简易验收账号")
    parser.add_argument("--reissue-unclaimed", action="store_true", help="为尚未完成首次改密的试点账号重新签发临时密码")
    args = parser.parse_args()
    if not args.local_demo and not sys.stdout.isatty():
        raise SystemExit("请在交互式终端运行，临时密码只显示一次")
    issued = provision(reissue_unclaimed=args.reissue_unclaimed, local_demo=args.local_demo)
    if args.local_demo:
        print("本机验收账号和两款产品手册就绪")
        return
    for username, secret in issued.items():
        print(f"{username}  {secret}")
    if not issued:
        print("四个试点账号已存在。请通过账号管理重置需要恢复的密码。")


if __name__ == "__main__":
    main()
