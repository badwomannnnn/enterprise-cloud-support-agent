"""Start an isolated local demo using the default SQLite database."""

import os
from pathlib import Path


def main():
    import uvicorn
    from alembic import command
    from alembic.config import Config
    from dotenv import load_dotenv

    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    load_dotenv(root / ".env")
    if os.getenv("PORTAL_DATABASE_URL") or os.getenv("PORTAL_DB_HOST"):
        raise SystemExit("本机演示仅使用默认 SQLite 库。其他数据库请按部署文档启动。")
    os.environ["PORTAL_HTTPS"] = "0"
    from app.portal_bootstrap import provision

    command.upgrade(Config("portal-alembic.ini"), "head")
    provision(local_demo=True)
    uvicorn.run("app.main:app", host="127.0.0.1", port=8020, proxy_headers=False)


if __name__ == "__main__":
    main()
