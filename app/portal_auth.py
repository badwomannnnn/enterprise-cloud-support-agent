import hashlib
import hmac
import os
import re
from datetime import timedelta, timezone
from secrets import token_urlsafe

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import HTTPException, Request
from sqlalchemy import delete, select

from app.models import utcnow
from app.portal_models import PortalAccount, PortalAudit, PortalSession

PASSWORDS = PasswordHasher()
DUMMY_HASH = PASSWORDS.hash(token_urlsafe(24))
ROLES = {"employee", "support", "support2", "admin"}
HTTPS = os.getenv("PORTAL_HTTPS", "1") == "1"
SESSION_COOKIE = "__Host-cloudpilot" if HTTPS else "cloudpilot-dev"
LOGIN_COOKIE = "__Host-cloudpilot-login" if HTTPS else "cloudpilot-login-dev"


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def fail(code, detail):
    raise HTTPException(code, detail)


def audit(db, actor, event, subject):
    db.add(PortalAudit(actor=actor, event=event, subject=str(subject)))


def password_hash(value):
    if not 15 <= len(value) <= 128:
        fail(422, "密码长度须为 15 至 128 字符")
    return PASSWORDS.hash(value)


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def issue_session(db, account, response):
    token = token_urlsafe(32)
    db.add(PortalSession(
        token_hash=token_digest(token), username=account.username,
        expires_at=utcnow() + timedelta(hours=8),
    ))
    response.set_cookie(
        SESSION_COOKIE, token, secure=HTTPS, httponly=True, samesite="strict", max_age=28800,
    )


def revoke(db, username):
    db.execute(delete(PortalSession).where(PortalSession.username == username))


def authenticate(db, username, password):
    username = username.strip().lower()
    valid_name = re.fullmatch(r"[a-z0-9][a-z0-9_.-]{2,63}", username)
    account = db.scalar(
        select(PortalAccount).where(PortalAccount.username == username).with_for_update()
    ) if valid_name else None
    now = utcnow()
    if account and account.locked_until and utc(account.locked_until) > now:
        fail(429, "登录尝试过多，请稍后再试")
    try:
        valid_password = len(password) <= 128 and PASSWORDS.verify(
            account.password_hash if account else DUMMY_HASH, password,
        )
    except VerificationError:
        valid_password = False
    if not account or not account.active or not valid_password:
        if account and account.active:
            account.failed_logins += 1
            if account.failed_logins >= 5:
                account.locked_until = now + timedelta(minutes=15)
                account.failed_logins = 0
        audit(db, account.username if account else "anonymous", "LOGIN_FAILED", "session")
        db.commit()
        fail(401, "账号或密码错误")
    account.failed_logins = 0
    account.locked_until = None
    audit(db, account.username, "LOGIN", "session")
    return account


def csrf_token(request: Request):
    token = request.cookies.get(SESSION_COOKIE, "")
    return hmac.new(token.encode(), b"cloudpilot-form-v1", hashlib.sha256).hexdigest()


def check_form(request, submitted, *, login=False):
    expected = request.cookies.get(LOGIN_COOKIE, "") if login else csrf_token(request)
    if not expected or not isinstance(submitted, str) or not hmac.compare_digest(
        submitted.encode(), expected.encode(),
    ):
        fail(403, "表单已失效，请刷新后重试")


def current_account(request, db, *, role=None, allow_temporary=False):
    token = request.cookies.get(SESSION_COOKIE, "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        fail(401, "请登录")
    session = db.get(PortalSession, token_digest(token))
    if session is None or utc(session.expires_at) <= utcnow():
        fail(401, "登录已过期")
    account = db.get(PortalAccount, session.username)
    if not account or not account.active:
        fail(401, "请重新登录")
    if account.must_change and not allow_temporary:
        fail(403, "首次登录须先修改密码")
    if role and account.role != role:
        fail(403, "当前账号没有该操作权限")
    return account
