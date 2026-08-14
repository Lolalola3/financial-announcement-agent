# 一周 MVP 演示手册

本演示只使用已冻结的本地公开公告、Replay fixture 和只读评测报告。默认流程不联网、
不读取 API key，也不会覆盖历史模型输出。

`run_demo.ps1` 只运行 Core 离线 demo；`run_showcase.ps1` 额外运行 doctor 与可选 FTS5 演示。

## 1. 五分钟核心演示

```powershell
uv sync --frozen --extra dev
uv run announcement-agent db-upgrade
uv run announcement-agent doctor
uv run announcement-agent demo --offline
uv run announcement-agent show
```

预期：`doctor.core_ok=true`；离线 demo 四类均完成；重复运行不会重复调用 Replay 模型。

## 2. 真实数据与模型证据

- 100 条真实 CNINFO 处理漏斗：`evals/reports/cninfo-live-engineering-summary.json`
- exact DeepSeek 合同：`evals/reports/deepseek-contract-live-v6.json`
- 20 条 frozen AI 预标一致性评测：
  `evals/reports/deepseek-frozen-quality-v6-adjudicated.json`
- v7 dev A/B 重算：`evals/reports/dev-ab-v7-20260813-r4-rescored.json`
- 候选裁决：`evals/reports/candidate-v7-decision-20260813.json`
- V4-Pro 与 V4-Flash dev 对比：`evals/reports/deepseek-v4-pro-vs-flash-dev-v1.json`

应明确说明：v7 未晋级，主线继续使用 v6/v1；指标是与 AI 预标的一致性，不是人工 gold、
专家共识或生产准确率。V4-Pro 虽通过完整模型合同，但关键字段质量和成本/延迟综合结果未达到
替换 V4-Flash 的门槛。

## 3. 可选 FTS5 演示

```powershell
uv run announcement-agent retrieval-build --tokenizer bigram
uv run announcement-agent retrieval-search "TCL华星 第8.6代 印刷OLED 洁净2包"
uv run announcement-agent retrieval-evaluate
```

索引来自 SQLite 中不可变的逐页文本，默认只含 latest version；引用绑定 source、version、页码
和 text SHA-256。没有带 `source` 与 `as_of` 的外部基准时，不回答“超预期/不及预期”。

## 4. 人工复核闭环

```powershell
uv run announcement-agent review-export data/review/open.json
# 编辑 corrected_analysis 后：
uv run announcement-agent review-import data/review/open.json
```

导入会创建新分析版本，不覆盖历史结果。

## 5. 不应现场声称的内容

- 不声称 v7 已通过稳定性或自然日期 holdout；它未晋级，相关 gate 为 pending/not run。
- 不声称 LLM 计算最终分数；模型只能提出证据绑定的有限语义 anchor，代码负责验证与计分。
- 不声称巨潮公开访问等于商业授权。
- 不声称 OCR、向量库、Streamlit 或公网投产已经完成。
