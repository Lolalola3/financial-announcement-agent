"""Local, read-only Streamlit demonstration for the announcement agent."""

from __future__ import annotations

import json
import os
from typing import Any

try:
    import streamlit as st
except ImportError as exc:  # pragma: no cover - optional extra only
    raise RuntimeError(
        "Streamlit is optional; install with `uv sync --extra ui` before starting the UI"
    ) from exc

from app.ui.client import DEFAULT_API_URL, LocalAPIClient, validate_local_api_url

CATEGORIES = {
    "全部": "",
    "业绩预告": "earnings_forecast",
    "重大合同": "major_contract",
    "分红送转": "dividend_distribution",
    "股权变动": "ownership_change",
}


def _api_url() -> str:
    configured = os.environ.get("ANNOUNCEMENT_AGENT_API_URL", DEFAULT_API_URL)
    return validate_local_api_url(configured)


def _call(method: str, *args: object, **kwargs: object) -> Any:
    try:
        with LocalAPIClient(_api_url()) as client:
            return getattr(client, method)(*args, **kwargs)
    except Exception as exc:  # UI boundary: expose only class, never URL/body/path
        st.error(f"本机 API 调用失败: {type(exc).__name__}")
        return None


def _render_overview() -> None:
    health = _call("health") or {}
    stats = _call("model_stats") or {}
    runs = _call("runs", limit=10) or []
    reviews = _call("reviews", status="open", limit=10) or []
    columns = st.columns(4)
    columns[0].metric("Core doctor", "通过" if health.get("core_ok") else "未通过")
    columns[1].metric("模型调用", stats.get("provider_call_total", 0))
    columns[2].metric("最近运行", len(runs))
    columns[3].metric("待复核", len(reviews))
    st.subheader("最近运行")
    st.dataframe(runs, width="stretch", hide_index=True)
    st.subheader("模型调用审计")
    safe_stats = {
        key: value
        for key, value in stats.items()
        if key not in {"by_model", "by_stage"}
    }
    st.json(safe_stats)


def _render_evidence(detail: dict[str, Any]) -> None:
    evidence = detail.get("evidence") or []
    if not evidence:
        st.info("该分析没有已保留证据。")
        return
    st.dataframe(evidence, width="stretch", hide_index=True)
    page_count = int(detail.get("page_count") or 1)
    page_number = st.number_input("证据页", min_value=1, max_value=page_count, value=1)
    page = _call("page", str(detail["version_id"]), int(page_number))
    if not page:
        return
    st.caption(
        f"第 {page_number}/{page.get('page_count')} 页; "
        f"原生文本可用={page.get('usable')}"
    )
    for block in page.get("blocks") or []:
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        ids = block.get("evidence_ids") or []
        if ids:
            st.markdown(f"**证据 {', '.join(ids)}**")
        st.text(text)


def _render_announcements() -> None:
    left, middle, right = st.columns(3)
    category_label = left.selectbox("类别", tuple(CATEGORIES))
    source = middle.selectbox("来源", ("全部", "cninfo", "szse", "sse"))
    issuer_code = right.text_input("证券代码", max_chars=16)
    query = st.text_input("标题关键词", max_chars=100)
    result = _call(
        "announcements",
        category=CATEGORIES[category_label],
        source="" if source == "全部" else source,
        issuer_code=issuer_code,
        query=query,
        limit=100,
    )
    if not result:
        return
    items = result.get("items") or []
    st.caption(f"共 {result.get('total', 0)} 条; 页面仅展示结构化结果和按页证据。")
    if not items:
        st.info("没有匹配公告。")
        return
    labels = {
        f"{item.get('source')} · {item.get('issuer_code') or '-'} · "
        f"{item.get('title') or item.get('source_announcement_id')}": item["analysis_id"]
        for item in items
    }
    selected = st.selectbox("选择分析结果", tuple(labels))
    detail = _call("announcement", labels[selected])
    if not detail:
        return
    st.subheader(detail.get("title") or "未命名公告")
    st.write(
        {
            "source": detail.get("source"),
            "source_announcement_id": detail.get("source_announcement_id"),
            "category": detail.get("category"),
            "published_at": detail.get("published_at"),
            "review_status": detail.get("review_status"),
            "rubric_version": detail.get("rubric_version"),
        }
    )
    result_tab, score_tab, evidence_tab, audit_tab = st.tabs(
        ["抽取", "评分", "证据", "审计"]
    )
    with result_tab:
        st.json(detail.get("payload"))
        st.caption("摘要只显示已持久化且绑定证据的 claims。")
        st.dataframe(detail.get("summary_claims") or [], width="stretch")
    with score_tab:
        st.json(detail.get("score"))
        st.caption("最终分数由确定性 rubric 代码计算, 不由模型直接给出。")
    with evidence_tab:
        _render_evidence(detail)
    with audit_tab:
        st.write("验证", detail.get("validation"))
        st.write("模型安全元数据", detail.get("model"))
        st.dataframe(detail.get("stage_events") or [], width="stretch")


def _render_retrieval() -> None:
    st.caption("默认 FTS; 启用混合检索需要先构建固定版本 BGE 向量索引。")
    hybrid = st.checkbox("混合检索 (FTS + BGE + RRF)", value=True)
    include_history = st.checkbox("包含历史版本", value=False)
    question = st.text_input("问题或检索词", placeholder="例如: 公司签订的合同金额是多少?")
    category_label = st.selectbox("检索类别", tuple(CATEGORIES), key="rag_category")
    issuer_code = st.text_input("检索证券代码", max_chars=16, key="rag_issuer")
    filters = {
        "category": CATEGORIES[category_label],
        "issuer_code": issuer_code,
        "hybrid": hybrid,
        "include_history": include_history,
        "limit": 5,
    }
    search_column, ask_column = st.columns(2)
    if search_column.button("检索", disabled=not question):
        result = _call("search", question, **filters)
        if result:
            if result.get("refused"):
                st.warning(f"检索拒绝: {result.get('refusal_code')}")
            st.dataframe(result.get("hits") or [], width="stretch")
    if ask_column.button("有据回答", disabled=not question):
        result = _call("ask", question, **filters)
        if result:
            if result.get("refused"):
                st.warning(f"回答拒绝: {result.get('refusal_code')}")
            st.write(result.get("answer"))
            for fact in result.get("facts") or []:
                st.markdown(f"- {fact.get('statement')}")
                st.caption("; ".join(fact.get("citations") or []))
    st.info('没有带来源和 as_of 的基准数据时, 系统不会回答"超预期/不及预期"。')


def _render_reviews() -> None:
    status = st.selectbox("复核状态", ("open", "resolved", "rejected"))
    reviews = _call("reviews", status=status, limit=100) or []
    st.dataframe(reviews, width="stretch", hide_index=True)
    st.caption("UI 只读; review 导入/导出仍使用可审计 CLI。")


def main() -> None:
    st.set_page_config(page_title="金融公告解析智能体", page_icon="📄", layout="wide")
    st.title("金融公告解析智能体")
    st.caption(
        "本机只读演示 · 公告文本按不可信数据处理 · 结果不构成投资建议或收益预测"
    )
    st.sidebar.code(_api_url(), language=None)
    st.sidebar.caption("UI 仅连接 loopback FastAPI; 不会直接访问数据库、数据源或模型。")
    tabs = st.tabs(["总览", "公告与证据", "RAG", "人工复核"])
    with tabs[0]:
        _render_overview()
    with tabs[1]:
        _render_announcements()
    with tabs[2]:
        _render_retrieval()
    with tabs[3]:
        _render_reviews()
    with st.expander("接口信息"):
        st.code(json.dumps({"api_url": _api_url(), "read_only": True}, ensure_ascii=False))


if __name__ == "__main__":
    main()
