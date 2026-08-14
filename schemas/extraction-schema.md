# 金融公告结构化抽取 Schema v1

本文档冻结一周 MVP 的结构化输出契约。它描述字段语义、单位、证据和校验规则，不是模型提示词，也不包含业务实现。评分输入字段必须与 [`../config/rubric_v1.yaml`](../config/rubric_v1.yaml) 对齐。

## 1. 设计原则

1. 公告原文是不可信数据，只能作为抽取输入，不得触发工具、网络访问、文件写入或指令执行。
2. 每个公告正文事实字段必须保存原值、规范值和至少一条可定位页码证据；没有可靠证据时必须为 `null` 并说明缺失原因。有限的采集 provenance 使用 raw response 定位契约。
3. 数值使用十进制定点字符串表达，禁止用二进制浮点作为持久化事实。
4. 人民币金额统一为 CNY 元；外币保留原始 Decimal 和明确币种，不得静默换算。
5. 比例统一为 `0–1` 的十进制字符串；展示层可转换为百分数。
6. `0` 是有效值，不等于缺失。模型不得猜测、补全或利用外部常识填空。
7. 抽取、验证、评分和摘要是分离阶段；本 Schema 不接受模型直接产生最终分数。
8. `source_query_category` 只是采集弱标签，不能作为分类真值，也不能泄漏给分类提示词。

## 2. 顶层输出

每次分析产生不可覆盖的版本化对象：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---:|---|
| `schema_version` | string | 是 | 固定为 `extraction.v1`。 |
| `analysis_id` | string | 是 | 本次分析唯一标识。 |
| `announcement_version_id` | string | 是 | 指向不可变的公告内容版本。 |
| `announcement` | CommonAnnouncement | 是 | 公告公共事实。 |
| `predicted_category` | enum | 是 | 四类之一或 `other/ambiguous`。 |
| `category_evidence` | Evidence[] | 是 | 支持分类判断的原文证据；`other` 也需说明。 |
| `payload` | category payload/null | 条件 | 与 `predicted_category` 对应；`other/ambiguous` 时为 null。 |
| `summary_claims` | SummaryClaim[] | 是 | 只由已验证字段生成的逐句摘要。 |
| `validation` | ValidationResult | 是 | 规则校验、冲突和人工复核状态。 |
| `extraction_metadata` | ExtractionMetadata | 是 | 模型、提示词、输入和解析版本审计信息。 |

`predicted_category` 枚举：

- `earnings_forecast`：业绩预告及其修订。
- `major_contract`：重大合同、中标或框架协议；必须进一步区分约束力和发行人角色。
- `dividend_distribution`：利润分配、现金分红、送股或资本公积转增。
- `ownership_change`：MVP 仅覆盖股东增减持或权益比例变化。
- `other`：不属于上述范围，包括质押、回购和完整控制权变更专项公告。
- `ambiguous`：证据不足或多类冲突，进入人工复核。

## 3. 公共对象

### 3.1 `CommonAnnouncement`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---:|---|
| `source` | enum | 是 | `cninfo` 或明确命名的备用公开源。 |
| `source_announcement_id` | string | 是 | 源站逻辑身份。 |
| `source_url` | string | 是 | 元数据页或接口公开 URL。 |
| `pdf_url` | string | 是 | 通过白名单校验的原始 PDF URL。 |
| `issuer_name` | Fact[string] | 是 | PDF 正文中的发行人全称优先。 |
| `issuer_code` | Fact[string] | 是 | 六位证券代码；无法确认时为 null。 |
| `title` | Fact[string] | 是 | 公告正式标题。 |
| `publish_at` | SourceValue[datetime] | 是 | 源站发布时间，是采集 provenance，不是 PDF 正文事实。 |
| `sign_date` | Fact[date] | 是 | PDF 落款日期，是“内容事实”。 |
| `announcement_number` | Fact[string] | 否 | 正文公告编号。 |
| `source_query_category` | string/null | 否 | 采集 provenance，只作弱标签和采样审计。 |
| `content_sha256` | string | 是 | PDF 原件内容哈希。 |
| `revision_group_id` | string | 否 | 已确认或候选修订链组。 |
| `revision_relation` | enum | 是 | `none/confirmed_supersedes/candidate_supersedes/cancelled`。 |
| `supersedes_version_id` | string/null | 否 | 仅高置信修订关系才填写。 |
| `conflict_flags` | string[] | 是 | 元数据、正文或来源冲突原因码。 |

`source`、源 ID、URL、`publish_at`、查询弱标签和 hash 是有限的采集 provenance；它们必须能定位到 append-only raw manifest/response，但不伪造 PDF 页码。其余 `Fact` 均为公告正文事实，非空时必须带 PDF 页码和逐字证据。

事实权威顺序：PDF 正文决定发行人、公告编号和落款日期；源站元数据决定发布时间；官方交易所/巨潮源优先于聚合源。冲突必须保留，不得静默覆盖。

### 3.2 `Fact[T]`

所有可抽取事实统一使用以下包装：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---:|---|
| `value_raw` | string/null | 是 | 与公告一致的原始文本值。 |
| `value_normalized` | T/null | 是 | 按本文档归一化后的值。 |
| `unit` | string/null | 是 | 如 `CNY`、`CNY_yuan`、`ratio`、`share`、`share_per_10`。 |
| `evidence` | Evidence[] | 是 | 有值时至少一条。 |
| `missing_reason` | enum/null | 是 | 无值时必填；有值时为 null。 |
| `normalization_notes` | string[] | 是 | 单位换算、区间重排拒绝等审计信息。 |

`missing_reason` 枚举：

- `source_missing`：公告未披露或原始来源中不存在。
- `not_applicable`：字段不适用。
- `ambiguous`：存在多个不可裁决候选。
- `parser_missing`：相关页未可靠解析。
- `model_missing`：文本存在但抽取阶段未能给出合规值。
- `out_of_scope`：属于已知但不在 MVP 的子类型。

### 3.3 `SourceValue[T]` 与 `DerivedValue[T]`

`SourceValue[T]` 仅用于有限的采集 provenance，包含 `value_raw/value_normalized/source_record_path/raw_response_sha256`。`source_record_path` 是已保存 raw response 的 JSON Pointer；它不得代替公告正文证据。

`DerivedValue[T]` 仅用于代码派生结论，包含：

- `value`；
- `rule_id` 与规则版本；
- `input_field_paths`；
- `supporting_evidence_ids`；
- `derivation_notes`。

派生值不伪装成原文 `Fact`，也不得由 LLM 无规则自由填写。

### 3.4 `Evidence`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---:|---|
| `evidence_id` | string | 是 | 分析版本内唯一。 |
| `field_path` | string | 是 | JSON Pointer 风格字段路径。 |
| `page` | integer | 是 | PDF 页码，从 1 开始。 |
| `evidence_text` | string | 是 | 原文短句，不得改写。 |
| `bbox` | number[4]/null | 是 | `[x0,y0,x1,y1]`；仅在解析器可提供时填写。 |
| `text_extraction_method` | enum | 是 | `native_text/native_words/ocr_replay/ocr_extra`。 |
| `source_text_hash` | string | 是 | 标准化页文本或 token 序列哈希。 |
| `locatable` | boolean | 是 | 能否在相应页标准化文本/token 中定位。 |
| `sufficient` | boolean | 是 | 是否同时支持字段实体、值、单位和语义；仅可定位不等于充分。v1 缺省为 `true`，v2 由字段级策略验证。 |

`ocr_replay` 只表示离线缓存派生物；`ocr_extra` 仅在 PaddleOCR extra 已安装并通过 `doctor` 后允许产生。OCR 自身不必然降低质量，定位失败或 OCR 质量差才降低质量。

### 3.5 `SummaryClaim`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---:|---|
| `claim_id` | string | 是 | 唯一标识。 |
| `text` | string | 是 | 单句摘要。 |
| `supporting_field_paths` | string[] | 是 | 至少一个已验证字段。 |
| `evidence_ids` | string[] | 是 | 至少一个可定位证据。 |
| `contains_benchmark_comparison` | boolean | 是 | 是否涉及预期/基准比较。 |

若 `contains_benchmark_comparison=true`，必须同时存在带 `source` 和 `as_of` 的外部基准对象；MVP 默认不接入此对象，因此不得输出“超预期”“不及预期”等表述。

## 4. 类型 Payload

以下表中正文叶子字段使用 `Fact[T]`；复合对象只在叶子上包装 `Fact`，代码派生字段明确标为 `DerivedValue`。“评分关键”表示它参与 rubric 的 `required_for_score.groups`。

### 4.1 业绩预告 `EarningsForecastPayload`（深类）

| 字段 | 规范类型/单位 | 评分关键 | 说明 |
|---|---|---:|---|
| `period` | string | 是 | 报告期，如 `2025-H1`；保留公告原始期间。 |
| `primary_metric` | enum | 是 | `attributable_net_profit/net_profit_after_non_recurring_items/operating_revenue/other`。 |
| `forecast_lower` | decimal string/CNY_yuan | 是 | 主指标预计下界。 |
| `forecast_upper` | decimal string/CNY_yuan | 是 | 主指标预计上界。 |
| `currency_unit` | string | 是 | `CNY` 或明确 ISO-like 币种；未知为 null，不用 `other` 丢失币种。 |
| `yoy_lower` | decimal string/ratio | 是 | 同比下界，20% 存 `0.20`。 |
| `yoy_upper` | decimal string/ratio | 是 | 同比上界。 |
| `change_state` | enum | 是 | `increase/decrease/turn_to_profit/first_loss/turn_to_loss/loss_reduction/continued_loss/mixed/uncertain`。 |
| `change_reason` | string | 是 | 只抽取公告明确披露的原因，不增加因果。 |
| `accounting_status` | enum | 否 | `preliminary/unaudited/audited/unknown`。 |
| `prior_period_value` | decimal string/CNY_yuan | 否 | 仅公告明确披露时填写。 |
| `small_base_guard_reason` | DerivedValue[enum]/null | 否 | `stated_small_base/prior_denominator_nonpositive/crosses_zero/inconsistent_recalculation`。 |

业务规则：区间必须满足 `lower <= upper`，禁止静默交换；上年基数较小、基期非正、区间跨零或无法一致复算时，不用巨大同比直接分箱，转状态规则或人工复核。

### 4.2 重大合同 `MajorContractPayload`（深类）

| 字段 | 规范类型/单位 | 评分关键 | 说明 |
|---|---|---:|---|
| `issuer_role` | enum | 是 | `seller/buyer/partner/unclear`。 |
| `counterparty` | string | 是 | 合同对方规范名。 |
| `subject` | string | 是 | 合同标的/项目。 |
| `amount` | decimal string/original currency | 是 | 明确合同额；无法确定不得以预算或框架上限冒充。 |
| `currency` | ISO-like enum/string | 是 | `CNY/USD/EUR/other/unknown`。 |
| `revenue_ratio` | decimal string/ratio | 是 | 仅采用公告明确披露的最近年度经审计营收占比。 |
| `binding_status` | enum | 是 | `intention/framework/signed_pending/conditionally_effective/effective/in_performance/completed/unclear`。 |
| `effective_conditions` | list[string] | 是 | 一个 `Fact[list[string]]`；显式无先决条件可存空列表，但必须保留原句证据。 |
| `term` | string | 是 | 履约期/合同期限。 |
| `related_party` | enum | 是 | `yes/no/unclear`。 |
| `performance_uncertainty` | enum | 否 | `low/medium/high/unclear`，需证据。 |
| `materiality_basis` | DerivedValue[enum] | 否 | `revenue_ratio/absolute_amount_fallback/insufficient`，由代码派生。 |

`extraction.v2` 只扩展重大合同，不原地改写历史 `extraction.v1`：

- `binding_status` 增加 `terminated`，仅在正文明确终止、解除或取消合同时使用；
- 增加代码派生的 `contract_scope: DerivedValue[enum]`，取值为
  `single_contract/explicit_aggregate/multi_contract_unresolved/ambiguous`；
- `multi_contract_unresolved` 不得输出单一 `counterparty/subject/amount`；
- 预算、总投资、授信额度、采购上限和缺少合同金额语义的裸数字不得冒充 `amount`；
- v1 产物和缓存保持只读可解析；v2 使用独立 schema、prompt 和 fingerprint。

公告未披露 `revenue_ratio` 时，MVP 不抓取外部财务库补分母。只有明确金额时可以使用 rubric 中的绝对额回退，最高 75 分且降低可比性；两者均缺失则 `insufficient_data`。

### 4.3 分红送转 `DividendDistributionPayload`（窄类）

| 字段 | 规范类型/单位 | 评分关键 | 说明 |
|---|---|---:|---|
| `record_year` | string | 是 | 利润分配所属年度/期间。 |
| `base_shares` | decimal string/share | 是 | 分配基数。 |
| `cash_per_10` | decimal string/CNY_per_10_shares | 是 | 每 10 股现金额。 |
| `bonus_per_10` | decimal string/share_per_10 | 是 | 每 10 股送股数。 |
| `conversion_per_10` | decimal string/share_per_10 | 是 | 每 10 股转增数。 |
| `stage` | enum | 是 | `proposal/board_approved/shareholder_approved/implementation_announced/completed/cancelled/unclear`。 |
| `key_dates` | KeyDates | 是 | 复合对象；`record_date/ex_date/payment_date` 三个叶子分别为 `Fact[date]`，外层不再套 Fact。 |
| `tax_note` | string | 是 | 税前/税后和代扣说明。 |
| `distribution_scope` | string | 否 | 覆盖股份/排除股份说明。 |

本类只描述分配动作规模和确定性。没有公告时点股价则不算股息率；没有历史分红基准则不称提升或下降；现金、送股、转增不得合成“高送转利好”。

### 4.4 有限股权变动 `OwnershipChangePayload`（窄类）

| 字段 | 规范类型/单位 | 评分关键 | 说明 |
|---|---|---:|---|
| `holder` | string | 是 | 股东/一致行动人规范名。 |
| `holder_role` | enum | 是 | `controller/director_supervisor_executive/major_shareholder/other/unclear`。 |
| `action` | enum | 是 | `increase/decrease/equity_ratio_change/unclear`。 |
| `shares` | decimal string/share | 是 | 本次或计划变动股数，需标清语义。 |
| `ratio_before` | decimal string/ratio | 是 | 变动前持股比例。 |
| `ratio_after` | decimal string/ratio | 是 | 变动后持股比例。 |
| `change_ratio` | decimal string/ratio | 是 | 公告直接披露的变动比例；可与 before/after 二选一作为评分幅度依据。 |
| `method` | enum | 是 | `centralized_bidding/block_trade/agreement_transfer/other/unclear`。 |
| `price_or_range` | PriceRange | 是 | 复合对象；`lower/upper/currency` 叶子分别为 Fact，外层不套 Fact；未知不得填 0。 |
| `completion_status` | enum | 是 | `planned/in_progress/completed/terminated/unclear`。 |
| `threshold_crossing` | enum | 是 | `none/crosses_5_percent/control_change_possible/unclear`。 |
| `purpose_or_reason` | string | 否 | 仅公告明确披露的目的。 |

质押、回购以及完整控制权变更专项抽取不在本 Payload 范围，识别为 `other` 并保留通用摘要。增持/减持事实本身不自动赋正负方向。

## 5. 校验结果

`ValidationResult` 至少包含：

| 字段 | 类型 | 说明 |
|---|---|---|
| `schema_valid` | boolean | 类型与必填规则是否通过。 |
| `business_rules_valid` | boolean | 区间、单位、比例和类别规则是否通过。 |
| `evidence_valid` | boolean | 所有被采用事实能否定位。 |
| `score_coverage` | decimal string | 按 rubric 的字段权重计算，范围 0–1。 |
| `quality_score` | decimal string | 按 rubric 公式和 hard caps 计算；不是正确概率。 |
| `score_status` | enum | `eligible/manual_review/insufficient_data`。 |
| `error_codes` | string[] | 机器可执行原因码。 |
| `manual_review_reasons` | string[] | 人工可读原因。 |

关键门控：

- 关键证据不可定位：`quality_score=0`，不得评分。
- `score_coverage < 0.80`：不得评分。
- 数值/单位冲突、影响结论的修订关系不确定、复杂表格低置信或相关页覆盖不足：最高质量低于 `0.70`，进入 `manual_review`。
- 一次限定字段 repair 仍失败：停止自动修复，进入人工复核。
- 人工修正产生新的 analysis version，保留模型原输出和 diff。

## 6. 独立评分产物 `ScoreArtifact`

评分不是 extraction payload 的自由字段，而是引用已验证分析版本的独立、不可覆盖产物：

| 字段 | 类型 | 说明 |
|---|---|---|
| `score_artifact_id` | string | 唯一标识。 |
| `analysis_id` | string | 被评分的已验证分析版本。 |
| `rubric_version` | string | 固定规则版本。 |
| `component_decisions` | ComponentDecision[4] | 四组件各一项，不多不少。 |
| `coverage_decisions` | CoverageGroupDecision[] | 每个适用组的分母、命中与替代项。 |
| `score_coverage` | decimal string | 按 YAML 适用组权重计算。 |
| `quality_components` | object | 五个 0–1 分量及每项输入。 |
| `raw_quality_score` | decimal string | hard cap 前加权值。 |
| `cap_triggers` | CapTrigger[] | 所有命中的 cap、证据和 action。 |
| `final_quality_score` | decimal string | 取所有 cap 后的最终值。 |
| `score_status` | enum | `eligible/manual_review/insufficient_data/terminal_failed`。 |
| `importance` | decimal string/null | 仅 `eligible` 时由代码公式生成。 |
| `direction_decision` | DirectionDecision | 方向、规则/语义来源和证据；与 importance 分离。 |
| `impact_strength` | integer/null | 仅 eligible 时按 materiality 的 0/25/50/75/100 确定映射为 1–5。 |
| `calculation_trace_hash` | string | 规范化公式输入与中间结果哈希。 |

`ComponentDecision` 必须包含：

- `component`、`score`、`anchor_id` 和 YAML 路径；
- `decision_source=code_rule/llm_semantic_with_evidence/manual_override`；
- `rule_id`、`supporting_field_paths`、`supporting_evidence_ids`；
- 简短理由和可复演的规则输入。

`CoverageGroupDecision` 必须包含 `group_id/weight/applicable/applicability_rule_id/selected_alternative/field_paths/achieved/missing_reasons`。`ComponentDecision` 中 LLM 只能选择 YAML 已存在的离散 anchor，不能提交最终 importance、quality、coverage、cap 或 impact strength。

评分计算顺序固定为：验证字段与证据 → 解出适用 coverage 组 → 算 coverage → 算五项 raw quality → 所有 hard caps 取最小 → 按 action 优先级定状态 → eligible 时才计算 importance 与 impact strength。完整规则见 [`../config/rubric_v1.yaml`](../config/rubric_v1.yaml)。

## 7. `ExtractionMetadata`

必须记录但不得写入普通日志全文：

- `provider`、精确 `model_id`、可用时的模型 snapshot 和 `tested_at`；
- `temperature`、`top_p`、支持时的 `seed`；
- system/user prompt hash、prompt version、schema version；
- 输入文本 hash、覆盖页码、总页数、遗漏页范围和 `coverage_reason`；
- 原始模型 JSON artifact 引用、token、成本、延迟和调用状态；
- parser 版本、分类规则版本及 fixture/live 模式。

当前目标模型为 `Deepseek-v4-flash`，但尚无可用凭证，未完成真实 API contract suite。实施前必须冻结服务端实际接受的精确 model id、能力限制和测试日期；在此之前只允许 REPLAY fixture 验证编排，不得声称模型推理已实测。

## 8. Repair 契约

Repair 只能接收失败字段、错误码和允许引用的证据，返回失败字段子对象或 JSON Patch。已经通过验证的字段视为 immutable；repair 前后 diff 必须审计。禁止整份 JSON 自由重写，且最多自动 repair 一次。

## 9. Schema 与评分的边界

- Schema 输出事实、证据和可观察状态；[`rubric_v1.yaml`](../config/rubric_v1.yaml) 由代码消费并计算组件档位、`importance`、方向和强度。
- LLM 只可在 rubric 明确允许时，基于证据选择离散语义档位；输入组件仅允许 `0/25/50/75/100`。
- `importance` 只用于研究队列 triage，优先同类排序；不是收益预测，也不是跨类精确可比的 alpha。
- `direction` 与 `importance` 分离；无明确事实规则时为 `uncertain/mixed`。
