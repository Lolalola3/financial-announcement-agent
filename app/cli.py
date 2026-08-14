"""Typer is the complete Core command surface."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import typer

from app import __version__
from app.config import AppSettings
from app.demo import run_offline_demo
from app.doctor import run_doctor
from app.evaluation import evaluate_synthetic_coverage
from app.review import export_reviews, import_reviews
from app.storage.db import upgrade_database

app = typer.Typer(no_args_is_help=True, help="Auditable financial announcement processing MVP")


def _print_json(value: Any) -> None:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    rendered = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    encoding = sys.stdout.encoding or "utf-8"
    safe_rendered = rendered.encode(encoding, errors="backslashreplace").decode(encoding)
    typer.echo(safe_rendered)


@app.callback()
def main(version: bool = typer.Option(False, "--version", is_eager=True)) -> None:
    if version:
        typer.echo(__version__)
        raise typer.Exit()


@app.command()
def doctor() -> None:
    """Verify Core and report optional capabilities without making them blocking."""

    report = run_doctor()
    _print_json(report)
    if not report.core_ok:
        raise typer.Exit(code=1)


@app.command("db-upgrade")
def db_upgrade(
    database: Path | None = typer.Option(None, help="Override SQLite database path"),
) -> None:
    """Run all migrations from the current database revision to head."""

    settings = AppSettings.from_environment()
    target = database or settings.storage.database_path
    upgrade_database(target)
    _print_json({"status": "ok", "database": str(target), "revision": "head"})


@app.command()
def demo(
    offline: bool = typer.Option(False, "--offline", help="Require the offline Replay path"),
    reset: bool = typer.Option(False, help="Reset only the configured demo SQLite database"),
) -> None:
    """Run the four-category synthetic offline demonstration."""

    if not offline:
        typer.echo("LIVE demo is blocked; pass --offline for deterministic Replay")
        raise typer.Exit(code=2)
    _print_json(run_offline_demo(reset=reset))


@app.command()
def show() -> None:
    """List persisted latest analysis results."""

    from app.storage.db import build_engine
    from app.storage.repository import Repository

    settings = AppSettings.from_environment()
    upgrade_database(settings.storage.database_path)
    engine = build_engine(settings.storage.database_path)
    try:
        _print_json(Repository(engine).list_results())
    finally:
        engine.dispose()


@app.command()
def process(
    fixture_id: str = typer.Argument(help="Synthetic offline fixture identity"),
    offline: bool = typer.Option(False, "--offline"),
) -> None:
    """Process one announcement through the offline Core path."""

    if not offline:
        typer.echo("LIVE processing is blocked; pass --offline")
        raise typer.Exit(code=2)
    _print_json(run_offline_demo(case_ids={fixture_id}))


@app.command("run")
def run_batch(
    fixture_ids: list[str] | None = typer.Argument(None),
    offline: bool = typer.Option(False, "--offline"),
) -> None:
    """Process a fixture batch; an empty list selects the complete offline corpus."""

    if not offline:
        typer.echo("LIVE batch is blocked; pass --offline")
        raise typer.Exit(code=2)
    _print_json(run_offline_demo(case_ids=set(fixture_ids) if fixture_ids else None))


@app.command()
def resume(offline: bool = typer.Option(False, "--offline")) -> None:
    """Resume the offline corpus, using immutable version/model caches."""

    if not offline:
        typer.echo("LIVE resume is blocked; pass --offline")
        raise typer.Exit(code=2)
    _print_json(run_offline_demo())


@app.command()
def export(output: Path = typer.Argument(help="Destination JSON file")) -> None:
    """Export persisted result summaries."""

    from app.storage.db import build_engine
    from app.storage.repository import Repository

    settings = AppSettings.from_environment()
    upgrade_database(settings.storage.database_path)
    engine = build_engine(settings.storage.database_path)
    try:
        rows = Repository(engine).list_results()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        _print_json({"status": "ok", "records": len(rows), "output": str(output)})
    finally:
        engine.dispose()


@app.command("review-export")
def review_export(output: Path = typer.Argument(help="Review bundle JSON path")) -> None:
    _print_json({"exported": export_reviews(output), "output": str(output)})


@app.command("review-import")
def review_import(input_path: Path = typer.Argument(help="Edited review bundle JSON path")) -> None:
    _print_json({"imported": import_reviews(input_path), "input": str(input_path)})


@app.command()
def evaluate(
    output: Path = typer.Option(Path("evals/reports/replay-engineering.json")),
    offline: bool = typer.Option(False, "--offline"),
) -> None:
    """Generate the Replay engineering funnel; LIVE quality remains blocked."""

    if not offline:
        typer.echo("LIVE evaluation is blocked; pass --offline for engineering Replay")
        raise typer.Exit(code=2)
    report = evaluate_synthetic_coverage(output)
    _print_json({"output": str(output), **{key: report[key] for key in ("mode", "funnel")}})


@app.command("evaluate-quality-live")
def evaluate_quality_live(
    live: bool = typer.Option(False, "--live", help="Explicitly authorize DeepSeek calls"),
    split: str = typer.Option("dev", help="dev or frozen_test"),
    split_path: Path = typer.Option(Path("evals/frozen_split_v1.json")),
    output: Path = typer.Option(Path("evals/predictions/deepseek-dev-live.jsonl")),
    summary: Path = typer.Option(Path("evals/reports/deepseek-dev-live-summary.json")),
    local_config: Path = typer.Option(Path("config/llm.local.toml")),
    contract_report: Path = typer.Option(Path("evals/reports/deepseek-contract-live-v6.json")),
    model: str = typer.Option("deepseek-v4-flash"),
    experiment_id: str | None = typer.Option(
        None,
        help="Dev-only audit ID that forces fresh calls despite historical fingerprints",
    ),
    max_provider_calls: int = typer.Option(
        60,
        min=1,
        max=200,
        help="Hard cap for an explicitly named dev experiment",
    ),
) -> None:
    """Run blind, cache-free LIVE predictions; reference labels are never model input."""

    if not live:
        typer.echo("Formal DeepSeek quality evaluation requires explicit --live")
        raise typer.Exit(code=2)
    if split not in {"dev", "frozen_test"}:
        raise typer.BadParameter("split must be dev or frozen_test")
    from typing import cast

    from app.formal_evaluation import run_formal_live_evaluation
    from app.quality_evaluation import SplitName

    report = run_formal_live_evaluation(
        split_path=split_path,
        split=cast(SplitName, split),
        output_path=output,
        summary_path=summary,
        local_config=local_config,
        contract_report=contract_report,
        model=model,
        experiment_id=experiment_id,
        max_provider_calls=max_provider_calls if experiment_id else 0,
    )
    _print_json(report)


@app.command("score-quality")
def score_quality(
    prediction: Path = typer.Option(..., exists=True, dir_okay=False),
    split: str = typer.Option("frozen_test", help="dev or frozen_test"),
    output: Path = typer.Option(Path("evals/reports/deepseek-frozen-quality.json")),
    rubric_sidecar: Path = typer.Option(Path("evals/ai_prelabel/earnings_rubric_v1.json")),
    evidence_adjudication: Path | None = typer.Option(
        None,
        help="Optional immutable semantic evidence-review sidecar",
    ),
) -> None:
    """Score an immutable LIVE prediction run against the frozen AI-prelabel corpus."""

    if split not in {"dev", "frozen_test"}:
        raise typer.BadParameter("split must be dev or frozen_test")
    from typing import cast

    from app.quality_evaluation import (
        SplitName,
        evaluate_quality,
        load_evidence_adjudication,
        load_gold_jsonl_files,
        load_prediction_jsonl,
    )

    gold = load_gold_jsonl_files(
        (
            Path("evals/ai_prelabel/earnings_forecast.jsonl"),
            Path("evals/ai_prelabel/major_contract.jsonl"),
            Path("evals/ai_prelabel/dividend_distribution.jsonl"),
            Path("evals/ai_prelabel/ownership_change.jsonl"),
        ),
        rubric_sidecar=rubric_sidecar,
    )
    report = evaluate_quality(
        gold,
        load_prediction_jsonl(prediction),
        split=cast(SplitName, split),
        evidence_adjudication=(
            load_evidence_adjudication(evidence_adjudication)
            if evidence_adjudication is not None
            else None
        ),
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    _print_json(report)


@app.command("experiment-dev-ab")
def experiment_dev_ab(
    live: bool = typer.Option(False, "--live", help="Explicitly authorize DeepSeek calls"),
    output_dir: Path = typer.Option(Path("evals/experiments/dev-ab-v7")),
    local_config: Path = typer.Option(Path("config/llm.local.toml")),
    contract_report: Path = typer.Option(Path("evals/reports/deepseek-contract-live-v6.json")),
    model: str = typer.Option("deepseek-v4-flash"),
) -> None:
    """Run the preregistered, interleaved dev A/B experiment without cache reuse."""

    if not live:
        typer.echo("The dev A/B experiment requires explicit --live")
        raise typer.Exit(code=2)
    from app.live_experiments import run_dev_prompt_ab

    try:
        result = run_dev_prompt_ab(
            output_dir=output_dir,
            local_config=local_config,
            contract_report=contract_report,
            model=model,
        )
    except RuntimeError as exc:
        if str(exc) != "EXPERIMENT_SHARED_BUDGET_STOPPED":
            raise
        typer.echo("Shared A/B and stability provider-call budget is exhausted")
        raise typer.Exit(code=2) from None
    _print_json(result)


@app.command("experiment-stability")
def experiment_stability(
    live: bool = typer.Option(False, "--live", help="Explicitly authorize DeepSeek calls"),
    output_dir: Path = typer.Option(Path("evals/experiments/stability-v7")),
    local_config: Path = typer.Option(Path("config/llm.local.toml")),
    contract_report: Path = typer.Option(Path("evals/reports/deepseek-contract-live-v6.json")),
    model: str = typer.Option("deepseek-v4-flash"),
) -> None:
    """Run the 10x3 candidate stability experiment with true provider calls."""

    if not live:
        typer.echo("The stability experiment requires explicit --live")
        raise typer.Exit(code=2)
    from app.live_experiments import run_candidate_stability

    try:
        result = run_candidate_stability(
            output_dir=output_dir,
            local_config=local_config,
            contract_report=contract_report,
            model=model,
        )
    except RuntimeError as exc:
        messages = {
            "CANDIDATE_NOT_PROMOTED": "Candidate v7 was not promoted; stability is gated",
            "EXPERIMENT_SHARED_BUDGET_INSUFFICIENT_FOR_STABILITY": (
                "Shared provider-call budget cannot cover the complete 10x3 stability plan"
            ),
        }
        if str(exc) not in messages:
            raise
        typer.echo(messages[str(exc)])
        raise typer.Exit(code=2) from None
    _print_json(result)


@app.command("experiment-major-contract-v8")
def experiment_major_contract_v8(
    live: bool = typer.Option(False, "--live", help="Explicitly authorize DeepSeek calls"),
    output_dir: Path = typer.Option(Path("evals/experiments/major-contract-v8-ab")),
    local_config: Path = typer.Option(Path("config/llm.local.toml")),
    contract_report: Path = typer.Option(Path("evals/reports/deepseek-contract-live-v6.json")),
    model: str = typer.Option("deepseek-v4-flash"),
) -> None:
    """Compare v7 and major-contract-only v8 on five dev rows without cache reuse."""

    if not live:
        typer.echo("The major-contract v8 experiment requires explicit --live")
        raise typer.Exit(code=2)
    from app.live_experiments import run_major_contract_prompt_v8_ab

    _print_json(
        run_major_contract_prompt_v8_ab(
            output_dir=output_dir,
            local_config=local_config,
            contract_report=contract_report,
            model=model,
        )
    )


@app.command("retrieval-build")
def retrieval_build(
    index_database: Path = typer.Option(Path("data/retrieval/retrieval_v1.db")),
    core_database: Path | None = typer.Option(None),
    include_history: bool = typer.Option(False),
    tokenizer: str = typer.Option("bigram", help="bigram, jieba, or auto"),
    dense: bool = typer.Option(False, "--dense", help="Build the optional pinned BGE vectors"),
) -> None:
    """Rebuild the optional page-level lexical or hybrid index from Core pages."""

    from app.extras.embeddings import SentenceTransformerEmbeddingProvider
    from app.extras.retrieval import build_index_from_core

    settings = AppSettings.from_environment()
    if tokenizer not in {"bigram", "jieba", "auto"}:
        raise typer.BadParameter("tokenizer must be bigram, jieba, or auto")
    inserted = build_index_from_core(
        core_database or settings.storage.database_path,
        index_database,
        include_history=include_history,
        tokenizer=cast(Any, tokenizer),
        embedding_provider=SentenceTransformerEmbeddingProvider() if dense else None,
    )
    _print_json(
        {
            "status": "ok",
            "index_database": str(index_database),
            "page_count": inserted,
            "include_history": include_history,
            "tokenizer": tokenizer,
            "dense": dense,
        }
    )


@app.command("retrieval-search")
def retrieval_search(
    query: str = typer.Argument(...),
    index_database: Path = typer.Option(Path("data/retrieval/retrieval_v1.db")),
    limit: int = typer.Option(5, min=1, max=20),
    category: str | None = typer.Option(None),
    issuer_code: str | None = typer.Option(None),
    strategy: str = typer.Option("lexical", help="lexical or hybrid"),
    include_history: bool = typer.Option(False),
) -> None:
    """Search optional pages and return hash-bound citations."""

    from app.extras.embeddings import SentenceTransformerEmbeddingProvider
    from app.extras.retrieval import search

    if strategy not in {"lexical", "hybrid"}:
        raise typer.BadParameter("strategy must be lexical or hybrid")
    filters = {
        key: value
        for key, value in {"category": category, "issuer_code": issuer_code}.items()
        if value is not None
    }
    with sqlite3.connect(index_database) as connection:
        hits = search(
            connection,
            query,
            limit=limit,
            filters=filters,
            include_history=include_history,
            strategy=cast(Any, strategy),
            embedding_provider=(
                SentenceTransformerEmbeddingProvider() if strategy == "hybrid" else None
            ),
        )
    _print_json(
        [
            {
                "source_id": hit.source_id,
                "version_id": hit.version_id,
                "page": hit.page_number,
                "snippet": hit.snippet,
                "citation": hit.citation,
                "category": hit.category,
                "issuer_code": hit.issuer_code,
                "lexical_rank": hit.lexical_rank,
                "dense_rank": hit.dense_rank,
                "fusion_score": hit.fusion_score,
                "lexical_score": hit.lexical_score,
                "dense_score": hit.dense_score,
            }
            for hit in hits
        ]
    )


@app.command("retrieval-ask")
def retrieval_ask(
    question: str = typer.Argument(...),
    index_database: Path = typer.Option(Path("data/retrieval/retrieval_v1.db")),
    category: str | None = typer.Option(None),
    issuer_code: str | None = typer.Option(None),
    strategy: str = typer.Option("hybrid", help="lexical or hybrid"),
    include_history: bool = typer.Option(False),
    citation_limit: int = typer.Option(1, min=1, max=5),
) -> None:
    """Answer from retrieved public-announcement snippets with hash-bound citations."""

    from app.extras.embeddings import SentenceTransformerEmbeddingProvider
    from app.extras.retrieval import answer_question

    if strategy not in {"lexical", "hybrid"}:
        raise typer.BadParameter("strategy must be lexical or hybrid")
    filters = {
        key: value
        for key, value in {"category": category, "issuer_code": issuer_code}.items()
        if value is not None
    }
    with sqlite3.connect(index_database) as connection:
        result = answer_question(
            connection,
            question,
            filters=filters,
            limit=5,
            citation_limit=citation_limit,
            include_history=include_history,
            strategy=cast(Any, strategy),
            embedding_provider=(
                SentenceTransformerEmbeddingProvider() if strategy == "hybrid" else None
            ),
        )
    _print_json(
        {
            "answer": result.answer,
            "citations": result.citations,
            "refused": result.refused,
            "refusal_code": result.refusal_code,
        }
    )


@app.command("retrieval-evaluate")
def retrieval_evaluate(
    query_set: Path = typer.Option(Path("evals/retrieval/query_set_v2.json")),
    index_database: Path = typer.Option(Path("data/retrieval/retrieval_v1.db")),
    output: Path = typer.Option(Path("evals/reports/retrieval-v4.json")),
    strategy: str = typer.Option("hybrid", help="lexical or hybrid"),
) -> None:
    """Evaluate the frozen natural-language retrieval set without an answer LLM."""

    from app.extras.embeddings import SentenceTransformerEmbeddingProvider
    from app.extras.retrieval import (
        RetrievalQueryCase,
        evaluate_query_set,
        retrieval_policy,
    )

    if strategy not in {"lexical", "hybrid"}:
        raise typer.BadParameter("strategy must be lexical or hybrid")
    raw: object = json.loads(query_set.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        raise typer.BadParameter("query set must contain a cases list")
    cases = tuple(
        RetrievalQueryCase(
            query_id=str(item["query_id"]),
            query=str(item["query"]),
            relevant_identities=frozenset(str(value) for value in item["relevant_identities"]),
            filters={str(key): value for key, value in item.get("filters", {}).items()},
            include_history=bool(item.get("include_history", False)),
            excluded_identities=frozenset(
                str(value) for value in item.get("excluded_identities", [])
            ),
            expect_no_answer=bool(item.get("expect_no_answer", False)),
        )
        for item in raw["cases"]
        if isinstance(item, dict)
    )
    embedding_provider = (
        SentenceTransformerEmbeddingProvider() if strategy == "hybrid" else None
    )
    with sqlite3.connect(index_database) as connection:
        metrics = evaluate_query_set(
            connection,
            cases,
            strategy=cast(Any, strategy),
            embedding_provider=embedding_provider,
        )
        index_config = {
            str(key): str(value)
            for key, value in connection.execute(
                "SELECT key, value FROM retrieval_config ORDER BY key"
            ).fetchall()
        }
    result = {
        "report_version": "retrieval_v4",
        "tested_at": datetime.now(UTC).isoformat(),
        "strategy": strategy,
        "query_set": str(query_set),
        "query_set_sha256": hashlib.sha256(query_set.read_bytes()).hexdigest(),
        "index_database": str(index_database),
        "index_database_sha256": hashlib.sha256(index_database.read_bytes()).hexdigest(),
        "index_config": index_config,
        "embedding_contract": (
            {
                "model": embedding_provider.model_id,
                "revision": embedding_provider.revision,
                "dimension": embedding_provider.dimension,
                "device": "cpu",
                "trust_remote_code": False,
            }
            if embedding_provider is not None
            else None
        ),
        "confidence_policy": retrieval_policy(),
        **metrics.__dict__,
    }
    if output.exists():
        raise FileExistsError("retrieval evaluation output is append-only")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    _print_json(result)


@app.command()
def fetch(
    start_date: str = typer.Option(..., "--start-date", help="Inclusive YYYY-MM-DD"),
    end_date: str = typer.Option(..., "--end-date", help="Inclusive YYYY-MM-DD"),
    category: list[str] | None = typer.Option(
        None,
        "--category",
        help=(
            "Repeat for earnings_forecast, major_contract, dividend_distribution, ownership_change"
        ),
    ),
    market: list[str] | None = typer.Option(None, "--market", help="Repeat for sz, sh or bj"),
    per_category: int = typer.Option(1, min=1, max=25),
    page_limit: int = typer.Option(1, min=1, max=10),
    live: bool = typer.Option(
        False, "--live", help="Explicitly authorize public-source network I/O"
    ),
) -> None:
    """Fetch a small, rate-limited CNINFO sample and persist raw/PDF/parse artifacts."""

    if not live:
        typer.echo("Network fetch requires explicit --live")
        raise typer.Exit(code=2)
    selected_categories = tuple(
        category
        or (
            "earnings_forecast",
            "major_contract",
            "dividend_distribution",
            "ownership_change",
        )
    )


    selected_markets = tuple(market or ("sz", "sh", "bj"))
    allowed_categories = {
        "earnings_forecast",
        "major_contract",
        "dividend_distribution",
        "ownership_change",
    }
    if set(selected_categories) - allowed_categories:
        raise typer.BadParameter("unsupported category")
    if set(selected_markets) - {"sz", "sh", "bj"}:
        raise typer.BadParameter("unsupported market")
    try:
        parsed_start = date.fromisoformat(start_date)
        parsed_end = date.fromisoformat(end_date)
    except ValueError as exc:
        raise typer.BadParameter("dates must use YYYY-MM-DD") from exc
    if parsed_end < parsed_start:
        raise typer.BadParameter("end-date must not precede start-date")
    from app.live_source import fetch_cninfo_sample

    _print_json(
        fetch_cninfo_sample(
            start_date=parsed_start,
            end_date=parsed_end,
            categories=selected_categories,
            markets=selected_markets,
            requested_per_category=per_category,
            page_limit=page_limit,
        )
    )


@app.command("fetch-sse")
def fetch_sse(
    start_date: str = typer.Option(..., "--start-date", help="Inclusive YYYY-MM-DD"),
    end_date: str = typer.Option(..., "--end-date", help="Inclusive YYYY-MM-DD"),
    stock_type: str = typer.Option("all", help="all, main, or star"),
    security_code: str = typer.Option("", help="Optional six-digit Shanghai issuer code"),
    title: str = typer.Option("", help="Optional official title keyword"),
    bulletin_type: str = typer.Option("", help="Optional official bulletin type code"),
    requested_records: int = typer.Option(1, min=1, max=25),
    page_limit: int = typer.Option(1, min=1, max=10),
    metadata_only: bool = typer.Option(
        False,
        "--metadata-only",
        help="Persist official metadata without attempting the currently bot-blocked PDF host",
    ),
    live: bool = typer.Option(False, "--live", help="Explicitly authorize SSE network I/O"),
) -> None:
    """Fetch a small Shanghai-only sample from the official SSE fallback source."""

    if not live:
        typer.echo("SSE network fetch requires explicit --live")
        raise typer.Exit(code=2)
    if stock_type not in {"all", "main", "star"}:
        raise typer.BadParameter("stock-type must be all, main, or star")
    try:
        parsed_start = date.fromisoformat(start_date)
        parsed_end = date.fromisoformat(end_date)
    except ValueError as exc:
        raise typer.BadParameter("dates must use YYYY-MM-DD") from exc
    if parsed_end < parsed_start:
        raise typer.BadParameter("end-date must not precede start-date")
    from app.live_source import fetch_sse_sample

    _print_json(
        fetch_sse_sample(
            start_date=parsed_start,
            end_date=parsed_end,
            stock_type=stock_type,
            security_code=security_code,
            title=title,
            bulletin_type=bulletin_type,
            requested_records=requested_records,
            page_limit=page_limit,
            metadata_only=metadata_only,
        )
    )


@app.command("fetch-szse")
def fetch_szse(
    start_date: str = typer.Option(..., "--start-date", help="Inclusive YYYY-MM-DD"),
    end_date: str = typer.Option(..., "--end-date", help="Inclusive YYYY-MM-DD"),
    keyword: str = typer.Option("", help="Optional official full-text keyword"),
    stock_code: str = typer.Option("", help="Optional six-digit Shenzhen issuer code"),
    requested_records: int = typer.Option(20, min=1, max=30),
    page_limit: int = typer.Option(1, min=1, max=10),
    metadata_only: bool = typer.Option(
        False,
        "--metadata-only",
        help="Persist official metadata without downloading PDFs",
    ),
    live: bool = typer.Option(False, "--live", help="Explicitly authorize SZSE network I/O"),
) -> None:
    """Fetch a small Shenzhen-only sample from the official SZSE second source."""

    if not live:
        typer.echo("SZSE network fetch requires explicit --live")
        raise typer.Exit(code=2)
    try:
        parsed_start = date.fromisoformat(start_date)
        parsed_end = date.fromisoformat(end_date)
    except ValueError as exc:
        raise typer.BadParameter("dates must use YYYY-MM-DD") from exc
    if parsed_end < parsed_start:
        raise typer.BadParameter("end-date must not precede start-date")
    if (stock_code and not stock_code.isdigit()) or len(stock_code) not in (0, 6):
        raise typer.BadParameter("stock-code must be empty or six digits")
    from app.live_source import fetch_szse_sample

    _print_json(
        fetch_szse_sample(
            start_date=parsed_start,
            end_date=parsed_end,
            keyword=keyword,
            stock_code=stock_code,
            requested_records=requested_records,
            page_limit=page_limit,
            metadata_only=metadata_only,
        )
    )


@app.command("llm-contract")
def llm_contract(
    live: bool = typer.Option(False, "--live", help="Explicitly authorize one DeepSeek call"),
    local_config: Path = typer.Option(Path("config/llm.local.toml")),
    report: Path = typer.Option(Path("evals/reports/deepseek-contract-minimum.json")),
    model: str = typer.Option("deepseek-v4-flash", help="Exact model ID to validate"),
) -> None:
    """Probe the minimum exact-model JSON contract; this does not unlock LIVE extraction."""

    if not live:
        typer.echo("DeepSeek contract requires explicit --live")
        raise typer.Exit(code=2)
    from app.live_llm import run_deepseek_contract

    _print_json(run_deepseek_contract(local_config, report, model=model))


@app.command("process-live")
def process_live(
    source_id: list[str] | None = typer.Option(
        None,
        "--source-id",
        help="Repeat for selected persisted CNINFO IDs; default runs one real item per category",
    ),
    live: bool = typer.Option(False, "--live", help="Explicitly authorize DeepSeek API calls"),
    local_config: Path = typer.Option(Path("config/llm.local.toml")),
    model: str = typer.Option("deepseek-v4-flash"),
) -> None:
    """Run persisted real CNINFO PDFs through DeepSeek, validation, scoring and SQLite."""

    if not live:
        typer.echo("Real DeepSeek processing requires explicit --live")
        raise typer.Exit(code=2)
    from app.live_pipeline import DEFAULT_LIVE_SOURCE_IDS, run_live_pipeline

    _print_json(
        run_live_pipeline(
            source_ids=tuple(source_id or DEFAULT_LIVE_SOURCE_IDS),
            local_config=local_config,
            model=model,
        )
    )


@app.command("llm-contract-full")
def llm_contract_full(
    live: bool = typer.Option(False, "--live", help="Explicitly authorize the full DeepSeek suite"),
    local_config: Path = typer.Option(Path("config/llm.local.toml")),
    report: Path = typer.Option(Path("evals/reports/deepseek-contract-live-v6.json")),
    model: str = typer.Option("deepseek-v4-flash", help="Exact model ID to freeze"),
) -> None:
    """Run four real typed schemas plus transport, repair and safety contract gates."""

    if not live:
        typer.echo("Full DeepSeek contract requires explicit --live")
        raise typer.Exit(code=2)
    from app.live_llm import run_full_deepseek_contract

    _print_json(run_full_deepseek_contract(local_config, report, model=model))


if __name__ == "__main__":
    app()
