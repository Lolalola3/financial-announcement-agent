# DeepSeek v6 正式质量评测

## 结论

`deepseek/deepseek-v4-flash` 在 20 条冻结 AI 预标注公告上完成 20/20 schema-valid 输出，四类分类 Macro-F1 为 1.000。关键字段召回和证据支持通过预设门槛；关键字段精确率、数值正确率和不受支持事实/摘要率未通过。本结果是“与 AI 预标注的一致性”，不是人工事实准确率、专家共识或生产保证。

## 冻结身份

- LIVE run：`dc80289e-5ae8-4f7b-a795-cd35f0c70e12`。
- 模型：`deepseek-v4-flash`；合同冻结时间 `2026-08-12T16:35:56.648473Z`。
- prompt：`extract.evidence.v6`，hash `9ffcb31ba1c7cecfa72b22137bebf408095f8da760027e60b94d0e99baf88d5e`。
- schema：`extraction.v1`，hash `e55cbec11605db787a826812e2d6a749b6365d06f545005cc5ad0cc140ab4ca5`。
- rubric：`rubric_v1`，hash `f36dcc075bb9162f47a2bba1a586508ea64afcbb64f4f3b5edcd6fd8b543a4d3`。
- split SHA-256：`8cdda032b628cfc492a1e7341feebd9936f8c8d9bded641cfd151c0b6c72f5c1`。
- prediction SHA-256：`b8138572f82440fd3d10e77a39fd95824f94f3de4800affd9f87ae2fa06ebd5e`。
- 20 条只运行一次；29 次真实 provider 调用，其中 9 次一次性字段 repair；输入 62,203 tokens、输出 19,000 tokens、累计 provider latency 118,752ms。

## 正式指标

| 指标 | 结果 | 95% Wilson | 门槛 | 裁决 |
|---|---:|---:|---:|---|
| Schema-valid | 20/20 = 100.0% | 83.9%–100.0% | ≥98% | 通过 |
| 分类 Macro-F1 | 1.000 | 每类 5 TP、0 FP、0 FN | ≥0.85 | 通过 |
| 关键字段 micro precision | 137/(137+23) = 85.6% | 79.4%–90.2% | ≥90% | 未通过 |
| 关键字段 micro recall | 137/(137+31) = 81.5% | 75.0%–86.7% | ≥80% | 通过 |
| 关键字段 micro F1 | 83.5% | — | 报告项 | — |
| 数值正确率 | 47/57 = 82.5% | 70.6%–90.2% | ≥90% | 未通过 |
| 证据支持率 | 164/180 = 91.1% | 86.0%–94.5% | ≥90% | 通过 |
| 不受支持事实/摘要率 | 22/200 = 11.0% | 7.4%–16.1% | ≤5% | 未通过 |
| Abstention | 0/20 = 0% | 0%–16.1% | 报告项 | — |

证据支持率采用预测后、不可变 span 绑定的 AI 语义裁决。若只做参考 span 的 exact/substring 匹配，结果为 142/180 = 78.9%；该诊断值会误伤合法替代证据，因此不作为正式证据支持率。

## 分类与字段诊断

- 四类各 5 条，均为 TP，无 abstention 或运行错误。
- 关键字段 micro P/R/F1 为 85.6%/81.5%/83.5%。分类型 F1：业绩预告 97.1%、重大合同 50.7%、分红送转 88.2%、股权变动 93.9%。
- 重大合同是主要失败源：`amount` F1 22.2%、`binding_status` 40.0%、`effective_conditions` 0%、`subject` 20.0%。典型错误是把总预算当单合同金额、从单位缺失的表格片段换算金额、把“签署了”当待生效、把终止映射为 completed，以及把多合同汇总抽成单个合同。
- 分红的 bonus/conversion 缺失造成召回损失；股权变动的 threshold crossing 有漏抽，但金额/比例等主要数值整体较稳。

## 评分一致性

四组件 exact agreement：materiality 85%、certainty 75%、scope 85%、governance relevance 30%；±1 anchor 分别为 90%、100%、90%、80%。Quadratic weighted kappa 分别为 0.918、0.850、-0.296、-0.101。方向 exact 为 30%，但没有 positive↔negative 翻转。评分结论只表示确定性 rubric 实现与 AI anchor 的一致性，未设通过门槛。

## 复现与审计

- 机器可读正式报告：`evals/reports/deepseek-frozen-quality-v6-adjudicated.json`。
- 原始一次运行汇总：`evals/reports/deepseek-frozen-live-summary-v6.json`。
- 不含语义裁决的 baseline：`evals/reports/deepseek-frozen-quality-v6.json`。
- 预测：`evals/predictions/deepseek-frozen-live-v6.jsonl`；包含结构化短证据，不包含 API key、cookie、原始 prompt 或公告全文。
- 完整模型合同：`evals/reports/deepseek-contract-live-v6.json`。

复算命令：

```powershell
uv run announcement-agent score-quality `
  --prediction evals/predictions/deepseek-frozen-live-v6.jsonl `
  --split frozen_test `
  --evidence-adjudication evals/ai_prelabel/evidence_adjudication_frozen_v1.json `
  --output evals/reports/deepseek-frozen-quality-v6-adjudicated.json
```

## 未完成项

本轮没有人工复核、隔日盲复标、自然日期外部 holdout 或 10 条×3 次无缓存稳定性测试。四类 frozen 各 5 条，Wilson 区间显示小样本不确定性较大；不得把本结果外推为生产性能。
