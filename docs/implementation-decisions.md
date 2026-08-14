# 实施裁决记录

## 2026-08-12：事实源冲突的严格解释

1. 用户阶段编号与 `implementation-plan.md` 的 Phase 编号不一致；按能力依赖顺序实施，
   不改变冻结架构。
2. 薄 FastAPI 虽出现在用户 Phase 4，但 `AGENTS.md` 和冻结设计要求 Day 5 Core gates
   通过后才能开始；因此它保持可关闭 extra，在 Core 通过前不实现。
3. `ValidationResult` 表格未列 `terminal_failed`，而同一 schema 的 `ScoreArtifact`、rubric
   action precedence 和解析终止错误均包含它；共享 `ScoreStatus` 采用严格超集，验证结果可表达
   终止失败。
4. schema 的概述文字把相关页缺失笼统描述为人工复核，而 `rubric_v1.yaml` 对
   `RELEVANT_PAGE_OMITTED`/`RELEVANT_PAGE_PARSE_FAILED` 明确规定 `insufficient_data`；评分状态
   以 rubric 唯一事实源为准。
5. 原题的“UA 伪装”按安全冻结稿解释为稳定、可识别、可配置联系信息的 UA，不伪造登录态
   或轮换浏览器指纹。
6. 原题的“大模型打分”按冻结稿解释为模型最多选择有证据的离散语义档位，最终 importance、
   quality、coverage、cap 和 impact strength 全部由代码计算。
7. `Deepseek-v4-flash` 在 exact model contract、generation config 和 `tested_at` 冻结前，
   LIVE 状态为 blocked；REPLAY 指标不得替代 LIVE 指标。

## 2026-08-12：外部闸门复核

1. 用户明确指出原题允许自行选择数据源并授权继续最小 LIVE 验证；巨潮发现、PDF 和全市场参数
   技术 contract 通过，因此保持巨潮主源，不再引入第二源扩大范围。
2. `category_rcjy` 实测是宽类，重大合同改为该 category 加全文关键词候选，最终仍由正文独立分类；
   源查询 category 永远不是 gold label。
3. 本地凭证中的 profile 默认写有 `deepseek-v4-pro`，但它不替代事实源指定的目标。
   `deepseek-v4-flash` 已在 2026-08-12 通过最小 JSON/classification contract，并精确回显模型 ID；
   无密钥报告记录 `tested_at/profile_hash`。四类 typed schema、长输入和 repair 等完整混合 suite
   已通过，LIVE profile 可用；REPLAY 仍是默认离线模式。
4. DeepSeek V4 thinking 默认 enabled，真实抽取曾因输出截断失败；按本地 profile 和官方 contract
   冻结 `thinking=disabled`、`max_tokens=8192`。证据不可定位仍 fail closed，不放宽证据门。

## 2026-08-14：v7/v2 候选裁决

1. `extract.evidence.v7`/`extraction.v2` 只作为 dev 候选，不覆盖 v6/v1；20 条 A/B 结果显示
   schema-valid 与字段召回显著下降，因此不晋级。
2. 重大合同 v2 保留 `terminated` 与代码派生 `contract_scope`；金额证据门同时接受原生中文和
   常见 PDF 乱码的语义视图，但引用仍保存原始连续 span，预算/总投资/授信仍拒绝。
3. RubricProposal 仅允许证据绑定的 scope、governance 和 direction 进入正式决策；materiality、
   certainty 仅审计；importance、quality、coverage、cap、impact 和最终分禁止由模型提供。
4. A/B 与 challenge 曾分别使用进程内预算，导致真实 append-only provider-call 合计超出共享
   120 次上限。历史行不删除；后续从 DB 汇总共享预算，并通过 execution_id 绑定具体运行。
5. 候选不晋级时，稳定性和自然 holdout 必须保持 not-run/pending；不得为了填表继续花费调用或
   用 Replay 数字替代 LIVE。
6. FTS5 是 Core gate 后的可选页级检索，不成为 doctor blocking 依赖；默认 latest view，历史版
   只有显式开启才进入索引。
