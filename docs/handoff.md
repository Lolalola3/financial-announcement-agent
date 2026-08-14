# 新任务交接包

> 给没有本聊天历史的 Codex/开发者。先读本文件，再按顺序读取其他设计文件。

## 1. 项目目标

在一周内实现一个可审计的金融公告 AI 解析 MVP：从巨潮资讯定向采集全市场公告，保存原始 PDF，解析原生文本，按四类 schema 抽取带页码证据的事实，用版本化代码 rubric 评分，持久化到 SQLite，并支持单条/批量/恢复/导出/人工复核/离线复演和评测。

原始题目不属于公开仓库；如需本地对照，可放在仓库父目录：

```text
../机试题目-金融公告AI解析智能体.md
```

项目根目录：

```text
financial-announcement-agent/
```

## 2. 必读文件顺序

以下路径均相对项目根：

1. `AGENTS.md`
2. `docs/solution-design.md`
3. `docs/implementation-plan.md`
4. `docs/evaluation-plan.md`
5. `docs/assumptions-and-limits.md`
6. `config/rubric_v1.yaml`
7. `schemas/extraction-schema.md`

这些文件共同构成需求事实源。如有冲突，采用更严格、更小范围、证据要求更高的解释，并先修正文档再写代码。

## 3. 已确认决策

- 一周 MVP，Python 3.11 + `uv`，Windows 无 GPU Core；
- 主源为巨潮全市场分页，保留 raw manifest、原始响应、`announcementId`、`adjunctUrl` 和 PDF；
- 100 条 coverage corpus：四类各25；另有40 gold和至少20条连续日期holdout；
- 深类：业绩预告、重大合同；窄类：分红送转、有限股权变动；
- Core 只做原生 PDF 解析和扫描/低质检测；PaddleOCR 是可选 extra；
- 每个公告正文事实必须有页码、原文证据、标准化值和抽取方法；有限源站 provenance 定位到 raw response；
- 模型只做歧义分类、结构候选和少数语义档位；Pydantic与业务校验兜底；
- 最终 importance 由 `rubric_v1.yaml` 的代码公式计算；direction 与 importance 分离；
- 无 source+as_of 基准时禁止“超预期”；
- SQLite 只承诺 localhost 单机单写；
- Typer CLI 是核心；FastAPI、FTS/RAG、Streamlit/Qdrant 均在 Day 5 后；
- Replay 与 LIVE 明确分栏；fixture 不冒充实时模型；
- 运行时是确定性状态机，不是自由多 Agent；
- 开发可用子 agent，但主线程永远是 Lead，文件所有权不得重叠。

## 4. P0 阻断项

### P0-1：DeepSeek LIVE 契约

默认模型精确 ID：`deepseek-v4-flash`。

本地配置路径（已被 gitignore 排除，不提交密钥）：

```text
config/llm.local.toml
```

计划参数：

```text
kind = openai-compatible
base_url = https://api.deepseek.com
chat_path = /chat/completions
api_key_env = DEEPSEEK_API_KEY
model = deepseek-v4-flash
```

设计阶段未调用真实 API。实施时必须先用 contract suite 验证 exact model ID、JSON行为、长输入、错误、usage、generation 参数和一次 repair，然后记录 `tested_at`。失败时 LIVE 保持 blocked，offline Replay 仍须可用。

### P0-2：Rubric 可执行一致性

实施前将 YAML 加载成强类型配置，校验四类×四组件×五档完整、coverage 组权重和为1、`one_of/not_applicable` 语义、五项 quality 计算、caps/action 顺序和 `ScoreArtifact` 可执行。未通过不得创建 frozen test 结果。

### P0-3：干净环境离线主线

提交前在干净 Python 3.11 环境完成依赖同步、迁移、doctor、fixed manifest、offline demo、single/batch/resume/review import、故障注入与幂等。

### P0-4：Core/extra 不得漂移

OCR执行、FastAPI、FTS/RAG、Qdrant、Streamlit均不是Core，不得成为核心安装、测试或演示依赖。

### P0-5：数据源安全

禁止照搬关闭 TLS 的参考代码；禁止绕过访问控制。全市场分页、PDF保存、限流和证据链必须自建并测试。

### P0-6：巨潮 Source Contract

当前 endpoint、HTTP method、分页/日期/市场语义和分类代码尚未 LIVE 验证。Phase B 开始先冻结 fixture，使用稳定可识别 UA 和保守限速做少量显式 smoke，记录 `source_contract_v1`；验证前不得把候选接口参数写成稳定事实。

## 5. 推荐实施顺序与 DoD

### 阶段 A：工程契约

实施：项目骨架、配置、Pydantic schema、rubric/coverage/quality loader、`ScoreArtifact`、SQLite迁移、Replay adapter、doctor、测试基线。

DoD：无网络无key测试通过；schema/rubric可加载；仓库无secret。

### 阶段 B：采集与原件

实施：巨潮 manifest、分页、限流/熔断、PDF CAS、幂等/版本/修订、HTTP fixtures。

DoD：小 manifest 可重复；重跑无重复；异常源/PDF fail closed；原件与DB状态一致。

### 阶段 C：PDF 与两深类

实施：PyMuPDF、质量门、coverage、业绩/合同抽取、证据、验证、一次repair、review bundle。

DoD：两类各一条离线E2E；关键事实均可定位；扫描页在ocr=off时进review。

Day 3 闸门：未通过即砍所有 extras。

### 阶段 D：两窄类与评分

实施：分红/有限股权、Decimal/unit、rubric、quality/caps/coverage、CLI。

DoD：四类有类型化输出；LLM不能覆盖最终分；低质量不给分；人工修正不覆盖模型原结果。

### 阶段 E：批量与评测

实施：100条漏斗、40gold、20+holdout、offline demo、故障注入和报告。

DoD：核心工程gates达到或如实报告；offline demo无需网络；Replay/LIVE分栏。

Day 5 闸门：未通过只修Core。

## 6. 禁止重新讨论或擅自扩展

除非发现事实冲突或用户明确改变要求，不要重新争论：

- 是否用自由多 Agent 运行时：不用；
- 是否把 OCR 作为核心：不；
- 是否先做 RAG/Qdrant/Streamlit：不；
- 是否在 Core gate 前做 FastAPI/FTS：不；
- 是否用 LLM 直接给最终分：不；
- 是否用 T+1 涨跌作评分真值：不；
- 是否把 query category 当 gold：不；
- 是否用缺失字段的 0 代替 null：不；
- 是否自动把减持/合同/送转判利好利空：不；
- 是否在无基准时写“超预期”：不；
- 是否让 SQLite 承担多机多写：不；
- 是否复制本机密钥配置进仓库：不。

## 7. 关键路径

以下路径均相对项目根。

| 用途 | 路径 |
|---|---|
| 原题 | `../机试题目-金融公告AI解析智能体.md` |
| 仓库规则 | `AGENTS.md` |
| 架构 | `docs/solution-design.md` |
| 实施计划 | `docs/implementation-plan.md` |
| 评测 | `docs/evaluation-plan.md` |
| 限制 | `docs/assumptions-and-limits.md` |
| Rubric | `config/rubric_v1.yaml` |
| Schema | `schemas/extraction-schema.md` |
| 本机配置 | `config/llm.local.toml`（gitignored） |

项目根与原题当前同属一个父目录；如移动项目，优先通过配置传入题目或样本路径，不要在业务代码中写死盘符。

## 8. 建议的首个实现任务

只实现 Phase A，不连接真实数据源、不调用真实 LLM：

1. 创建 `pyproject.toml` 与 `uv.lock`；
2. 建立计划目录；
3. 将 extraction schema 转为 Pydantic discriminated union；
4. 创建 rubric loader，并断言四类×四组件五档、coverage group 权重、quality 公式/caps/action 顺序完整；
5. 将独立 `ScoreArtifact`、`ComponentDecision` 与 coverage/quality trace 转为 Pydantic 模型；
6. 创建 SQLite/Alembic 最小迁移；
7. 定义 `LLMAdapter` 和不联网的 `ReplayLLMAdapter`；
8. 创建 `doctor`，检查 Python、SQLite Core、目录权限和配置；FTS/OCR/API/UI 仅 informational；
9. 为以上内容编写单元测试；
10. 不创建 CNINFO 请求、不读取真实 key、不实现 FastAPI/FTS/OCR/RAG/UI。

## 9. 新任务启动 Prompt

```text
你是本项目的实施Lead。工作目录为当前仓库根目录。

先完整读取 AGENTS.md、docs/handoff.md、docs/solution-design.md、
docs/implementation-plan.md、docs/evaluation-plan.md、
docs/assumptions-and-limits.md、config/rubric_v1.yaml、
schemas/extraction-schema.md，并核验原题的实际相对路径。

这些文件是需求事实源。本轮只实施 docs/handoff.md 的“首个实现任务”Phase A，
不连接真实数据源、不调用真实DeepSeek、不实现FastAPI/FTS/OCR/RAG/UI extras。

主线程始终为Lead。可使用一个只读Explorer检查环境与设计一致性，
以及一个只读Reviewer检查schema/rubric测试；任何写入型子agent必须有不重叠文件所有权，
不得递归派生。Lead负责公共接口、数据库、集成和最终验证。

先检查仓库和设计文件，给出简短执行计划，然后直接实施。
完成后运行适用测试，报告变更文件、命令结果、未解决P0和下一阶段建议。
只要仍有安全且在Phase A范围内的实现或验证工作，就继续推进，不停在建议层面。
```
