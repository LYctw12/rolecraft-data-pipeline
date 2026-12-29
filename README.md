# rolecraft-data-pipeline

面向 RoleCraft-AI 的独立多源角色数据清洗、分诊、11 维槽位切片与入库项目。

## 设计原则

- 保护现有线上采集：只读消费 `D:\project\scienjoy\metaverse\role-card-agent-incoming\cards`，不修改其任何文件与日更状态。
- 咕搭恋陪人设过滤：仅入库 `state = 1` 的有效启用角色，自动剔除双人/多角色机制卡并留存隔离审计清单。
- Discord 卡双级分诊：先用本地多特征打分器做高精度确定性分诊，对边界模糊项标记 `needs_llm_review`，可选接入轻量模型做二次定性复核。
- 11 维槽位感知切片：严格对齐 RoleCraft-AI 编辑端字段，保护完整开场白、单组情境对话示例与单条世界书规则不被截断。

## 快速运行

```powershell
cd E:\pm\prd\rolecraft-data-pipeline
$env:PYTHONPATH = "src"

# 1. 全量跑批（咕搭恋陪 SQL + Discord 已有卡池），产出本地可审阅 JSONL 与统计报告
python -m rc_pipeline.cli run-all `
  --guda-sql "e:\文档\咕搭恋陪人设.txt" `
  --discord-dir "D:\project\scienjoy\metaverse\role-card-agent-incoming\cards"

# 2. 可选：对边界模糊卡片执行轻量模型二次复核（需先配置 .env 中的 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL）
python -m rc_pipeline.cli run-all --enable-llm-review

# 3. 本机预检，检查 data/release 统计与隔离记录
python -m rc_pipeline.cli push --dry-run

# 4. 确认授权和目标账户后才提交。使用环境变量 ROLECRAFT_USERNAME 和 ROLECRAFT_PASSWORD
python -m rc_pipeline.cli push --base-url "http://127.0.0.1:8000" --limit 5
```

## 产出目录

- `data/normalized/guda_docs.jsonl`：清洗拆解后的咕搭标准档案
- `data/normalized/discord_docs.jsonl`：清洗分诊后的 Discord 标准档案
- `data/chunks/all_chunks.jsonl`：本地中间切片，仅允许经发布校验后入库
- `data/quarantine/quarantined.jsonl`：被过滤的未启用卡、双人机制卡、模拟器/工具壳子/外语卡及原因
- `data/reports/ingest_report.json`：全量统计、维度分布与待复核清单

## 发布和增量更新

本项目与 rolecraft-ai 同级时可直接使用其 server/rolecraft_knowledge。独立安装时先在同一 Python 环境中执行 `python -m pip install -e ../rolecraft-ai/server/rolecraft_knowledge`。在本项目目录运行 `python -m unittest discover -s tests` 前需要设置 PYTHONPATH=src。

- 原档案与中间文件只供本机清洗。即使 run-all 允许保留敏感切片，发布仍按共享过滤规则重建正文，重新检查元数据和组合后的文本。
- `data/release/releases.jsonl` 包含合规切片和待审记录，仍属于受限材料。隔离清单 `quarantine.jsonl` 只记录 doc_uid 的 SHA-256 和原因。两者都不要提交到公开仓库。
- `push --dry-run --enrich` 用本地规则补充缺失字段。指定 `--local-model 模型名` 后使用本机 127.0.0.1:11434 的兼容接口，需要自行准备模型。此选项与 run-all 的可选分诊模型独立。补充项带有原文证据和置信度，一律待审。dry-run 会重写发布预览文件。
- 正式 push 按目标平台地址统一记录 state/pushed_state.json。相同发布指纹跳过，失败重试复用同一批次和请求标识。正文或清洗版本变化会创建新版本。上次推送后人工修订过的档案若发生冲突，请先核对版本。文件改名视为新来源。切换导入人无需重建索引，更新已有来源需要原导入人或知识库管理员权限。目标平台数据库重建后请单独保留旧状态文件。
- 提交成功表示服务器已受理。查看工作台的「档案、审核与索引」确认任务结果，失败任务在档案内重试。隔离或撤权的来源不会由后续推送自动恢复。原始文件被删除或本地新一轮被隔离时，服务器历史版本不会自动下架，需要在工作台停用旧来源。
