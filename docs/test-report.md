# 测试报告（2026-08-14）

## 工程验收

- Python 3.11.7；`uv sync --frozen --extra dev` 通过。
- 空 SQLite 从零迁移到 `0004_experiment_execution`；现有真实库升级后 171 条 provider-call
  与 15 条 RubricProposal 审计行保持不变。
- `ruff check .`、strict `mypy app` 通过。
- `pytest -q`：257 passed，1 个显式 LIVE DeepSeek contract 默认跳过。
- `announcement-agent doctor`：`core_ok=true`。
- `announcement-agent demo --offline`：四类完成；重复运行 4/4 cache hit，Replay 读取为 0。

## 真实来源与模型

- 已处理 100 条真实 CNINFO 候选，四类各 25；原 PDF、来源响应、SHA-256、manifest、分页
  与断点恢复链路已保存。
- 第二官方源 SZSE 已真实低频完成 metadata→官方 PDF→SHA-256/CAS→2/2 页原生解析；SSE
  保持 metadata-only，因为官方静态 PDF 域在本环境返回 bot-denied HTML，未绕过。
- exact `deepseek/deepseek-v4-flash` 的完整合同报告冻结于
  `evals/reports/deepseek-contract-live-v6.json`。
- 20 条 frozen_test 仅运行一次；AI 预标一致性结果：schema-valid 100%、Macro-F1 1.0、
  关键字段 P/R/F1 85.6%/81.5%/83.5%、数值 82.5%、证据支持 91.1%、unsupported 11.0%。
  关键字段精确率、数值和 unsupported gate 未通过。

## v7/v2 候选实验

- 已实现重大合同 v2、字段证据充分性门控、一次扩证与 RubricProposal。
- 20 条 dev 的 A/B 已进行无缓存真实 DeepSeek 调用，并在发现旧报告按臂复制指标后离线按记录
  重算；重算不增加 provider call。
- v7 相比 v6：schema-valid `70% vs 100%`，关键字段 F1 `68.6% vs 82.6%`，并多用
  21 次调用、53,070 input tokens、11,486 output tokens。因此 v7 未晋级，默认仍为 v6/v1。
- 多轮 challenge 曾使用彼此独立的进程内预算，append-only DB 合计 171 次实验 provider-call，
  超过预注册 120 次上限 51 次。这是流程失败，不删除也不隐藏。现已从数据库重建共享预算，后续
  调用绑定 execution_id，预算耗尽即拒绝。
- 因候选未晋级且预算耗尽，10×3 稳定性未运行；自然日期 holdout 为 pending。没有虚构结果。

## DeepSeek V4-Pro 模型对比

- `deepseek-v4-pro` 精确模型最小合同和四类完整合同均真实通过；响应模型未发生回退。
- 固定 `extract.evidence.v6`、`extraction.v1` 与相同 20 条 dev 后，Pro 对比 Flash：schema-valid
  `100% vs 100%`，Macro-F1 `1.0 vs 1.0`，关键字段 P/R/F1
  `83.9%/78.5%/81.1% vs 85.2%/80.2%/82.6%`，数值正确率 `77.2% vs 73.7%`，证据支持
  `67.8% vs 67.2%`，unsupported `34.5% vs 36.5%`。
- Pro 使用 26 次调用、72,393 input tokens、21,298 output tokens、170,193ms 供应商累计延迟；
  Flash 为 34 次、90,245、21,840、122,145ms。Pro 调用更少但累计延迟高 39%，按官方
  cache-miss 单价估算费用约 `2.67x`。
- 一条 Pro 输出最初因 repair 降级后暴露第二层跨字段冲突而失败；核心管线已修复为“不再调用模型、
  继续确定性降级并进入 manual_review”，并使用不可变模型响应离线重算，新增 provider call 为 0。
- Pro 仅通过 schema 与分类 gate，未达到整体门槛；默认仍为 `deepseek-v4-flash`。机器报告：
  `evals/reports/deepseek-v4-pro-vs-flash-dev-v1.json`。

## 可选 Hybrid RAG 与 Streamlit

- 从 Core 最新版本构建独立、可重建的 534 页索引；FTS5 bigram 与固定
  `BAAI/bge-small-zh-v1.5@7999e1d...` 512维 CPU 向量通过 RRF 融合，默认隔离历史版本。
- 首轮未门控 v3 的 Recall@5=0.889、citation precision=0.500、no-answer=0.000；报告保留未覆盖。
  加入双路一致门、短查询门和数字锚点引用重排后才生成下述 v4，未反向修改查询集。
- 冻结 20 条自然语言 query（18 answerable + 2 no-answer）：Recall@5=1.000、MRR=0.866、
  metadata filter accuracy=1.000、citation precision=0.889、no-answer accuracy=1.000、
  history isolation=1.000。报告为 `evals/reports/retrieval-v4.json`。
- “月球采矿合同”实测返回 `no_evidence`；精确分红金额问题引用正确公告第1页。没有来源与时点
  基准时仍拒绝“超预期/不及预期”。该结果不是开放域 RAG 或人工 gold 准确率。
- Streamlit/FastAPI 一键脚本已实测离线启动、健康检查和进程清理；UI 只读且仅接受 loopback API。

## 未完成或不作声明

- 无人工 gold、隔日人工复标或专家一致性；所有正式质量数字仅是 AI 预标一致性。
- 无晋级候选的稳定性、自然日期 holdout；无 OCR 执行、Qdrant 或公网投产。Streamlit 仅是
  本机单 worker 演示，不等于生产 UI。
- 巨潮最小非商业技术样本不等于商业抓取或再分发授权。
