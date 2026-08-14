# AI Prelabel Annotation Guide v1

本指南用于 Codex 对 40 条真实公开公告进行盲 PDF 预标注。该集合统一称为
`AI-prelabel evaluation set`，不是人工 gold，也不是金融专家共识。当前仓库的 synthetic Replay
样本不是质量标签，不得用于宣称 LIVE 模型质量达到 gate。

## 标注顺序

1. 标注时只看不可变原始 PDF，不看源查询 category、系统预测、DeepSeek 输出或分数。
2. 标注四类之一、`other` 或 `ambiguous`；股权类只含增减持、协议转让和权益比例变化。
3. 每个非空正文事实记录原值、规范值、单位、1-based PDF 页码和最短充分逐字证据。
4. 缺失必须选 `source_missing/not_applicable/ambiguous/parser_missing/model_missing/out_of_scope`，
   不能填 0 或空字符串。
5. 金额用 Decimal；CNY 统一为元；比例统一为 0–1；区间两端分别标注且不交换。
6. 使用 `rubric_v1` 分别标四组件档位；direction 与 importance 分开。
7. 无带 source 和 as_of 的基准对象时禁止“超预期/不及预期”。

## 固定数值容差

- CNY 金额：规范化后绝对误差不超过 1 元。
- 比例：绝对误差不超过 0.0001。
- 股数与每 10 股：绝对误差不超过 0.0001 股。
- 日期：ISO 日期 exact match。
- 枚举、币种、证券代码：exact match。

## Evidence 与摘要

Evidence 必须能在对应页规范化文本/token 中定位并充分支持该字段。摘要逐 claim 标注字段路径和
evidence ID；新增实体、数字或公告未陈述的因果均为 unsupported。

## Split 与复标

真实 40 条 AI 预标按 `issuer + revision_group + normalized_template_family` 分组为 20 dev 和
20 frozen test，每类各 5。Frozen test 排除冻结前已查看过 DeepSeek 输出的公告，且只运行最终
一次，不据其结果调规则。AI 单标不报告 IAA；未完成人工复核时，报告必须同时披露标签来源和
循环自证、预训练污染及小样本限制。
