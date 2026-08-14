# Core Runbook

## 首次安装

在 Windows PowerShell、Python 3.11 下：

```powershell
uv sync --frozen --extra dev
uv run alembic upgrade head
uv run announcement-agent doctor
```

默认数据库为 `data/announcement_agent.db`。可用 `ANNOUNCEMENT_AGENT_DATA_DIR` 指向另一个
本地目录；不要将 SQLite/CAS 放在网络盘。CAS 与 `.partial` 必须同卷。

## 离线演示与恢复

```powershell
uv run announcement-agent demo --offline
uv run announcement-agent resume --offline
```

首跑读取四个 Replay fixture，重跑应显示 `replay_fixture_reads: 0`、每项 `cache_hit: true`。
如中断，重新执行 resume；状态机可回收过期 lease。不要手工删除 CAS 或数据库中的单侧数据。

## 人工复核

```powershell
uv run announcement-agent review-export data/review/open.json
uv run announcement-agent review-import data/review/open.json
```

导入会新建 analysis/extraction/score 版本并关联父版本，不覆盖模型原始结果。不要改变
announcement_version_id；类别变更需专项 reclassification，不由通用 review import 接受。

## 故障处理

- `doctor` Core fail：只修 Python/SQLite/路径/rubric/迁移，不安装 extras 规避。
- 扫描、低质、加密、损坏、复杂表：进入 review/insufficient/terminal 状态；Core 不假装 OCR。
- 403/429：尊重 Retry-After、有限退避或熔断；禁止代理轮换或绕过控制。
- HTML/跨 host redirect/超大 PDF：隔离并 fail closed，不写 downloaded 状态。
- LIVE LLM/source：默认 blocked；只有显式 smoke、contract 记录与 tested_at 后才能启用。

## 备份与保留

SQLite 与整个 CAS 目录必须作为同一个一致性单元备份。原始 PDF 默认不自动删除；清理派生物时
先 dry-run，且不能删除原件。日志只保留 ID/hash/阶段/耗时/error code，不记录全文、prompt、
Cookie、Authorization 或 API key。
