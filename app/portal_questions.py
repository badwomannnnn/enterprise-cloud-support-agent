from sqlalchemy import select

from app.portal_auth import audit, fail
from app.portal_models import Product, ProductQuestion
from app.security import redact_sensitive_data


def question_query(account):
    query = select(ProductQuestion)
    if account.role == "employee":
        return query.where(ProductQuestion.owner == account.username)
    if account.role == "support":
        return query.where(ProductQuestion.department_id == account.department_id,
                           ProductQuestion.status.in_(("REVIEW", "ESCALATED")))
    fail(403, "当前账号无法查看提问记录")


def get_question(db, account, number, *, lock=False):
    query = question_query(account).where(ProductQuestion.id == number)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    question = db.scalar(query)
    if question is None:
        fail(404, "问题不存在")
    return question


def product_or_fail(db, product_id):
    product = db.get(Product, product_id) if product_id else None
    if not product:
        fail(422, "请选择问题来源产品")
    return product


def clean_message(raw, limit=8000):
    text = redact_sensitive_data(raw.strip())[0] if isinstance(raw, str) else ""
    if not 1 <= len(text) <= limit:
        fail(422, f"请输入 1 至 {limit} 字的内容")
    return text


def add_message(question, author, kind, text, **data):
    question.messages = [*question.messages, {"kind": kind, "author": author, "text": text, **data}]


def change_question(db, account, number, action, raw):
    question = get_question(db, account, number, lock=True)
    if account.role == "employee":
        allowed = {
            "review": {"ANSWERED"},
            "resolved": {"ANSWERED", "REVIEW"},
            "supplement": {"REVIEW"},
        }
    else:
        allowed = {"reply": {"REVIEW"}}
    if question.status not in allowed.get(action, set()):
        fail(409, "当前问题无法执行该操作")
    if action == "review":
        question.status = "REVIEW"
    elif action == "resolved":
        question.status = "RESOLVED"
    else:
        add_message(question, account.username, "用户补充" if action == "supplement" else "一级公开回复",
                    clean_message(raw))
    audit(db, account.username, f"QUESTION_{action.upper()}", number)
    db.commit()
