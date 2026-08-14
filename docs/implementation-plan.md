# 一周 MVP 实施计划

> 本文件定义实施顺序和范围闸门，不授权在设计阶段创建业务代码。

## 1. 计划目录

```text
financial-announcement-agent/
├─ app/
│  ├─ domain/              # Pydantic领域模型、枚举、评分输入
│  ├─ adapters/
│  │  ├─ sources/          # cninfo / optional fallbacks
│  │  └─ llm/              # base / deepseek / replay
│  ├─ pipeline/            # state、download、parse、classify、extract、validate、score
│  ├─ storage/             # SQLAlchemy models、repository、migrations
│  ├─ api/                 # Day 5后可选薄FastAPI
│  └─ cli.py               # Typer核心入口
├─ config/
├─ prompts/
├─ schemas/
├─ evals/
├─ tests/
│  ├─ unit/
│  ├─ contract/
│  ├─ integration/
│  ├─ e2e/
│  ├─ security/
│  └─ fixtures/
├─ docs/
├─ data/                   # 默认gitignore；manifest和允许分发的fixture例外
├─ pyproject.toml
├─ uv.lock
└─ run_demo.ps1
```

## 2. 分阶段实施

### Phase 0：冻结契约与开发环境

任务：

- 建立 Python 3.11 + `uv` 项目；
- 创建配置层、日志约定、error code 和时钟/UTC 约定；
- 将 `schemas/extraction-schema.md` 转成 Pydantic 模型；
- 将 `config/rubric_v1.yaml` 加载为只读版本化配置；
- 实现 coverage group、quality component、hard-cap/action 顺序和 `ScoreArtifact` 强类型契约；
- 建立 `ReplayLLMAdapter` 与 `DeepSeekLLMAdapter` 接口；
- 实现 `doctor` 的空壳检查项；
- 建立 pytest、ruff 和类型检查基础设施。

Definition of Done：

- 干净 Python 3.11 venv 中 `uv sync` 成功；
- schema 和 rubric 可加载，四类 union 可构造；
- 不需要网络或 API key 的单元测试通过；
- 仓库不存在密钥、真实 Cookie 或个人本地配置。

### Phase 1：采集、原件和幂等

任务：

- 巨潮全市场分页与固定 manifest；
- 冻结 endpoint/method/分页/日期/市场/分类代码 source contract；
- 实现稳定可识别 UA，以及元数据 1 request/s、burst 1、PDF 并发 2 的保守可配置默认值；
- host limiter、有限重试、熔断和预算；
- PDF 安全下载、`.partial`、MIME/magic/size/hash 和原子提交；
- announcement/version/source_fetch/artifact 表；
- source+announcement ID 逻辑身份和 content hash 物理版本；
- 修订链 confirmed/candidate 规则；
- 冻结 HTTP fixture 和 adapter contract tests。

Definition of Done：

- 固定小 manifest 可重复发现相同逻辑集合；
- 重跑不会重复写原件或制造重复版本；
- 403/429/超时/HTML伪PDF/重定向越界均有明确状态；
- Cookie、Authorization 和完整请求头不落盘；
- 宕机后 `.partial` 不会被标记为 downloaded。

### Phase 2：PDF 和两个深类

任务：

- PyMuPDF page/block/word/简单表格抽取；
- 逐页文本质量和 scan/low-quality 路由；
- 超长页路由、coverage 记录；
- 业绩预告和重大合同高精度标题规则；
- 两个深类的 LLM 结构抽取、证据定位、Pydantic/业务验证；
- 一次失败字段 repair；
- review bundle 导出与人工修正导入。

Definition of Done：

- 一条业绩预告和一条重大合同可离线端到端完成；
- 所有非空关键事实都有页码和可定位原文；
- null 不会被转换为 0；
- 模型无效 JSON、证据缺失、数值冲突会进入 repair/review；
- 扫描页在 `ocr=off` 时明确进入 review，不尝试假 OCR。

范围闸门：Day 3 结束前两个深类未端到端通过，立即取消 PaddleOCR、RAG、Qdrant 和 Streamlit。

### Phase 3：两个窄类与评分

任务：

- 分红送转和有限股权变动 schema；
- Decimal、单位、百分比、每10股、区间和状态枚举；
- 完整 `rubric_v1` 评分引擎；
- `quality_score`、hard caps、score coverage 与不给分策略；
- 四组件 `ScoreArtifact`、anchor/规则/证据 trace 和 materiality→impact strength 映射；
- direction/target dimension/impact strength；
- 验证字段驱动的引用式摘要；
- CLI `process/run/resume/show/export/review-*`。

Definition of Done：

- 四类均有类型化输出；
- LLM 输出中不存在可直接覆盖最终 importance 的字段；
- 评分组件只接受 0/25/50/75/100；
- 低 coverage、证据缺失、复杂表冲突不会生成正式分；
- 减持、送转和重大合同不被简单规则自动判利好/利空。

### Phase 4：批量、金标与离线演示

任务：

- 100 条 coverage corpus 全流程漏斗；
- 20 dev + 20 frozen test 的人工金标；
- 至少 10 条隔日复标；
- 至少 20 条连续日期 holdout；
- `evaluate`、指标明细、失败桶和 Wilson 区间；
- `demo --offline`、Replay fixture、single/batch/resume；
- 固定故障注入：低质页、损坏 PDF、熔断、repair 失败、预算暂停；

Definition of Done：

- 100 条报告 discovered/downloaded/eligible/completed/review/failed 漏斗；
- frozen test 只运行最终一次，不据其结果调 prompt/rubric；
- offline demo 无网络、无 key 可完成；
- REPLAY 和 LIVE 指标严格分栏；
- 相同 fingerprint 重跑命中缓存。

范围闸门：Day 5 工程 gates 未通过时，只修 Core，不新增 extra。

### Phase 5：有余力才做的 extras

优先级：

1. 薄 FastAPI health/query/run status/review；
2. jieba 预分词 + FTS5 + 页码引用；
3. PaddleOCR extra 和固定中文模型 doctor probe；
4. Streamlit 薄 UI；
5. Qdrant local 与 RRF；
6. 外部带 `as_of` 的财务/一致预期 enrichment。

任何 extra 必须可关闭，失败不得阻断 Core offline demo。

## 3. 逐日安排

| 日期 | 目标 | 当日硬输出 |
|---|---|---|
| Day 1 | Phase 0 | 项目骨架、schema、rubric loader、Replay adapter、测试基线 |
| Day 2 | Phase 1 | 巨潮小 manifest、下载/CAS、SQLite、幂等与contract tests |
| Day 3 | Phase 2 | PDF + 两深类离线 E2E；范围闸门 |
| Day 4 | Phase 3 | 两窄类、评分、review闭环、核心CLI |
| Day 5 | Phase 4 | 100条漏斗、40 gold、offline demo、工程gate |
| Day 6 | 修复/文档 | 只修缺陷、补runbook/截图；Core过gate后可选薄API/FTS |
| Day 7 | 封版 | 干净环境重装、彩排、测试报告和视频/截图 |

## 4. DeepSeek 实施 P0

目标模型使用精确 ID `deepseek-v4-flash`，本地配置位于：

```text
config/llm.local.toml
```

不得提交该文件或其中的 key。项目只接受 `DEEPSEEK_API_KEY` 环境变量或 gitignored 的项目本地配置。

在设置默认 LIVE profile 前必须运行 contract suite：

1. exact model ID 与 endpoint 可用；
2. 最小 JSON 输出；
3. 四类 schema 代表性输出；
4. 长输入与输入上限；
5. 无效 JSON/截断/refusal；
6. 401/403/429/5xx/timeout；
7. usage、token 和 latency；
8. generation 参数兼容性；
9. 一次字段 repair；
10. request fingerprint 与 Replay 录制脱敏。

记录 `provider`、`base_url`、`exact_model_id`、`tested_at`、generation config、schema/prompt/input hash 和已知限制。未通过时保留 Replay 为默认演示路径，LIVE 标记 blocked。

同样不得把巨潮候选接口配置当成已验证事实。Phase 1 开始时先冻结 `source_contract_v1`：endpoint、method、请求/响应字段、分页停止条件、日期时区、市场参数、分类代码、PDF URL 规则、UA、限速、重试和熔断；常规 CI 只用 fixture，LIVE 只做少量显式 smoke。

## 5. 子 agent 实施分工

主线程始终为 Lead。推荐一次最多 1–3 个边界清楚的子任务：

- Explorer（只读）：检查源响应 fixture、依赖兼容性或失败日志；
- Worker：只实现 Lead 分配的独立 adapter 或测试目录；
- Reviewer（只读）：检查安全、schema/rubric 偏差、测试遗漏。

共享领域模型、数据库迁移、公共协议和最终集成由 Lead 负责。禁止两个 Worker 同时修改相同文件；禁止递归派生。

## 6. 主要风险与处置

Core gate 后的质量改进固定按以下顺序执行，且 `frozen test v1` 与
`extract.evidence.v6` 产物只读，不得用于调参或覆盖：重大合同 `extraction.v2` →
字段级证据充分性 → 受约束 `RubricProposal` → dev Prompt A/B → 稳定性与模型冻结后
的前瞻自然 holdout → optional FTS/RAG 和演示材料。candidate 未晋级前不改变默认
LIVE profile。LIVE 改进轮预算上限为 120 次 provider 调用、40 万 input tokens、
12 万 output tokens；达到任一上限即停止，不自动扩容。

| 风险 | 早期信号 | 处置 |
|---|---|---|
| 巨潮字段/接口变化 | schema/页数/JSON异常 | contract fixture + fail closed + adapter开关 |
| DeepSeek schema不兼容 | 非JSON/字段漂移 | Pydantic验证、一次repair、Replay与manual review |
| PDF复杂度 | 低文本、表格冲突 | 质量门、coverage暴露、review；OCR不进入Core |
| 范围失控 | Day3深类未通 | 立即砍extra和UI |
| 金标泄漏 | 相似issuer/template跨split | group split、先盲标、test冻结 |
| SQLite锁 | 多写者/长事务 | 单写者、WAL、短事务、API单worker |
| 云数据外发 | 非公开上传 | 默认禁用任意上传，只处理allowlist公开公告 |
| 许可不清 | 复制参考实现 | 自建adapter；实质复用Apache代码则履行归属义务 |

## 7. 封版清单

- 干净 Windows/Python 3.11 环境按 lock 重装；
- `doctor`、迁移、offline demo、single/batch/resume/review import 通过；
- 核心测试与评测报告生成；
- raw/model fixture 不含秘密；
- `assumptions-and-limits.md` 与实际实现一致；
- README/架构/数据字典/rubric/annotation guide/source policy/runbook/许可证齐全；
- `run_demo.ps1` 与锁定 CLI 构成一键可执行交付；PyInstaller/Docker 非 Core；
- 未达 gate 的功能和指标如实列为限制，不在演示中隐藏。
