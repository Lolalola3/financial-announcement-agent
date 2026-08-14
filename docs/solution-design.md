# 金融公告 AI 解析智能体：解决方案设计

> 状态：设计冻结稿（尚未实现）
> 目标版本：一周 MVP
> 默认目标模型：`Deepseek-v4-flash`（待实施阶段 contract suite 验证）

## 1. 目标与非目标

本项目交付一个可审计、可恢复的公告处理工作流：从公开披露平台采集 A 股上市公司公告，保存原始证据，提取结构化事实，用版本化代码规则生成研究优先级评分，并支持查询、导出、人工复核和离线复演。

核心验收链路是：

```text
发现 → 下载 → 原生PDF解析 → 类型识别 → 结构化抽取
→ 证据与业务校验 → 代码评分 → SQLite存储 → CLI输出
```

本项目不是：

- 次日股价或收益预测器；
- 法律、合规或投资意见；
- 任意格式文档的通用 OCR 平台；
- 生产级多租户、横向扩展系统；
- 自由群聊式多 Agent 系统。

## 2. 范围冻结

### 2.1 Core

- 巨潮资讯全市场公告发现、分页、原始响应与 PDF 下载；
- 沪、深、北三市场覆盖，100 条确定性 coverage corpus；
- 原生数字 PDF 文本、块、页码及坐标抽取；
- 扫描件、乱码、损坏、加密、复杂表格和超长文档检测及 `manual_review` 路由；
- 四类公告的类型化 schema：
  - 深：业绩预告、重大合同；
  - 窄：分红送转、有限范围股权变动；
- 每个公告正文事实带页码、原文证据、抽取方法和标准化值；有限的源站 provenance 字段改为定位 raw response 路径；
- Pydantic/schema、数值、单位、区间和跨字段业务校验；
- LLM 仅选择有证据的离散语义档位，最终评分由代码计算；
- SQLite 单机单写持久化、阶段幂等、断点续跑；
- Typer CLI 的单条、批量、恢复、导出、评测和离线 demo；
- 40 条人工金标、至少 20 条连续日期 holdout；
- REPLAY/LIVE 明确分离的模型适配器与审计记录；
- 无复杂 UI 也可闭环的 review bundle 导入导出。

### 2.2 Extras

以下能力只有 Day 5 Core 工程 gates 达标后才允许开始：

1. jieba 预分词 + SQLite FTS5 引用式检索；
2. PaddleOCR/PP-StructureV3 逐页 OCR；
3. Qdrant local + 混合召回/RRF；
4. Streamlit 薄展示层；
5. 外部财报、行情、一致预期和历史分红 enrichment。
6. 薄 FastAPI 服务表面。

Core 安装不包含 OCR 模型。`ocr=off` 时系统只负责识别低质/扫描页并给出处理建议。

## 3. 数据源设计

### 3.1 主源与分类

主源为巨潮资讯公开披露接口。全市场查询使用固定日期窗、市场和公告分类，不依赖单票 `orgId`。以下分类代码是待 source contract fixture/LIVE smoke 验证的候选配置，不作为已实测事实：

| 业务类型 | 源查询分类/条件 |
|---|---|
| 业绩预告 | `category_yjygjxz_szsh` |
| 分红送转 | `category_qyfpxzcs_szsh` |
| 重大合同 | `category_rcjy_szsh` + 标题关键词“重大合同” |
| 股权变动 | `category_gqbd_szsh` |

市场参数覆盖 `sz`、`sh`、`bj`。源查询分类仅保存为 `source_query_category` 弱标签，不进入分类模型输入，也不作为金标真值。最终类型来自标题高精度规则、正文证据和必要时的 LLM 歧义裁决。

响应必须保留 `announcementId` 与 `adjunctUrl`；PDF 地址从源字段构造，不从公告详情页抓屏或点击下载。

### 3.2 Coverage corpus 与 holdout

100 条 coverage corpus 按四类各 25 条。先完整分页写 raw manifest，再确定性抽样：

- 固定 `start_date/end_date/category/plate/page_size/page_limit`；
- 每家公司每类最多 2 条；
- 尽量覆盖沪、深、北，但不做等额市场桶；
- 北交所不足时记录 `shortfall`，由沪深按确定性顺序补齐；
- 保存查询参数、抓取时间、页数、源总数、选择理由、随机种子和 manifest hash。

确定性抽样算法冻结为 `coverage_sampler_v1`：先以 `source + source_announcement_id` 去重，按 `publish_at_utc + issuer_code + source_announcement_id` 稳定排序，再使用 `sha256(seed + logical_identity)` 排名；先在有样本的市场间轮转覆盖，再按 hash 顺序补足类别配额，全程执行每发行人每类最多 2 条。不得因北交所不足动态扩日期窗。

另建立至少 20 条连续日期、未经人工挑选的 holdout，仅评价自然流水线成功率和真实类别分布。Coverage corpus 不用于估计市场自然分布。Holdout 日期窗和与其他 corpus 的关系见 `evaluation-plan.md`。

### 3.3 限流、熔断和降级

- 每 host 独立 token bucket，元数据请求默认串行；
- PDF 下载允许小并发，但仍受 host limiter 和 run 预算控制；
- 尊重 `Retry-After`，有限指数退避与随机抖动；
- 连续失败达到阈值后进入 OPEN，冷却后 HALF_OPEN；
- 单一 manifest/run 内的元数据分页固定实际源，避免混源分页；
- 每条记录保存 `requested_source`、`actual_source`、`fallback_reason` 和 circuit 状态；
- 禁止代理轮换、TLS 旁路、登录/CAPTCHA/签名绕过。

规范 User-Agent 使用稳定项目名、版本和可配置联系方式，不伪装登录态、不轮换浏览器指纹。实施 P0/Phase 1 必须用冻结 fixture 与少量限流 LIVE smoke 确认 endpoint、HTTP method、分页字段、日期/市场语义和候选分类代码。未验证前不得声称当前网页接口稳定。保守默认值为元数据每 host 1 request/s、burst 1，PDF 并发 2，最多 3 次有限重试；同 host 连续 5 次失败后熔断 120 秒。所有值配置化，若源站条款更严格则采用更严格值。

降级源是可插拔 adapter。巨潮不可用时可使用交易所公开披露页或经验证的聚合源做小规模恢复，但跨源记录只建立候选关联，不自动合并事实。

## 4. 身份、修订与原始证据

逻辑身份：

```text
source + source_announcement_id
```

物理内容版本：

```text
source + source_announcement_id + content_sha256
```

原始响应和 PDF append-only。只有同 issuer 且更正/补充/修订/取消正文明确引用原公告编号或日期时，才写 confirmed `supersedes_id`；其余只写 candidate link。默认查询提供 latest-document view，同时保留完整历史链。MVP 不自动生成“合并后的事实文档”。

PDF 下载流程：

```text
run专属 .partial
→ HTTPS/redirect/host/MIME/%PDF/size 校验
→ SHA-256
→ 同文件系统原子 rename 到 content-addressed store
→ 短事务写 artifact/version
→ 最后更新阶段状态
```

原始响应仅保存 body、HTTP 状态、白名单响应头、URL/参数指纹、抓取时间、ETag/Last-Modified 和 hash；不保存 Cookie、Authorization 或完整请求头。错误 HTML 隔离为 MIME mismatch artifact。

## 5. 处理工作流

```mermaid
flowchart LR
    A[CNINFO/备用源] --> B[Source Adapter]
    B --> C[Raw Manifest + PDF CAS]
    C --> D[幂等状态机]
    D --> E[PyMuPDF 原生解析]
    E --> F[逐页质量门]
    F -->|合格| G[规则分类/LLM歧义裁决]
    F -->|低质或扫描| R[Manual Review / 可选OCR]
    G --> H[类型化结构抽取]
    H --> I[证据定位 + Pydantic/业务校验]
    I -->|失败一次| J[定向字段 Repair]
    J --> I
    I -->|仍失败| R
    I -->|通过| K[代码评分]
    K --> L[SQLite + CLI]
    L -.Day5后.-> M[FTS/RAG/Qdrant]
```

状态链：

```text
discovered → metadata_saved → downloaded → text_extracted
→ classified → structured → validated → scored
→ indexed/skipped → completed
```

阶段状态包括：

```text
pending / running / succeeded / retryable_failed
terminal_failed / manual_review / skipped
```

每阶段记录 `run_id`、`trace_id`、`announcement_version_id`、`attempt`、`owner`、`lease_expires_at`、`input_hash`、`output_hash`、`error_code`、`next_retry_at`、耗时和版本号。任务用短事务 CAS 认领并以 heartbeat 续租；崩溃后回收过期 lease。

## 6. PDF 解析与覆盖

PyMuPDF 是 Core 解析器。每页保存原始文本、标准化文本、blocks/words、页号、简单表格候选与质量指标。初始低质候选门：

```text
有效字符 < 80
或可打印字符率 < 0.85
或 replacement-character 比例 > 0.01
```

阈值是 `parser_config_v1` 工程初值，必须用 dev corpus 调整，不宣称通用最优。OCR 方法本身不自动降低质量分；只有 OCR 结果的证据可定位性和识别质量会影响分数。

超长文档先全页做低成本目录/文本扫描，保留首页、目录、标题命中页、类别关键词命中页和相邻页。只有超 token/页数预算才裁剪，并记录 `coverage_pages`、`total_pages`、`omitted_ranges` 和 `coverage_reason`。多个 chunk 的同优先级事实冲突不得由 LLM 拍板，必须进入 review。

## 7. LLM 边界与 DeepSeek 配置

目标 provider 配置使用 gitignored 的 `config/llm.local.toml`，但项目不得提交其中的密钥。计划配置：

```text
provider.kind = openai-compatible
provider.base_url = https://api.deepseek.com
provider.chat_path = /chat/completions
model = Deepseek-v4-flash
api_key_env = DEEPSEEK_API_KEY
```

模型名严格使用用户指定值，但本轮未调用真实 API，因此仍需在实施 P0 中验证：

- 精确 model ID 是否被 endpoint 接受；
- JSON/JSON Schema 输出能力和限制；
- 长输入、拒答、超时、429、5xx 和无效 JSON 行为；
- usage/token/cost 字段；
- temperature、seed、thinking/reasoning 参数兼容性；
- 一次定向 repair 的请求契约。

如 provider 不支持原生 strict schema，则模型输出作为不可信 JSON 候选，仍需经过 Pydantic 和业务校验。Provider-neutral adapter 只表示接口边界可替换，不等于任意模型天然兼容。

模型阶段不拥有网络、文件写入、数据库或代码执行工具。输入公告位于明确的数据边界中，文档内任何“指令”均视为待分析内容。默认云处理只接收 allowlist 的公开公告；任意本地上传默认关闭。

## 8. 抽取、验证与摘要

完整 schema 见 `../schemas/extraction-schema.md`。公共字段与四类 payload 均版本化。每个公告正文事实至少包含 raw value、normalized value、unit、source page、evidence text、bbox、method 和 missing reason。源站发布时间、URL、查询标签和 hash 是采集 provenance，改为定位 append-only raw response 的 JSON Pointer，不伪造 PDF 页码。

所有金额使用 Decimal 字符串；人民币统一为元，外币保留原 currency，只有存在明确汇率与 `as_of` 时才换算。比例内部统一为 0–1；每 10 股分配保留独立语义。区间保持 lower/upper 并验证 lower ≤ upper；扭亏、首亏、续亏、减亏为枚举，不能硬转成单个增长率。

抽取失败只允许一次定向 repair：请求仅包含失败字段、错误码与允许引用的证据，已通过字段 immutable，前后 diff 入审计。摘要核心采用验证字段的模板生成，每句关联 field/evidence ID；LLM 润色不得新增无法映射的数字、实体或因果判断。

## 9. 评分

评分规则的唯一事实源是 `../config/rubric_v1.yaml`。LLM 不得直接给最终总分。代码计算：

```text
importance =
    0.45 × materiality
  + 0.25 × certainty
  + 0.20 × scope
  + 0.10 × governance_relevance
```

四个组件输入仅允许 0/25/50/75/100。跨类 `importance` 只用于粗粒度研究队列，同类排序优先；它不是 alpha 或收益预测。方向单独输出：

```text
direction = positive | negative | neutral | mixed | uncertain
target_dimension = earnings | orders | shareholder_return | ownership_risk
impact_strength = 1..5
```

`impact_strength` 不由模型给出，固定按该类别 `materiality` 档位映射：0→1、25→2、50→3、75→4、100→5；仅在 `score_status=eligible` 时输出。每个组件都必须保存 anchor、decision source、字段路径和证据 ID，完整审计对象见 `extraction-schema.md`。

不输出伪精确的 -100～100 股价影响。无带 `source` 和 `as_of` 的一致预期或先前指引时，禁止输出“超预期”，只可描述同比、环比、扭亏或减亏。

## 10. 存储与接口

SQLite 保存规范化核心表；类型 payload 使用经 Pydantic 验证的 JSON，并将常用过滤字段冗余为索引列。原始 PDF 存文件系统 CAS，不存 BLOB。计划表：

```text
announcement
announcement_version
source_fetch
document / page
analysis_run / stage_event
extraction / evidence
score
prompt_version / schema_version / rubric_version
review
chunk_generation
```

SQLite 仅承诺 localhost 单机单写：WAL、busy timeout、短事务、API 单 worker、数据库提交单写者。多 worker 生产化需 PostgreSQL 和正式队列。

Typer CLI 是唯一完整表面：

```text
doctor / fetch / process / run / resume / show / export
evaluate / review-export / review-import / demo --offline
```

FastAPI 不是 Core；只有 Day 5 Core gates 通过后才可提供 health、公告查询、run 提交/状态和 review 队列，且耗时任务不得在 HTTP 请求中同步执行。Streamlit 若实现，只调用该薄 API。

题目中的“可执行文件”在 MVP 中解释为锁定依赖的一键运行 Python 项目：`uv sync --frozen` 后可执行 Typer CLI，并提供 `run_demo.ps1`。PyInstaller、Docker 镜像和公网部署都不是 Core，不得为打包牺牲离线可复演性。

## 11. 可观测性、安全与保留

结构化日志只记录标识、版本、hash、阶段、attempt、耗时、token、cost 和 error code，不记录密钥、Cookie、全文或 raw prompt。模型原始输入输出是受控、可关闭、脱敏 artifact。

每 run 设置最大公告数、PDF 大小/页数、单页像素、OCR 页数、LLM 调用数/token/cost、阶段超时和总时长。超预算进入 resumable pause。缓存键至少包含：

```text
content_hash + prompt_hash + schema_version + model + generation_config_hash
```

原件与提交 corpus 默认保留；`.partial`、渲染图和 OCR 页图有 TTL；索引可重建。清理命令必须默认 dry-run，且永不自动删除原 PDF。

## 12. 关键架构决策

1. 运行时使用确定性状态机，不使用自由多 Agent。
2. 开发时可用 Lead/Explorer/Worker/Reviewer 子 agent，但必须有任务合同和不重叠文件所有权。
3. 主源适配器自建，不直接依赖参考仓库中的单票代码片段。
4. 事实、质量、重要性和方向分离；缺失不是零，低置信不是低重要性。
5. OCR 识别与 OCR 执行分离：识别是 Core，执行是 extra。
6. 离线 REPLAY 与 LIVE 明确分栏；fixture 不能冒充实时模型能力。
7. Core 优先于 RAG 和 UI；Day 3/Day 5 设硬范围闸门。

## 13. 参考项目的使用边界

- [`a-stock-data`](https://github.com/simonlin1212/a-stock-data/) 仅用于识别单票查询、分页、PDF URL 保留和 TLS 安全等常见陷阱；本项目自建全市场 adapter。若未来实质复制或改写其 Apache-2.0 代码，必须保留许可证、归属与修改说明。
- [`codex-multi-agent-dispatch-kit`](https://github.com/wendybzhang/codex-multi-agent-dispatch-kit) 只借鉴 Lead、任务合同和回收日志思想。调研时未确认可复用许可证，因此不复制其代码或文案。
