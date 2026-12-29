# rolecraft-data-pipeline

面向 RoleCraft-AI 的独立多源角色数据采集、清洗、分诊、11 维槽位切片与入库流水线。

## 核心特性

- 独立采集与登录态管理：内置 Discord 保护下载与索引拉取能力，登录态、Token、清单与卡片全部保存在本项目 `data/incoming/`（已由 `.gitignore` 排除，不进入代码库）。
- 结构化 SQL 人设解析：仅入库 `state = 1` 的有效启用单人角色，自动剔除双人/多角色机制卡并留存隔离审计清单。
- Discord 角色卡双级分诊：支持 `ccv3` / `chara`（`tEXt`/`zTXt`/`iTXt`）、JSON 与 `.charx`，自动剥离 HTML/CSS/JS/EJS/MVU 与纯技术世界书；先做本地多特征打分分诊，对边界模糊项标记 `needs_llm_review`，可选接入兼容 OpenAI 的轻量模型二次定性。
- 可选 NSFW 敏感切片过滤：默认开启分级过滤，避免露骨描写切片在常规创作时被召回（可通过 `--allow-nsfw` 关闭）。
- 11 维槽位感知切片：严格对齐 RoleCraft-AI 编辑端字段，保护完整开场白、单组情境对话示例与单条世界书规则不被截断。

## 快速开始

```powershell
# 1. 进入项目目录并设置模块路径
cd rolecraft-data-pipeline
$env:PYTHONPATH = "src"

# 2. 查看本项目独立登录态与卡池状态
python -m rc_pipeline.cli auth-status

# 3. 首次使用：在本项目内登录 Discord（会话保存在 data/incoming/state/browser-profile）
python -m rc_pipeline.cli login-discord

# 4. 可选：写入索引站 Token（保存在 data/incoming/state/ody_auth_token.txt）
python -m rc_pipeline.cli set-ody-token "<your_auth_token>"

# 5. 下载新卡并自动清洗、过滤 NSFW、切片、导入本机 RoleCraft-AI
python -m rc_pipeline.cli collect --channel 女性向 --limit 1 --import-user "<your_username>"

# 6. 离线批量清洗已有 SQL 人设文件与本地角色卡目录
python -m rc_pipeline.cli run-all `
  --companion-sql "./data/raw/companions.sql" `
  --discord-dir "./data/incoming/cards"

# 7. 推送已清洗的结构化档案与切片到 RoleCraft-AI
python -m rc_pipeline.cli push --base-url "http://127.0.0.1:8000" --username "<your_username>" --password "<your_password>"
```

## 产出目录（本地运行时生成，已忽略提交）

- `data/incoming/`：独立下载器状态、Token、清单与验真角色卡
- `data/normalized/companion_docs.jsonl`：清洗拆解后的 SQL 人设标准档案
- `data/normalized/discord_docs.jsonl`：清洗分诊后的社区角色卡标准档案
- `data/chunks/all_chunks.jsonl`：可直接入向量库的 11 维结构化切片
- `data/quarantine/quarantined.jsonl`：被过滤的未启用卡、双人机制卡、模拟器/工具壳子/外语卡及原因
- `data/reports/ingest_report.json`：全量统计、维度分布与待复核清单
