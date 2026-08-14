# Financial Announcement Agent

[![CI](https://github.com/Lolalola3/financial-announcement-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/Lolalola3/financial-announcement-agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

一个面向 A 股公开公告的一周 MVP：保存原件与来源证据，进行可定位的类型化抽取，
由版本化代码 rubric 计算研究队列重要性，并支持离线复演、恢复和人工复核。

当前实现遵循以下边界：Core 在 Windows/Python 3.11、无 GPU、无网络、无 API key
条件下可运行；OCR 执行、FTS/RAG、Qdrant、Streamlit 和 FastAPI 不属于 Core。
FastAPI 仅在 optional extra 中提供薄查询接口，不进入 Core 测试依赖。
`deepseek-v4-flash` 已通过完整混合 contract suite；离线演示仍默认使用 `ReplayLLMAdapter`，
联网动作必须显式传 `--live`。

## 安装

```powershell
uv sync --frozen --extra dev
# 需要运行 FastAPI/Streamlit 本机演示时：
uv sync --frozen --extra dev --extra ui
# 需要混合 RAG 与 UI 时（CPU 模型依赖体积较大）：
uv sync --frozen --extra dev --extra rag --extra ui
```

## 运行与验证

```powershell
uv run alembic upgrade head
uv run announcement-agent doctor
uv run ruff check .
uv run mypy app
uv run pytest -q
uv run announcement-agent demo --offline
uv run announcement-agent process offline-earnings-001 --offline
uv run announcement-agent run --offline
uv run announcement-agent resume --offline
uv run announcement-agent show
uv run announcement-agent export data/exports/results.json
uv run announcement-agent evaluate --offline
uv run announcement-agent fetch --start-date 2026-01-01 --end-date 2026-08-12 `
  --per-category 13 --page-limit 1 --live
uv run announcement-agent llm-contract --live
uv run announcement-agent llm-contract-full --live
uv run announcement-agent process-live --live
uv run announcement-agent evaluate-quality-live --live --split dev `
  --output evals/predictions/deepseek-dev-live.jsonl
uv run announcement-agent score-quality `
  --prediction evals/predictions/deepseek-dev-live.jsonl `
  --split dev `
  --output evals/reports/deepseek-dev-quality-local.json
uv run --extra rag announcement-agent retrieval-build --tokenizer bigram --dense
uv run --extra rag announcement-agent retrieval-search "订单规模" --strategy hybrid
uv run --extra rag announcement-agent retrieval-ask "合同金额是多少?" --strategy hybrid
uv run --extra rag announcement-agent retrieval-evaluate --strategy hybrid
uv run announcement-agent experiment-major-contract-v8 --live
uv run announcement-agent fetch-sse --start-date 2026-08-13 --end-date 2026-08-13 `
  --requested-records 1 --metadata-only --live
uv run announcement-agent fetch-szse --start-date 2026-08-13 --end-date 2026-08-13 `
  --stock-code 300414 --requested-records 1 --page-limit 1 --live
powershell -ExecutionPolicy Bypass -File scripts/demo_api.ps1
powershell -ExecutionPolicy Bypass -File scripts/demo_streamlit.ps1
```

`llm-contract-full --live` 是唯一允许使用最小合同启动四类真实抽取的入口；普通
`process-live --live` 只接受已经通过的完整混合合同报告。

`run_demo.ps1` 等价于离线 demo。相同原件 content hash 重跑不创建新版本；相同
`content/prompt/schema/model/generation_config` fingerprint 会命中分析缓存，不再次读取 Replay。

人工复核使用不可覆盖版本：

```powershell
uv run announcement-agent review-export data/review/open.json
# 编辑 corrected_analysis 后
uv run announcement-agent review-import data/review/open.json
```

## 已实现范围

- 巨潮三市场 LIVE、fixture 多页分页契约、append-only raw provenance、确定性 manifest；2026-08-12
  已采集并解析 100 条真实候选，构建 40 条 AI 预标注评测集（dev/frozen_test 各 20 条、每类各 5 条）；
- HTTPS/逐跳 allowlist/MIME/magic/大小/SHA-256/同卷原子 CAS、限流/退避/熔断；
- PyMuPDF 原生逐页解析、低质/扫描检测和 `ocr=off` review 路由；
- 四类 Pydantic discriminated union、正文事实页码证据、Decimal/区间门控；
- Replay/DeepSeek LLM 边界、一次 failed-fields-only repair、确定性 rubric/quality/caps/方向；
- SQLite/Alembic、lease 恢复、single/batch/resume/export/review、100 条真实来源漏斗及离线工程复演；
- 盲输入、禁历史生成缓存、错误保留分母的正式 LIVE runner，以及独立 schema/分类/字段/数值/证据/评分评测器。
- Core gate 后的只读 FastAPI optional extra：health、公告/逐页证据、运行、模型调用统计、review
  队列和 RAG query；不在 HTTP 请求内执行抓取、模型调用或索引重建。
- 本机 Streamlit optional extra：总览、公告抽取/评分、逐页证据、RAG 和复核队列；UI 只允许
  loopback FastAPI，不直接导入数据库、数据源适配器或 LLM。
- 第二官方源深交所（SZSE）深圳市场完整 adapter：官方 POST JSON、一页 50 条、PDF 下载、SHA-256、
  CAS、原生逐页解析、限流/熔断和冻结 fixture；另保留上交所（SSE）metadata-only 回退。

## 实际限制与未通过指标

- 巨潮技术 contract 已通过低频面试样本验证，但 `robots.txt` 404/规则页 500 不等于商业授权；
  长期或商业采集仍需站点授权和法务复核。
- 上交所官方 metadata smoke 已通过；同环境访问官方静态 PDF 域得到带
  `X-Tengine-Error: denied by bot` 的 HTML。严格下载器按 MIME 拒绝，未持久化 cookie、未伪装身份、
  未绕过控制。`fetch-sse --metadata-only --live` 可运行发现链路，完整 PDF 回退尚未打通。
- 深交所于 2026-08-14 完成低频真实 smoke：发现 5 条，选取 1 条官方 PDF 后完成 MIME/magic、
  SHA-256/CAS 和 2/2 页原生文本解析。它只覆盖深圳市场，前端字段没有正式 API SLA，也不等于
  商业授权；详情见 `evals/reports/szse-source-contract-20260814.json`。
- DeepSeek `deepseek-v4-flash` 完整混合合同和四类真实端到端链路已通过；模型不参与最终评分，
  未通过的事实字段按一次 repair 上限降为 missing/manual review。
- 当前标签口径是“AI预标注评测集”，不是人工 gold 或专家共识。20 条 frozen_test 的真实 LIVE 指标：
  schema-valid `100%`、四类 Macro-F1 `1.000`、关键字段 micro P/R/F1 `85.6%/81.5%/83.5%`、
  数值正确率 `82.5%`、语义裁决后证据支持率 `91.1%`、不受支持事实/摘要率 `11.0%`。
  其中字段精确率、数值正确率和不受支持率未过设计门槛，主要失败集中在重大合同；尚未做人工复核、
  隔日复标、自然日期外部 holdout 和 10 条三次无缓存稳定性评测。
- OCR 执行与 Qdrant 未实现。可选 RAG 使用独立可重建 SQLite latest-view 索引、FTS5、固定提交
  `BAAI/bge-small-zh-v1.5`（512 维、CPU）和 RRF；引用绑定 source/version/page/text SHA-256。
  当前真实索引 534 页，20 条冻结自然语言查询的 Recall@5=`1.000`、MRR=`0.866`、metadata
  accuracy=`1.000`、citation precision=`0.889`、no-answer accuracy=`1.000`、history isolation=`1.000`。
  该小型 dev 查询集不是开放域 RAG、人工 gold 或生产质量保证；完整报告见
  `evals/reports/retrieval-v4.json`。RAG、Streamlit 和 FastAPI 均不阻断 Core `doctor`/offline demo。
- SQLite 只承诺本机单写者；不支持多 worker 或公网生产部署。
- 缓存命中会复核本地 PDF magic 与 SHA-256；当前没有周期性远端 ETag/Last-Modified 重验证，
  因而源站若在同一 URL 原地替换内容，需显式重新抓取策略后才能发现。
- `resume` 的过期 lease 已做数据库集成测试，尚未对真实进程强杀做多阶段 E2E 彩排。
- v7/v2（重大合同 schema、字段充分性门控和 RubricProposal）已完成 dev A/B，但没有晋级：对 20 条
  dev 的离线重算显示 schema-valid 从 `100%` 降为 `70%`，关键字段 F1 从 `82.6%` 降为 `68.6%`；
  因共享实验调用预算已耗尽且候选失败，10×3 稳定性未运行，自然日期 holdout 保持 pending。
  详情见 `evals/reports/candidate-v7-decision-20260813.json`，主线默认仍为 v6/v1。
- major-contract-only Prompt v8 已在同一 v2 schema、同一 5 条 dev、Flash、交错禁缓存条件下与
  v7 比较：关键字段 micro P/F1 `86.7%/74.3%→89.7%/75.4%`，recall 保持 `65.0%`，证据支持率
  `59.4%→61.3%`，unsupported rate `43.2%→38.9%`。但逐条仅 1 改善、1 退化、3 持平，样本小且
  正式门仍未过，因此 v8 保持实验候选，不替换默认 v6。见
  `evals/reports/major-contract-v8-dev-ab-20260814.json`。
- `deepseek-v4-pro` 已于 2026-08-14 通过精确模型完整合同，并在固定 v6/v1、同一 20 条 dev、
  无缓存条件下与 `deepseek-v4-flash` 比较。Pro 的 schema/Macro-F1 同为 `100%/1.0`，但关键
  字段 P/R/F1 为 `83.9%/78.5%/81.1%`，低于 Flash 的 `85.2%/80.2%/82.6%`；数值正确率
  `77.2%` 高于 `73.7%`，证据支持率仅小幅提高 `0.5` 个百分点。Pro 少 8 次调用，但供应商
  累计延迟高 `39%`，按 2026-08-14 官方 cache-miss 单价估算费用约为 Flash 的 `2.67` 倍。
  Pro 仍只通过 7 个正式 gate 中的 schema 与分类两项，故不晋级，默认继续使用 Flash。
  完整裁决见 `evals/reports/deepseek-v4-pro-vs-flash-dev-v1.json`。

## 真实 DeepSeek 验证（2026-08-12）

- exact provider/model：`deepseek/deepseek-v4-flash`；prompt v6 完整混合合同已通过，冻结时间
  `2026-08-12T16:35:56.648473+00:00`，`doctor` 显示 `llm_live=available`。
- 四类真实 CNINFO 公告均已完成 PDF 解析、规则分类、DeepSeek 抽取、逐字证据定位、Pydantic
  业务验证、rubric_v1 评分及 SQLite 持久化；34 个保留正文事实的 raw/evidence 均可定位。
- PDF 版式换行只通过确定性空白对齐找到候选位置；持久化前会替换为单页中的真实连续原字符，
  标点或文字有差异仍拒绝。
- 当前冻结结果：重大合同为 `eligible`；业绩预告、分红送转、股权变动因一次 repair 后仍有
  字段无法严格通过而进入 `manual_review`。这是 fail-closed 结果，不等于模型调用失败。
- 完整合同实际验证四类 schema、8,775-token 长输入、`finish_reason=length` 截断拒绝、401、
  usage/latency、temperature/top_p/thinking、单失败字段 repair 和报告脱敏；403/429/5xx/timeout
  使用 `MockTransport` 故障注入，未轰击供应商；真实 refusal 未诱导，报告明确标注未验证。
- 相同四条再次运行 `process-live --live` 时 `provider_calls=0`，不会重复下载或调用模型。
- 20 条 frozen_test 只运行一次，20/20 成功，29 次真实模型调用（含 9 次一次性字段修复）；
  输入 62,203 tokens、输出 19,000 tokens、供应商累计延迟 118,752ms。报告为
  `evals/reports/deepseek-frozen-quality-v6-adjudicated.json`；结论仅表示与 AI 预标注的一致性，
  不能外推为真实事实准确率或生产保证。
- 本项目仅用于面试演示与工程研究，不构成投资建议、收益预测或数据许可意见。

详细边界见 `docs/assumptions-and-limits.md`、`docs/sources-compliance.md` 和
`evals/reports/replay-engineering.json`、`evals/reports/cninfo-live-engineering-summary.json` 和
`evals/reports/deepseek-contract-live-v6.json`、`evals/dataset-card-ai-prelabel-v1.md` 和
`evals/reports/formal-quality-deepseek-v6.md`。
