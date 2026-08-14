from __future__ import annotations

import hashlib
import sqlite3

import pytest

from app.extras.retrieval import (
    QAResult,
    RetrievalPage,
    RetrievalQueryCase,
    _short_snippet,
    answer_question,
    build_index,
    evaluate_query_set,
    fts5_available,
    search,
    select_citation_hits,
    tokenize_chinese,
)


class FakeEmbeddingProvider:
    model_id = "fake-zh-embedding"
    revision = "revision-1"
    dimension = 3

    def encode_documents(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        return tuple(self._vector(text) for text in texts)

    def encode_query(self, text: str) -> tuple[float, ...]:
        return self._vector(text)

    @staticmethod
    def _vector(text: str) -> tuple[float, ...]:
        if any(term in text for term in ("合同", "订单", "采购")):
            return (0.0, 1.0, 0.0)
        if any(term in text for term in ("利润", "业绩", "盈利")):
            return (1.0, 0.0, 0.0)
        return (0.0, 0.0, 1.0)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _page(
    source_id: str,
    version: str,
    text: str,
    *,
    category: str,
    issuer_code: str,
    is_latest: bool = True,
) -> RetrievalPage:
    return RetrievalPage(
        source="cninfo",
        source_id=source_id,
        version_id=version,
        content_sha256=_hash(version),
        page_number=1,
        text_hash=_hash(text),
        text=text,
        is_latest=is_latest,
        issuer_code=issuer_code,
        category=category,
        published_at="2026-08-01T00:00:00+08:00",
        metadata={"market": "sz"},
    )


@pytest.fixture
def index_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    if not fts5_available():
        connection.close()
        pytest.skip("optional SQLite FTS5 is unavailable; Core is unaffected")
    pages = [
        _page(
            "earnings",
            "v-earnings",
            "预计净利润同比增长百分之三十",
            category="earnings_forecast",
            issuer_code="000001",
        ),
        _page(
            "contract",
            "v-contract",
            "公司签署重大合同, 合同金额五亿元",
            category="major_contract",
            issuer_code="000002",
        ),
        _page(
            "dividend",
            "v-dividend",
            "利润分配方案为每十股派发现金红利五元",
            category="dividend_distribution",
            issuer_code="000003",
        ),
        _page(
            "ownership",
            "v-ownership",
            "股东通过集中竞价减持股份百分之一",
            category="ownership_change",
            issuer_code="000004",
        ),
        _page(
            "turn-profit",
            "v-turn-profit",
            "报告期归属于上市公司股东的净利润实现扭亏为盈",
            category="earnings_forecast",
            issuer_code="000005",
        ),
        _page(
            "framework",
            "v-framework",
            "双方签订战略合作框架协议, 合同金额尚未确定",
            category="major_contract",
            issuer_code="000006",
        ),
        _page(
            "record-date",
            "v-record-date",
            "股权登记日为八月十日, 除权除息日为八月十一日",
            category="dividend_distribution",
            issuer_code="000007",
        ),
        _page(
            "increase",
            "v-increase",
            "控股股东计划增持公司股份",
            category="ownership_change",
            issuer_code="000008",
        ),
        _page(
            "revenue",
            "v-revenue",
            "本合同金额占最近年度营业收入的百分之二十",
            category="major_contract",
            issuer_code="000009",
        ),
        _page(
            "completed",
            "v-completed",
            "股份减持计划已经实施完毕",
            category="ownership_change",
            issuer_code="000010",
        ),
        _page(
            "old",
            "v-old",
            "旧版公告预计利润下降",
            category="earnings_forecast",
            issuer_code="000011",
            is_latest=False,
        ),
    ]
    build_index(connection, pages, include_history=True, tokenizer="bigram")
    yield connection
    connection.close()


def test_bigram_tokenizer_is_deterministic_without_optional_dependency() -> None:
    assert tokenize_chinese("净利润增长 ABC123", mode="bigram") == (
        "净利",
        "利润",
        "润增",
        "增长",
        "abc123",
    )


def test_search_returns_hash_bound_page_citation_and_defaults_to_latest(
    index_connection: sqlite3.Connection,
) -> None:
    hit = search(index_connection, "净利润增长", limit=1)[0]
    assert hit.source_id == "earnings"
    assert hit.page_number == 1
    assert hit.text_hash in hit.citation
    assert "#page=1" in hit.citation
    assert search(index_connection, "旧版公告") == ()
    assert search(index_connection, "旧版公告", include_history=True)[0].source_id == "old"


def test_metadata_filters_are_allowlisted_and_exact(index_connection: sqlite3.Connection) -> None:
    hits = search(
        index_connection,
        "合同金额",
        filters={"category": "major_contract", "issuer_code": "000002"},
    )
    assert [hit.source_id for hit in hits] == ["contract"]
    with pytest.raises(ValueError, match="unsupported metadata filter"):
        search(index_connection, "合同", filters={"metadata_json": "unsafe"})


def test_safe_qa_refuses_expectation_claim_without_timestamped_source(
    index_connection: sqlite3.Connection,
) -> None:
    result = answer_question(index_connection, "净利润是否超预期?")
    assert result == QAResult(
        answer=(
            "拒绝判断超预期或不及预期: 缺少同时带 source 和 as_of 的外部基准。"
            "可改问公告披露的同比增长、扭亏或减亏事实。"
        ),
        citations=(),
        refused=True,
        refusal_code="benchmark_required",
    )


def test_normal_qa_is_only_a_deterministic_cited_extract(
    index_connection: sqlite3.Connection,
) -> None:
    result = answer_question(index_connection, "合同金额", limit=1)
    assert result.refused is False
    assert result.citations
    assert result.citations[0] in result.answer
    assert "合同金额五亿元" in result.answer


def test_frozen_ten_query_evaluation_reports_all_four_metrics(
    index_connection: sqlite3.Connection,
) -> None:
    specifications = [
        ("q01", "净利润增长", "earnings", {}),
        ("q02", "重大合同金额", "contract", {"category": "major_contract"}),
        ("q03", "现金红利", "dividend", {"category": "dividend_distribution"}),
        ("q04", "集中竞价减持", "ownership", {"issuer_code": "000004"}),
        ("q05", "扭亏为盈", "turn-profit", {}),
        ("q06", "战略合作框架", "framework", {"category": "major_contract"}),
        ("q07", "股权登记日", "record-date", {}),
        ("q08", "控股股东增持", "increase", {"category": "ownership_change"}),
        ("q09", "营业收入百分之二十", "revenue", {}),
        ("q10", "减持计划实施完毕", "completed", {"issuer_code": "000010"}),
    ]
    cases = [
        RetrievalQueryCase(
            query_id=query_id,
            query=query,
            relevant_identities=frozenset({f"cninfo:{source_id}@v-{source_id}#page=1"}),
            filters=filters,
        )
        for query_id, query, source_id, filters in specifications
    ]
    metrics = evaluate_query_set(index_connection, cases)
    assert metrics.query_count == 10
    assert metrics.recall_at_5 == 1.0
    assert metrics.mrr == 1.0
    assert metrics.metadata_filter_accuracy == 1.0
    assert metrics.citation_precision == 1.0
    assert metrics.cited_hits == 10
    assert metrics.returned_hits >= metrics.cited_hits


def test_default_index_build_does_not_store_history() -> None:
    if not fts5_available():
        pytest.skip("optional SQLite FTS5 is unavailable; Core is unaffected")
    connection = sqlite3.connect(":memory:")
    try:
        pages = [
            _page(
                "new",
                "v-new",
                "最新版本重大合同",
                category="major_contract",
                issuer_code="1",
            ),
            _page(
                "old",
                "v-old",
                "历史版本重大合同",
                category="major_contract",
                issuer_code="1",
                is_latest=False,
            ),
        ]
        assert build_index(connection, pages, tokenizer="bigram") == 1
        assert search(connection, "历史版本", include_history=True) == ()
    finally:
        connection.close()


def test_search_snippet_removes_pdf_private_use_characters() -> None:
    snippet = _short_snippet("\uf06c鍏徃绛剧讲閲嶅ぇ鍚堝悓", ("鍚堝悓",))
    assert "\uf06c" not in snippet


def test_hybrid_retrieval_recovers_semantic_paraphrase_without_lexical_overlap() -> None:
    if not fts5_available():
        pytest.skip("optional SQLite FTS5 is unavailable; Core is unaffected")
    connection = sqlite3.connect(":memory:")
    provider = FakeEmbeddingProvider()
    try:
        build_index(
            connection,
            [
                _page(
                    "contract",
                    "v-contract",
                    "公司签署重大合同, 协议金额为五亿元。",
                    category="major_contract",
                    issuer_code="000002",
                ),
                _page(
                    "earnings",
                    "v-earnings",
                    "归属于上市公司股东的净利润同比增长。",
                    category="earnings_forecast",
                    issuer_code="000001",
                ),
            ],
            tokenizer="bigram",
            embedding_provider=provider,
        )
        assert search(connection, "订单规模", strategy="lexical") == ()
        hits = search(
            connection,
            "订单规模",
            strategy="hybrid",
            embedding_provider=provider,
            minimum_dense_score=0.9,
        )
        assert hits[0].source_id == "contract"
        assert hits[0].lexical_rank is None
        assert hits[0].dense_rank == 1
        assert hits[0].fusion_score is not None
    finally:
        connection.close()


def test_hybrid_retrieval_rejects_provider_index_mismatch() -> None:
    if not fts5_available():
        pytest.skip("optional SQLite FTS5 is unavailable; Core is unaffected")
    connection = sqlite3.connect(":memory:")
    provider = FakeEmbeddingProvider()
    try:
        build_index(
            connection,
            [
                _page(
                    "contract",
                    "v-contract",
                    "重大合同",
                    category="major_contract",
                    issuer_code="000002",
                )
            ],
            tokenizer="bigram",
            embedding_provider=provider,
        )
        mismatched = FakeEmbeddingProvider()
        mismatched.revision = "revision-2"
        with pytest.raises(RuntimeError, match="contract mismatch"):
            search(
                connection,
                "订单",
                strategy="hybrid",
                embedding_provider=mismatched,
            )
    finally:
        connection.close()


def test_numeric_anchor_prefers_lexical_candidate_for_final_citation(
    index_connection: sqlite3.Connection,
) -> None:
    lexical = search(index_connection, "合同金额", limit=2)
    assert len(lexical) == 2
    dense_first = lexical[1]
    lexical_first = lexical[0]
    ranked = (
        dense_first.__class__(
            **{
                **dense_first.__dict__,
                "lexical_rank": 2,
                "dense_rank": 1,
            }
        ),
        lexical_first.__class__(
            **{
                **lexical_first.__dict__,
                "lexical_rank": 1,
                "dense_rank": 8,
            }
        ),
    )
    selected = select_citation_hits(ranked, limit=1, query="合同金额为5亿元")
    assert selected[0].identity == lexical_first.identity
