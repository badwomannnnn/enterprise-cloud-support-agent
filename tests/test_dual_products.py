from types import SimpleNamespace

from sqlalchemy import func, select

from app import portal_knowledge
from app.llm import LLMResult
from app.models import Ticket
from app.portal_bootstrap import seed_manuals
from app.portal_models import PublicArticle
from test_enterprise_portal import action, field, pilot, post, report_data, sign_in


def test_two_products_and_escalation(pilot, monkeypatch):
    factory, password = pilot
    with factory.begin() as db:
        seed_manuals(db, "manager")
    monkeypatch.setenv("PORTAL_KIMI_DAILY_CALLS", "2")
    monkeypatch.setattr(portal_knowledge, "get_settings", lambda: SimpleNamespace(
        kimi_api_key="test", kimi_base_url="https://api.moonshot.cn/v1",
    ))
    calls = []

    class Model:
        def __init__(self, settings):
            pass

        def generate_answer(self, **kwargs):
            calls.append(kwargs)
            return LLMResult(text="验收回答", provider="kimi", usage={"total_tokens": 80})

    monkeypatch.setattr(portal_knowledge, "KimiLLMClient", Model)

    user = sign_in("peer-user", password)
    first = sign_in("first-line", password)
    other_first = sign_in("other-first-line", password)
    second = sign_in("engineer", password)
    outsider = sign_in("other-eng", password)

    def ask(product, question):
        page = user.get("/knowledge")
        result = user.post("/knowledge", data={
            "csrf": field(page, "csrf"), "request_key": field(page, "request_key"),
            "action": "product_ask", "product_id": product, "question": question,
        })
        assert result.status_code == 303
        return result.headers["location"]

    private = "我提交的请假申请到哪儿看处理进度？ 内部备注 QA-PRIVATE-764"
    url = ask("xueban", private)
    assert "校园事务助手虚拟产品手册 · 02" in user.get(url).text
    graph = ask("graph", "我收藏了一个岗位，怎么把它设成目标，再看还缺哪些能力？")
    assert "职业成长导航虚拟产品手册" in user.get(graph).text
    assert "80 Token" in user.get(graph).text
    assert len(calls) == 2 and all("QA-PRIVATE-764" not in str(call) for call in calls)
    assert all("职业成长导航" in c.source for c in calls[1]["citations"])
    assert all("校园事务助手" in c.source for c in calls[0]["citations"])
    unknown = ask("graph", "火星如何购买传送门？")
    assert "需要工作人员核实" in user.get(unknown).text
    assert len(calls) == 2
    assert first.get(url).status_code == 404
    assert post(user, url, action="review").status_code == 303
    assert other_first.get(url).status_code == 404
    assert "待一级核实" in first.get("/questions").text
    assert post(first, url, action="reply", message="请核对申请时间").status_code == 303
    assert post(user, url, action="supplement", message="今天九点").status_code == 303

    data = report_data(first, "复现：提交后没有处理进度")
    number = url.rsplit("/", 1)[1]
    data["question_id"] = number
    result = first.post("/report", data=data)
    assert result.status_code == 303
    ticket = result.headers["location"]
    assert first.post("/report", data=data).headers["location"] == ticket
    assert first.get(ticket).status_code == 200
    csrf = field(first.get("/report"), "csrf")
    assert first.post(ticket, data={"csrf": csrf, "version": 1, "action": "ASSIGN"}).status_code == 403
    assert outsider.get(ticket).status_code == 404
    assert ticket in second.get("/tickets?queue=queue&product=xueban&priority=P1&status=NEW").text
    assert action(second, ticket, "ASSIGN").status_code == 303
    assert "今天九点" in second.get(ticket).text
    assert action(second, ticket, "INTERNAL_NOTE", "二级内部备注").status_code == 303
    assert "二级内部备注" not in user.get(url).text
    assert action(second, ticket, "RESOLVE", "审批入口已恢复").status_code == 303
    assert "审批入口已恢复" in user.get(url).text
    done = user.post(ticket, data={
        "csrf": field(user.get(url), "csrf"), "version": field(user.get(url), "version"),
        "action": "CLOSE", "return_question": "1",
    })
    assert done.headers["location"] == url
    assert "已关闭" in user.get(url).text
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(Ticket)) == 1


def test_expanded_manuals_and_version_upgrade(pilot):
    factory, _ = pilot
    with factory.begin() as db:
        old = PublicArticle(product_id="xueban", question="如何查看请假申请的处理进度",
                            source="校园事务助手虚拟产品手册 · 02", excerpt="旧内容", author="manager",
                            version="虚拟手册 v1.0", status="PUBLISHED")
        db.add(old)
        db.flush()
        seed_manuals(db, "manager")
        db.flush()
        seed_manuals(db, "manager")
        assert old.status == "WITHDRAWN"
        published = db.scalars(select(PublicArticle).where(PublicArticle.status == "PUBLISHED")).all()
        assert sum(row.product_id == "xueban" for row in published) == 63
        assert sum(row.product_id == "graph" for row in published) == 40

        cases = [
            ("xueban", "我需要给辅导员请个假，从哪个页面进去？", "03"),
            ("xueban", "老师建议改期，我在哪里接受新时间？", "15"),
            ("xueban", "辅导员查宿舍时如何处理已经批准的假？", "29"),
            ("xueban", "学生的谈话已存档，还能不能做回访？", "52"),
            ("xueban", "怎么核对发布前的谈心规则范围？", "60"),
            ("graph", "老师要比较专业的岗位需求趋势，在哪儿能看？", "11"),
            ("graph", "批量导入成绩说未找到学生课程怎么办？", "25"),
            ("graph", "怎样给选中的学生批量改可用截止日期？", "23"),
            ("graph", "学校要续约，在哪里看历史服务期限？", "27"),
        ]
        for product, query, chapter in cases:
            answer = portal_knowledge.retrieve_product_answer(db, product, query)
            assert answer and answer["citations"][0]["source"].endswith(f" · {chapter}"), (query, answer)
        assert portal_knowledge.retrieve_product_answer(db, "graph", "怎么办理请假？") is None
        assert portal_knowledge.retrieve_product_answer(db, "graph", "火星如何购买传送门？") is None


def test_portal_sends_manual_context_and_has_offline_fallback(pilot, monkeypatch):
    import httpx
    from app.config import Settings

    factory, _ = pilot
    monkeypatch.setenv("PORTAL_KIMI_DAILY_CALLS", "1")
    monkeypatch.setattr(portal_knowledge, "get_settings", lambda: Settings(
        kimi_api_key="test", kimi_base_url="https://api.moonshot.cn/v1",
    ))
    payloads = []

    def fake_post(url, **kwargs):
        payloads.append(kwargs["json"])
        return httpx.Response(200, request=httpx.Request("POST", url),
                              json={"choices": [{"message": {"content": "请查看服务记录"}}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    with factory() as db:
        seed_manuals(db, "manager")
        db.commit()
        question = "我提交的请假申请到哪儿看处理进度？ PRIVATE-LOCAL-ANSWER"
        first = portal_knowledge.retrieve_product_answer(db, "xueban", question)
        again = portal_knowledge.retrieve_product_answer(db, "xueban", question)
    assert first["provider"] == "Kimi" and again["provider"] == "公开知识库"
    assert first["citations"] == again["citations"]
    assert len(payloads) == 1
    assert "虚拟手册" in payloads[0]["messages"][0]["content"]
    assert "校园事务助手" in str(payloads)
    assert "职业成长导航" not in str(payloads) and "PRIVATE-LOCAL-ANSWER" not in str(payloads)
