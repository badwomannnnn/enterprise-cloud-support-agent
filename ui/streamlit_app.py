from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from inspect import signature

import httpx
import streamlit as st


API_BASE = os.getenv("SUPPORT_AGENT_API", "http://127.0.0.1:8000")
BEIJING_TIME = timezone(timedelta(hours=8))
SEVERITY_LABELS = {"LOW": "低", "MEDIUM": "中", "HIGH": "高"}
DEPARTMENT_SOURCE_LABELS = {"AUTO": "自动识别", "MANUAL": "手动补选", "UNRESOLVED": "待补选"}


class IntakeRequestError(Exception):
    pass


def intake_request(method, path, *, params=None, payload=None):
    try:
        response = httpx.request(method, f"{API_BASE}{path}", params=params, json=payload, timeout=10)
    except httpx.RequestError as exc:
        raise IntakeRequestError("无法连接后端。请确认 FastAPI 已启动后，用原请求重试。") from exc
    try:
        data = response.json()
    except ValueError as exc:
        raise IntakeRequestError(f"后端返回无法读取的响应（HTTP {response.status_code}）。") from exc
    if not response.is_success:
        detail = data.get("detail") if isinstance(data, dict) else None
        if isinstance(detail, list):
            detail = "、".join(str(item.get("msg", "")) for item in detail if isinstance(item, dict))
        raise IntakeRequestError(f"HTTP {response.status_code} · {detail or '接口请求失败'}")
    return response.status_code, data


def submit_intake(draft):
    try:
        draft["status"], draft["receipt"] = intake_request(
            "POST", "/api/v1/reports", payload=draft["payload"]
        )
        draft.pop("error", None)
    except IntakeRequestError as exc:
        draft["error"] = str(exc)


def change_intake_scope(scope):
    previous = st.session_state.intake_scope
    if previous != scope:
        drafts = st.session_state.intake_drafts
        draft = drafts.get(previous)
        # Keep the original key and payload for any request already sent.
        if draft is not None and "payload" not in draft:
            del drafts[previous]
        st.session_state.intake_scope = scope


def change_intake_user():
    st.session_state.pop("intake_manual_department", None)
    change_intake_scope(None)


st.set_page_config(page_title="CloudPilot 智能支持", page_icon="🛠️", layout="wide")
st.title("CloudPilot v1 · 云 API 诊断演示")
st.caption("演示系统：服务状态、额度和工单数据均为模拟数据，不代表真实腾讯云状态。")

st.session_state.setdefault("session_id", f"demo-{uuid.uuid4().hex[:8]}")
st.session_state.setdefault("messages", [])
st.session_state.setdefault("intake_drafts", {})
st.session_state.setdefault("intake_scope", None)
st.session_state.setdefault("intake_sync_results", {})

tab_labels = ["用户支持", "问题上报", "工程师工作台", "基础数据", "系统说明"]
lazy_tabs = "on_change" in signature(st.tabs).parameters
user_tab, intake_tab, engineer_tab, data_tab, about_tab = (
    st.tabs(tab_labels, key="support_workspace", on_change="rerun") if lazy_tabs else st.tabs(tab_labels)
)

with user_tab:
    st.subheader("描述问题")
    account_id = st.text_input("演示账户 ID", value="demo-account")
    for message in st.session_state.messages:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
    prompt = st.chat_input("例如：生产环境所有请求都返回 503，刚刚开始")
    if prompt:
        st.session_state.messages.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)
        with st.chat_message("assistant"):
            try:
                response = httpx.post(
                    f"{API_BASE}/api/v1/chat",
                    json={
                        "session_id": st.session_state.session_id,
                        "message": prompt,
                        "account_id": account_id,
                    },
                    timeout=45,
                )
                response.raise_for_status()
                data = response.json()
                st.markdown(data["answer"])
                cols = st.columns(4)
                cols[0].metric("意图", data["intent"])
                cols[1].metric("置信度", f"{data['confidence']:.0%}")
                cols[2].metric("模型", data["model_provider"])
                cols[3].metric("转人工", "是" if data["need_human"] else "否")
                if data["citations"]:
                    with st.expander("查看引用"):
                        for citation in data["citations"]:
                            st.markdown(f"**{citation['title']}**  `{citation['score']:.2f}`")
                            st.caption(citation["excerpt"])
                if data["tool_calls"]:
                    with st.expander("查看工具调用"):
                        st.json(data["tool_calls"])
                if data.get("ticket_id"):
                    st.success(f"已创建工单：{data['ticket_id']}")
                st.session_state.messages.append({"role": "assistant", "content": data["answer"]})
            except Exception as exc:
                st.error(f"无法连接后端：{exc}")

if not lazy_tabs or intake_tab.open:
    with intake_tab:
        st.subheader("登记问题发生记录")
        st.caption("先选演示用户并确认部门，再选基础档案。切换用户或部门会清空尚未提交的表单。")
        try:
            _, intake_users = intake_request("GET", "/api/v1/intake/options")
            user_names = {user["user_id"]: user["name"] for user in intake_users["users"]}
            user_id = st.selectbox(
                "演示用户", list(user_names), index=None, format_func=user_names.get,
                key="intake_user", placeholder="请选择演示用户", on_change=change_intake_user,
            )
            if user_id is None:
                st.info("请选择演示用户，查看部门和基础档案。")
            else:
                _, options = intake_request("GET", "/api/v1/intake/options", params={"user_id": user_id})
                department_names = {entry["id"]: entry["name"] for entry in options["department_options"]}
                department_id = options["department_id"]
                manual_department_id = None
                if department_id is None:
                    if st.session_state.get("intake_manual_department") not in department_names:
                        st.session_state.pop("intake_manual_department", None)
                    manual_department_id = st.selectbox(
                        "使用部门", list(department_names), index=None, format_func=department_names.get,
                        key="intake_manual_department", placeholder="模拟 IP 未匹配，请补选部门",
                        args=(None,), on_change=change_intake_scope,
                    )
                    if manual_department_id is not None:
                        _, options = intake_request(
                            "GET", "/api/v1/intake/options",
                            params={"user_id": user_id, "department_id": manual_department_id},
                        )
                        department_id = options["department_id"]
                    else:
                        st.info("模拟 IP 未匹配到可用部门。补选后即可查看基础档案。")

                with st.container(border=True):
                    account_col, ip_col, department_col, source_col = st.columns(4)
                    account_col.metric("演示账户", options["account_id"])
                    ip_col.metric("模拟 IP", options["demo_ip"])
                    department_col.metric("当前部门", department_names.get(department_id, "未确认"))
                    source_col.metric("部门来源", DEPARTMENT_SOURCE_LABELS[options["department_source"]])

                scope = (user_id, department_id) if department_id is not None else None
                change_intake_scope(scope)

                if scope is not None:
                    archive_names = {entry["id"]: entry["name"] for entry in options["archives"]}
                    issue_names = {entry["id"]: entry["name"] for entry in options["issue_types"]}
                    st.caption(f"当前用户在此部门可选择 {len(archive_names)} 项基础档案。")
                    drafts = st.session_state.intake_drafts
                    if scope not in drafts:
                        drafts[scope] = {
                            "key": uuid.uuid4().hex,
                            "started_at": datetime.now(BEIJING_TIME).replace(second=0, microsecond=0),
                        }
                    draft = drafts[scope]
                    if "payload" in draft:
                        with st.container(border=True):
                            receipt = draft.get("receipt")
                            if receipt:
                                result_label = "201 已保存" if draft["status"] == 201 else "200 已返回原记录"
                                st.success(f"{result_label} · 上报编号 {receipt['report_id']}")
                                st.caption(
                                    f"已登记部门 {department_names.get(receipt['department_id'], receipt['department_id'])}"
                                    f" · 基础档案 {archive_names.get(receipt['archive_id'], receipt['archive_id'])}"
                                )
                            if draft.get("error"):
                                st.error(draft["error"])
                            st.caption(f"请求键 {draft['key']}")
                            retry_col, new_col = st.columns(2)
                            if retry_col.button("重放同一次提交", key=f"intake_retry_{draft['key']}"):
                                submit_intake(draft)
                                st.rerun()
                            if new_col.button("开始新的上报", key=f"intake_new_{draft['key']}"):
                                del drafts[scope]
                                st.rerun()
                            _, matching = intake_request(
                                "GET", "/api/v1/reports", params={"user_id": user_id, "request_key": draft["key"]}
                            )
                            st.metric("当前请求键匹配记录数", matching["total"])
                    elif not archive_names:
                        st.warning("此部门没有可用基础档案，请联系维护人员补录。")
                    else:
                        archive_key = f"intake_archive_{draft['key']}"
                        if st.session_state.get(archive_key) not in archive_names:
                            st.session_state.pop(archive_key, None)
                        with st.form(f"intake_form_{draft['key']}"):
                            archive_id = st.selectbox(
                                "基础档案", list(archive_names), index=None, format_func=archive_names.get,
                                key=archive_key, placeholder="请选择当前部门的基础档案",
                            )
                            issue_type_id = st.selectbox(
                                "问题分类（可选）", [None, *issue_names],
                                format_func=lambda item: issue_names.get(item, "未选择，登记为待分类"),
                            )
                            severity = st.selectbox("严重程度", list(SEVERITY_LABELS), format_func=SEVERITY_LABELS.get)
                            date_col, time_col = st.columns(2)
                            occurred_date = date_col.date_input("发生日期", value=draft["started_at"].date())
                            occurred_time = time_col.time_input("发生时间（北京时间）", value=draft["started_at"].time())
                            description = st.text_area("问题描述", max_chars=8000)
                            submitted = st.form_submit_button("提交问题", type="primary")
                        if submitted:
                            if archive_id is None:
                                st.warning("请先选择基础档案。")
                            elif not description.strip():
                                st.warning("请填写问题描述。")
                            else:
                                draft["payload"] = {
                                    "request_key": draft["key"],
                                    "user_id": user_id,
                                    "department_id": manual_department_id,
                                    "archive_id": archive_id,
                                    "issue_type_id": issue_type_id,
                                    "severity": severity,
                                    "occurred_at": datetime.combine(
                                        occurred_date, occurred_time, tzinfo=BEIJING_TIME
                                    ).isoformat(),
                                    "description": description,
                                }
                                submit_intake(draft)
                                st.rerun()

                st.subheader("该用户最近的上报")
                _, recent = intake_request("GET", "/api/v1/reports", params={"user_id": user_id, "limit": 10})
                if recent["items"]:
                    st.dataframe(
                        [
                            {
                                "上报编号": row["report_id"],
                                "部门": department_names.get(row["department_id"], row["department_id"]),
                                "基础档案编号": row["archive_id"],
                                "发生时间（北京时间）": datetime.fromisoformat(
                                    row["occurred_at"]
                                ).astimezone(BEIJING_TIME).strftime("%Y-%m-%d %H:%M"),
                                "严重程度": SEVERITY_LABELS.get(row["severity"], row["severity"]),
                                "归档状态": "已分类" if row["archive_status"] == "CLASSIFIED" else "待分类",
                                "问题描述": row["description"],
                            }
                            for row in recent["items"]
                        ],
                        hide_index=True,
                    )
                else:
                    st.info("暂无上报记录。")
        except IntakeRequestError as exc:
            st.error(str(exc))

with engineer_tab:
    st.subheader("工单列表")
    if st.button("刷新工单"):
        st.rerun()
    try:
        tickets = httpx.get(f"{API_BASE}/api/v1/tickets", timeout=10).json()
        if not tickets:
            st.info("暂无工单。可在用户支持页触发人工升级。")
        for ticket in tickets:
            with st.expander(f"{ticket['ticket_id']}  {ticket['priority']}  {ticket['status']}  {ticket['title']}"):
                st.write(ticket["description"])
                st.json(
                    {
                        "问题类型": ticket["problem_type"],
                        "错误码": ticket["error_code"],
                        "影响范围": ticket["impact_scope"],
                        "负责人": ticket["assignee"],
                        "候选知识": ticket["knowledge_candidate"],
                    }
                )
                next_status = st.selectbox(
                    "下一状态",
                    ["NEED_INFO", "AI_PROCESSING", "HUMAN_PROCESSING", "RESOLVED", "CLOSED"],
                    key=f"status-{ticket['ticket_id']}",
                )
                assignee = st.text_input("负责人", value=ticket.get("assignee") or "support-l2", key=f"a-{ticket['ticket_id']}")
                solution = st.text_area("处理说明/解决方案", key=f"s-{ticket['ticket_id']}")
                if st.button("更新工单", key=f"u-{ticket['ticket_id']}"):
                    result = httpx.patch(
                        f"{API_BASE}/api/v1/tickets/{ticket['ticket_id']}/status",
                        json={
                            "status": next_status,
                            "actor": "streamlit-engineer",
                            "note": solution,
                            "assignee": assignee,
                            "solution": solution or None,
                        },
                        timeout=10,
                    )
                    if result.is_success:
                        st.success("工单已更新")
                        st.rerun()
                    else:
                        st.error(result.json().get("detail", result.text))
    except Exception as exc:
        st.error(f"读取工单失败：{exc}")

if not lazy_tabs or data_tab.open:
    with data_tab:
        st.subheader("基础数据与演示来源")
        st.caption("部门和用户分别同步，并用编号关联。同步使用本地模拟来源，可重复执行。")
        for column, (resource, label, title) in zip(
            st.columns(2),
            [
                ("departments", "从演示组织系统同步部门", "部门同步"),
                ("users", "从演示人员系统同步用户", "用户同步"),
            ],
        ):
            with column:
                if st.button(label, key=f"sync_intake_{resource}"):
                    try:
                        _, result = intake_request("POST", f"/api/v1/intake/sync/{resource}")
                        st.session_state.intake_sync_results[resource] = result
                    except IntakeRequestError as exc:
                        st.session_state.intake_sync_results.pop(resource, None)
                        st.error(str(exc))
                result = st.session_state.intake_sync_results.get(resource)
                if result:
                    st.success(
                        f"{title}完成 · {result['source_system']} · 新增 {result['created']} · "
                        f"更新 {result['updated']} · 未变更 {result['unchanged']}"
                    )

        try:
            _, catalog = intake_request("GET", "/api/v1/intake/catalog")
            table_specs = {
                "部门": ("departments", {"id": "部门编号", "name": "部门名称"}),
                "用户": ("users", {
                    "id": "用户编号", "name": "用户名称", "account_id": "演示账户", "demo_ip": "模拟 IP",
                    "department_ids": "关联部门编号", "archive_ids": "可选档案编号",
                }),
                "基础档案": ("archives", {"id": "档案编号", "name": "档案名称", "department_id": "部门编号"}),
                "问题分类": ("issue_types", {"id": "分类编号", "name": "问题分类", "error_codes": "错误码"}),
                "部门网段": ("network_mappings", {"network": "模拟网段", "department_id": "部门编号"}),
            }
            table_name = st.selectbox("查看数据表", list(table_specs), key="intake_catalog_table")
            source, columns = table_specs[table_name]
            st.dataframe(
                [{label: row[field] for field, label in columns.items()} for row in catalog[source]],
                hide_index=True,
            )
        except IntakeRequestError as exc:
            st.error(str(exc))

with about_tab:
    st.markdown(
        """
        ### 这套 Demo 展示什么

        - RAG：基于虚拟产品知识库回答并显示来源。
        - 问题上报：按演示用户和部门筛选基础档案，并记录问题发生时间和严重程度。
        - Agent：根据意图和信息完整性选择追问、检索、工具或人工工单。
        - Function Calling：工具由 Python 执行，模型不能伪造查询结果。
        - 可控性：状态机约束工单流转，敏感信息在写入日志前脱敏。
        """
    )

