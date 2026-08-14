# 假设、限制与待验证项

本文件集中记录所有不能静默假设的边界。实现和演示必须与本文件一致。

## 1. P0：交付前阻断项

### 1.1 DeepSeek 模型完整契约状态

实施状态更新（2026-08-12）：`deepseek-v4-flash` 完整混合合同已通过并冻结，报告位于
`evals/reports/deepseek-contract-live.json`。四类真实公告已端到端验证；实际 refusal 未诱导，
403/429/5xx/timeout 使用故障注入验证。Replay 仍是无凭证离线演示默认路径，LIVE 仍要求显式
`--live`。本节以下内容保留为设计阶段历史假设，不得覆盖该带时间戳的实施记录。

此前的最小 exact JSON/classification smoke 已由完整 suite 取代；精确 model ID、usage、finish
reason、四类 typed schema、长输入、错误矩阵和 failed-field repair 均有冻结记录。

- 用户指定模型：`Deepseek-v4-flash`；
- 计划 provider：OpenAI-compatible；
- 计划 endpoint：`https://api.deepseek.com/chat/completions`；
- key 来源：`DEEPSEEK_API_KEY` 或项目内 gitignored local config；
- 本地密钥只存在于 gitignored `config/llm.local.toml` 或瞬时环境变量，不得提交或写入报告。

设计阶段未调用真实 LLM；上述不确定项已由带时间戳的实施 contract suite 取代。seed 仅确认适配器
白名单能力，不宣称供应商确定性保证；实际 refusal 未诱导，见报告限制。

### 1.2 Rubric 必须代码化

`../config/rubric_v1.yaml` 是设计基线，实施前必须验证：

- 四类 × materiality/certainty/scope/governance_relevance 均有五档锚点；
- required-for-score 适用组权重和为 1，`one_of`、`not_applicable` 和空集合语义可执行；
- 五个 quality 分量、计算顺序、hard caps、action 优先级和 coverage 门槛可执行；
- 模型不能绕过公式或自行输出最终分；
- schema、rubric 和 evaluator 对字段路径理解一致。

### 1.3 干净环境离线主线

在交付机/Windows CI 的干净 Python 3.11 环境中，以下必须全部通过：依赖同步、迁移、doctor、fixed manifest、offline replay、single、batch、resume、review import、故障注入和幂等重跑。仅在开发机成功不算完成。

### 1.4 巨潮 Source Contract 仅完成小样本验证

当前实施状态（2026-08-12）：深/沪/北首页面发现和真实 PDF/CAS/解析已低频验证；LIVE 未走第二页，
多页停止条件仅由冻结 fixture 覆盖。65 条真实候选是工程样本，不是 gold，也不构成商用授权。

当前分类代码和接口语义只是候选配置。本设计阶段未调用源站；实施 Phase 1 必须用冻结 fixture 和少量显式、低频 LIVE smoke 验证 endpoint、method、分页停止、日期/市场参数、PDF URL、UA、限速与错误响应，并记录 `source_contract_v1`。验证失败时不得声称完成“全市场稳定采集”。

## 2. 运行环境假设

Core 基线：

- Windows 11；
- Python 3.11.x；
- SQLite Core 功能可用；FTS5 probe 仅作 informational extra 检查，缺失不得阻断 Core；
- 4 核 CPU、8 GB RAM、至少 5 GB 空闲磁盘；
- 无 GPU；
- localhost 单机单写者。

OCR extra 建议至少 16 GB RAM 和额外模型磁盘。CPU 只承诺能够运行，不承诺速度。具体依赖版本由 `uv.lock` 冻结；PaddleOCR、Qdrant、Docker、FastAPI、FTS5 检索和 Streamlit 探针失败不得阻断 Core offline demo。

## 3. 数据源与合规限制

- 巨潮和备用源是公开网页/接口，不提供项目级稳定 SLA，字段、分类、风控和条款可能变化；
- 交付前必须建立 `sources-compliance.md`，记录 robots/服务条款 URL、访问日期、不确定点和 adapter 开关；
- robots 不是法律授权；本方案不构成法律意见；
- 条款不清时仅做低频、最小面试样本、不可商用；生产使用需要数据授权/法务复核；
- 403/429 只能退避、暂停或熔断，不允许轮换身份、代理或绕过访问控制；
- TLS 证书和 hostname 验证不得关闭；
- 降级源可能有字段语义差异，跨源只做候选关联，不自动合并事实。

## 4. 数据集限制

- 100 条四类各25是 coverage corpus，不代表公告自然分布；
- 40 条 gold 是 coverage corpus 的固定子集；stability set 不含 frozen test；连续日期 holdout 与 coverage/gold 不重叠；
- 沪、深、北不做等额，北交所可 shortfall；
- 40 条 gold、每类 test 约5条，只能做工程 smoke benchmark；
- 至少 10 条隔日复标不能替代独立双标；
- 单人标注不能报告 IAA；
- 公开公告可能进入模型预训练，无法证明零污染；
- 按 issuer/revision/template family 分组和近期样本只能降低泄漏；
- 至少20条连续日期 holdout只测自然E2E/分布，不作为字段金标。

## 5. 公告范围限制

- 业绩预告、重大合同是深类；
- 分红送转是窄类；
- 股权变动只承诺股东增减持、协议转让和权益比例变化；
- 质押、回购、完整控制权专项、员工持股和复杂重组不在 MVP 类型化深抽取范围；
- out-of-scope 文档可保存通用摘要、类型和风险标记，但不能声称完成专项抽取；
- source query category 是弱标签，不能作为模型输入或真值。

## 6. PDF 与 OCR 限制

- Core 以原生数字 PDF 为主；
- Core 只检测扫描、低质、乱码、复杂表、加密、损坏、超长和资源超限并路由；
- 没安装 `[ocr]` 时，image-only PDF 必须进入 `manual_review`；
- PaddleOCR 只有在固定版本、中文模型和 doctor probe 实测后才能标为可用；
- 复杂跨页表、扫描表和混合排版预计是主要失败桶；
- 长文裁剪必须暴露 coverage/omitted pages；
- 同优先级 chunk 冲突不得由 LLM 无证据择优；
- OCR 结果可用不等于正确，仍需证据定位与业务验证。

## 7. LLM 与数据外发限制

- Provider-neutral adapter 不等于任意供应商即插即用；
- 模型可能在 temperature=0 时仍不确定，不能承诺 bitwise reproducibility；
- Replay fixture 只证明编排、schema、验证、评分、恢复与缓存；只有 LIVE smoke 能证明当前 provider 可调用；
- 云 LLM 默认只处理 allowlist 的公开公告；
- 任意本地上传默认禁用，启用需显式授权并展示数据外发风险；
- 非公开、敏感或受限文档需本地模型或企业合规方案，不在 MVP；
- 请求不得包含本地路径、Cookie、密钥或无关元数据；
- 模型没有网络、文件写入、数据库或代码执行工具。

## 8. 财务语义限制

- `importance` 是研究队列重要性，不是股价、收益或 alpha 预测；
- 跨类 importance 只能粗排，同类排序优先；
- direction 是条件性业务信号，并通过 target dimension 表明语义；
- `quality_score` 是启发式质量指标，不是事实正确概率；
- 合同无公告披露 revenue ratio 时，绝对金额 fallback 未按公司规模调整，comparability=low；
- 分红无股价时不计算股息率，无历史基准时不声称提升/下降，送转不等同价值创造；
- 增持/减持、买方/卖方合同均不自动等于利好/利空；
- 无带 `source` 与 `as_of` 的一致预期或先前指引时，不允许“超预期”；
- MVP 不抓外部行情/财报来补合同分母或评估 T+1 反应；
- `rubric_v1` 分箱是可配置工程假设，不是金融真理，需展示边界敏感性。

## 9. 存储、并发与部署限制

- SQLite 仅承诺 localhost、单机、单写者；
- WAL/busy timeout/lease 不能把 SQLite 变成横向扩展数据库；
- FastAPI 是 Day 5 后 extra；若实现，默认 `127.0.0.1`、单 worker，无公网部署承诺；
- 多 worker/生产化需 PostgreSQL、正式队列、对象存储、认证、反向代理、配额、监控告警和安全评审；
- 数据库与 CAS 必须一起备份；
- 原始 PDF 默认不自动删除；派生索引、渲染图和 OCR 页图可按保留策略重建/清理。

## 10. Extras 与范围闸门

- Day 3 两深类 E2E 未通过：砍 FastAPI、PaddleOCR、RAG、Qdrant、Streamlit；
- Day 5 Core gates 未通过：只修主线；
- FTS5 中文检索必须用真实中文 query set 验证，建表成功不等于召回有效；
- Qdrant、RRF 和漂亮 UI 不是本题核心价值；
- 所有 extras 都必须可关闭且不阻断 offline demo。
- 当前可选 RAG 已实现 SQLite FTS5 + 固定 BGE CPU 向量 + RRF，当前 Streamlit 已实现为只调用
  loopback FastAPI 的只读演示；两者依然不是 Core，不承诺 GPU、Qdrant、鉴权或公网部署。
- “可执行文件”以 `uv sync --frozen` 后的一键 CLI 与 `run_demo.ps1` 交付；PyInstaller 和 Docker 不在 Core。

## 11. 明示声明

该项目仅用于面试演示和工程研究，不构成投资建议、收益承诺、数据许可意见或生产安全保证。正式商用需要扩大样本、独立双标、数据授权、模型/概率校准、生产数据库与队列、鉴权、监控及专项安全评审。
