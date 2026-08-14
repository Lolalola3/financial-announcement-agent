# 评测与测试方案

## 1. 评测目标

评测针对整个工程系统，而不是只比较模型文风。需要分别回答：

1. 数据是否被稳定发现、下载、去重和恢复？
2. PDF 文本和相关页面是否被正确覆盖？
3. 类型、字段、单位和区间是否正确？
4. 每个公告正文事实是否由可定位页码原文支持，采集 provenance 是否能定位 raw response？
5. 评分是否忠实执行公开 rubric？
6. 模型重复运行是否发生关键事实或方向翻转？
7. 异常输入是否 fail closed，而不是静默生成结果？

## 2. 数据集口径

### 2.1 Coverage corpus

- 共 100 条，四类各 25；
- 先固定 manifest，再确定性抽样；
- 每家公司每类最多 2 条；
- 尽量覆盖沪、深、北，北交所不足记录 shortfall；
- 用于批量漏斗、失败桶、成本、时延和演示，不用于估计自然类别频率。
- 40 条 gold 从该 100 条中按分组规则固定选取，不额外计入样本总数。

### 2.2 Gold corpus

- 共 40 条：20 dev + 20 frozen test；
- 每个 split 尽量每类 5 条；
- 按 `issuer + revision_group + normalized_template_family` 分组切分；
- 标注者先只看原 PDF 和 annotation guide，封存标签后才运行系统；
- 至少 10 条隔日盲复标，记录 disagreement 和 adjudication；
- 如没有第二标注者，只报告单标/隔日复标限制，不报告 inter-annotator agreement。

### 2.3 Natural holdout

- 与 coverage/gold 的日期窗完全不重叠；
- 先冻结一个完整交易日，按源站自然顺序纳入全市场返回记录；不足 20 条时只按完整自然日向前扩窗，直到总数不少于 20，并保留最终窗口内全部记录；
- 保持自然市场和类型分布；
- 只评价 E2E 成功率、失败桶和分布，不冒充字段金标。

### 2.4 Stability set

- 至少 10 条，从 dev 或非 gold coverage 中选择，包括歧义标题、长文、表格、低质文本和修订公告；不得包含 frozen test；
- LIVE 模型在固定输入下运行 3 次；
- Replay 另测工程确定性，但不计入模型稳定性。

Corpus 关系固定如下：

| Corpus | 与其他集合关系 | 主要用途 |
|---|---|---|
| Coverage 100 | 母集合，包含 gold 40 | 批量工程漏斗、成本、失败桶 |
| Gold dev 20 | Coverage 子集 | prompt/rule/dev 调整 |
| Gold frozen test 20 | Coverage 子集；与 dev 按组隔离 | 最终字段、证据和评分评测一次 |
| Stability ≥10 | dev 或非 gold coverage 子集；排除 frozen test | LIVE 重跑方差 |
| Natural holdout ≥20 | 与 Coverage/Gold 日期窗不重叠 | 自然流水线成功率和分布 |

## 3. 标注规范

实施时创建 `evals/annotation-guide.md` 和版本化标注文件。标注内容：

- `gold_category`；
- 公共字段与对应 type payload；
- raw/normalized/unit；
- source page 与最短充分 evidence；
- missing reason；
- rubric 四组件离散档位与依据；
- direction、target dimension、impact strength；
- 支持/不支持的摘要 claim；
- 歧义、冲突、修订和 out-of-scope 标记。

禁止把 `source_query_category`、gold label 或人工评分放进模型输入。

四类 gold 上，系统输出 `other` 或 `ambiguous` 均视为该 gold 类别的 false negative，并另报 abstention rate；不得从四类 Macro-F1 分母中排除。Natural holdout 的 out-of-scope/ambiguous 分布单列，不与四类 gold F1 混算。

## 4. 匹配规则

| 字段 | 评测方式 |
|---|---|
| 分类/枚举 | exact match |
| 日期 | ISO 日期 exact match；publish_at 与 sign_date 分开 |
| 股票/发行人 | 证券代码优先；规范名为辅 |
| 金额 | Decimal + currency/unit 归一后比较 |
| 比例 | 内部 0–1 Decimal；公开固定容差 |
| 区间 | lower/upper 两端分别比较，且 lower≤upper |
| 每10股 | cash/bonus/conversion 分字段比较 |
| 证据 | 页码存在、规范化文本可定位、人工判断是否充分支持 |
| 摘要 | 逐 claim 判断实体/数字/因果是否有字段与证据映射 |

数值容差需在 annotation guide 中按字段类型冻结，不能为 test 临时放宽。所有指标同时报告 micro、macro、per-class、per-field、分母、原始计数和失败样例。

## 5. 工程 gates

以下是小样本工程目标，不是统计保证：

| 指标 | 目标 |
|---|---:|
| 最终 schema-valid rate | ≥ 98% |
| 四类 classification Macro-F1 | ≥ 0.85 |
| 关键字段 Precision | ≥ 0.90 |
| 关键字段 Recall | ≥ 0.80 |
| 数值归一化正确率 | ≥ 0.90 |
| Evidence support rate | ≥ 0.90 |
| Unsupported-fact rate | ≤ 0.05 |
| Offline eligible E2E success | ≥ 0.90 |

报告二项比例的 Wilson 区间和原始计数。未达标时如实列为缺口，只能在 dev 上修复；frozen test 不重标、不调阈值、不重跑选择最佳结果。

`eligible` 必须预先定义：源文件成功下载且未触发加密/损坏/硬资源上限。系统仍需报告所有 100 条的完整漏斗：

```text
discovered → download_attempted → downloaded → eligible
→ completed / manual_review / insufficient_data / terminal_failed
```

指标分母与运行模式冻结为：

| 指标 | Corpus/分母 | 模式 |
|---|---|---|
| Schema-valid | Gold frozen test 的全部 20 条；一次 repair 后最终输出 | LIVE；无凭证时只报 blocked，不用 REPLAY 代替 |
| Classification Macro-F1 | Gold frozen test 四类全部样本；abstention 计 FN | LIVE |
| 关键字段 P/R、数值、证据、unsupported fact | Gold frozen test 的适用 gold 字段/claims | LIVE |
| Offline eligible E2E | Coverage 100 中预注册的 eligible 文档 | REPLAY/offline |
| 自然 E2E/失败桶 | Natural holdout 全部 manifest 记录 | source LIVE + LLM 模式分栏 |
| 模型稳定性 | Stability set 每条三次 | LIVE only |

没有可用模型凭证时只允许验证 REPLAY 工程项；所有 LIVE 模型质量 gate 明确标为 P0 blocked，不能用 fixture 达标数字替代。

## 6. 评分评测

人工依据同一个版本化 rubric 独立标注四个组件档位。评价：

- 每组件 exact agreement；
- 每组件 ±1 档 agreement；
- weighted kappa；
- 同类公告 importance 排序的 Spearman；
- direction exact 与 direction flip；
- score coverage 和不给分决策是否一致。
- `ScoreArtifact` 的 anchor、decision source、字段/证据 ID、coverage group、cap trigger 和计算顺序是否完整可复演。

如果只有单标注者，结论称为 `rubric implementation agreement`，不能称为金融专家共识。不得用 T+1 涨跌作为评分真值。

## 7. 重跑稳定性

对 stability set 的 3 次 LIVE 运行报告：

- 关键字段 flip rate；
- 非关键字段 flip rate；
- direction flip count；
- 每个组件 max-min；
- 最终 importance 标准差；
- repair 触发率；
- schema-invalid/refusal/timeout 次数。

任何关键字段或 direction 翻转都进入 review，不以平均值掩盖。Provider 不保证 bitwise determinism时，结论只能是可审计和统计稳定性，不能声称完全可复现。

## 8. 测试矩阵

### 8.1 Unit

- 中文金额、万元/亿元、负数、百分比和 Decimal；
- 区间、上下界、null≠0；
- 扭亏/首亏/续亏/减亏；
- 每10股现金/送/转；
- 修订链接和 title normalization；
- rubric 五档、coverage group/one-of/not-applicable、quality component/caps/action 顺序；
- request fingerprint、cache key 和 error code。

### 8.2 Property/Metamorphic

- 元与万元等价换算结果一致；
- 百分数显示与内部0–1等价；
- 交换区间上下界必须拒绝；
- 空字段不能通过序列化变成0/空字符串；
- 同 content/prompt/schema/model/config 产生相同缓存键；
- 添加无关页不应改变已定位关键事实。

### 8.3 Source contract

- 巨潮正常响应、空页、分页、字段缺失；
- 403、429、5xx、timeout 和 Retry-After；
- PDF 404、重定向、MIME mismatch；
- 降级源字段映射；
- manifest hash 和幂等重跑。

常规 CI 仅用冻结 fixture；少量 LIVE source smoke 必须显式开启且限流，不进入普通测试。

### 8.4 PDF corpus

- 原生文本；
- 扫描图片；
- 原生/扫描混合；
- 简单表格、复杂跨页表；
- 字体乱码/空文本层；
- 加密、损坏、超大和超长；
- 同页重复文本与页眉页脚。

### 8.5 LLM contract

- 合法 JSON；
- 非 JSON、截断、额外字段、缺字段；
- refusal；
- 失败字段 repair；
- 401/403/429/5xx/timeout；
- usage/token/latency；
- request/response fixture 脱敏；
- Deepseek-v4-flash exact model ID 与参数兼容性。

### 8.6 Security

- 伪 PDF/HTML；
- 非 allowlist redirect；
- 超大文件/页/像素；
- 文档内 prompt injection；
- 隐藏链接、附件或脚本不执行；
- 日志、fixture 和异常中不泄漏 key/Cookie/raw prompt；
- 任意本地上传默认拒绝云处理。

### 8.7 Integration/E2E

- single、batch、resume；
- 进程崩溃与过期 lease 回收；
- 文件原子提交与 DB 状态一致；
- 熔断和下一 run 回切；
- 一次 repair 后停止；
- review bundle 导出/导入产生新 analysis version；
- offline demo 无网络无key；
- 缓存命中不重复模型调用。

## 9. 可选检索评测

只有实现 FTS/RAG 时才启用：

- 建立 10–20 条中文 query set；
- 测 Recall@5、MRR、metadata filter 正确率和 citation precision；
- 默认查询 latest view，历史修订需显式请求；
- “超预期”问题在无基准数据时必须拒答或建议改问“同比增长/扭亏”。

## 10. 报告结构

最终测试报告至少包含：

1. 代码、schema、prompt、rubric、parser、model 与数据 manifest 版本；
2. REPLAY/LIVE/source smoke 分栏；
3. Corpus 和 split 说明；
4. 全100条流水线漏斗；
5. 指标、原始计数、Wilson 区间和 per-field 表；
6. 稳定性与失败桶；
7. 成本、token 和 p50/p95 时延；
8. 未达 gate 项和实际修复；
9. 单标、小样本、预训练污染和源站变化限制；
10. 代表性成功与失败案例，禁止只展示 cherry-picked 成功记录。
