# 测试报告（2026-08-14）

## 工程验收

- Python 3.11.7；`uv sync --frozen --extra dev` 通过。
- 空 SQLite 从零迁移到 `0004_experiment_execution`；现有真实库升级后 171 条 provider-call
  与 15 条 RubricProposal 审计行保持不变。
- `ruff check .`、strict `mypy app` 通过。
- `pytest -q`：209 passed，1 个显式 LIVE DeepSeek contract 默认跳过。
- `announcement-agent doctor`：`core_ok=true`。
- `announcement-agent demo --offline`：四类完成；重复运行 4/4 cache hit，Replay 读取为 0。

## 真实来源与模型

- 已处理 100 条真实 CNINFO 候选，四类各 25；原 PDF、来源响应、SHA-256、manifest、分页
  与断点恢复链路已保存。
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

## 可选 FTS5

- 从 Core 最新版本构建独立、可重建的 529 页索引。
- 冻结 10 条真实中文 query：Recall@5=1.0、MRR=1.0、metadata filter accuracy=1.0、
  原 v1 citation precision=45.5%，说明候选召回集中但不应把 top-5 全部展示为引用。v2 将
  top-5 候选用于 Recall/MRR、最终引用另做首位与版本去重选择；同一冻结集 citation precision
  为100%，Recall@5/MRR/filter accuracy 仍均为100%。该结果仅覆盖10条单事实查询。
- 该结果不是开放域 RAG 准确率；无来源与时点基准时拒绝“超预期/不及预期”。

## 未完成或不作声明

- 无人工 gold、隔日人工复标或专家一致性；所有正式质量数字仅是 AI 预标一致性。
- 无晋级候选的稳定性、自然日期 holdout；无 OCR 执行、Qdrant、Streamlit 或公网投产。
- 巨潮最小非商业技术样本不等于商业抓取或再分发授权。
