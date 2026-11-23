# 多学科视觉知识生产工作台（试点）

本项目提供自主探索公开图库、定期增量采集、按来源采集、本地样例导入、视觉模型辅助标注、专家复核、许可追溯和 7 列 CSV + 图片 ZIP 导出。

## 启动

需要 Python 3.11+ 和 Node.js 20+。

```bash
python3 -m venv backend/.venv
backend/.venv/bin/pip install -e backend
cp backend/.env.example backend/.env
backend/.venv/bin/uvicorn app:app --app-dir backend --reload --host 127.0.0.1 --port 8001
```

另开终端：

```bash
cd frontend
npm install
npm run dev
```

在浏览器打开 Vite 显示的本地地址。首页导入 `多学科视觉知识_1117(1).zip`，即可查看样例记录。

## 自主探索与每周续采

在「设置 → 自主探索与续采」用已保存的主 Agent 配置检查网页搜索。检查会调用 Responses 网页搜索并验证返回的出处，可能计费。搜索通过后，在「批次管理 → 新建采集批次」可选择学科、主题和目标图库数。省略学科时优先补齐覆盖较少的重点学科。

目标图库数和单批来源数均可按需填写。搜索按轮推进，达到目标或连续 3 轮没有发现新候选后停止，并在批次详情报告结果。搜索遵循 [数据集需求](docs/多学科专业视觉知识图文数据集_需求.md) 中的学科、图像类型和证据要求。来源工作簿可提供检索线索，Agent 也可以探索目录之外的网站。

Agent 把图库入口、出处和验证结果登记到来源台账，后续批次通过规范入口及别名匹配原来源。再次找到已登记且从未有图片入库的图库时，系统按台账中的接入与暂停状态补做首采。同一图库每批最多尝试一次。图库首次有合格图片入库时计入本批目标。图库最多试采 5 张不同样本，至少 3 张且至少 75% 通过本地质量、学科和主题筛查，才生成并回放验证 HTML、JSON 或 sitemap 适配器。台账可查看样本、许可线索和历史运行结果，也可重新验证或立即续采。

每周续采默认关闭。开启后，后端运行期间每 7 天更新已验证图库，恢复运行时补跑到期任务。每轮使用原适配器，按条目 ID、URL 和图片哈希去重。采集阶段保留每次扫描的分页设置，达到时保存进度。首采与续采均在新图入库前进行相关性筛查，通过后生成知识点。原 URL 上的图片替换按已有条目处理。自主采集使用受限的公开 HTTP(S) 连接并遵守站点 `robots.txt`。

## Agent 与视觉模型

在“系统配置”页分别设置 Agent 与视觉模型。Agent 使用 Codex CLI 和 OpenAI Responses 兼容接口；主 Agent 对用户选定的来源排序调度，每个子 Agent 为一个来源给出受限的适配策略。视觉模型使用独立的 OpenAI Chat Completions 兼容接口，支持图片输入，可配置低成本模型。

「获取模型」用当前表单的 Base URL 和 API Key 读取模型列表，不需要先保存或填写模型 ID。若服务不提供模型列表，仍可直接输入模型 ID 后点击「检查连接」。连接检查会实际调用所填模型，可能计费；视觉检查只发送一张程序生成的测试图片，不发送工作区图片。

API Key 使用本地 Fernet 密钥加密后保存于 `data/app.db`，加密主密钥在 `data/.secrets/provider.key`。备份时须同时保留数据库和密钥文件。也可用 `.env` 提供初始配置：

```dotenv
AGENT_API_BASE_URL=https://api.openai.com/v1
AGENT_API_KEY=your-key
AGENT_MAIN_MODEL=your-agent-model
AGENT_SUB_MODEL=your-agent-model
VISION_API_BASE_URL=https://api.openai.com/v1
VISION_API_KEY=your-vision-key
VISION_MODEL=your-vision-model
```

「手选来源」支持分页搜索和跨页保留勾选。创建批次后，主 Agent 分块排序，子 Agent 为每个来源生成声明式适配策略。固定采集 Worker 按适配信息抓取同站 HTML、JSON 列表与 sitemap 图片。记录保持待人工复核状态。

视觉筛查要求图中有足够细节支持一个可解释的具体知识点。不相关或不确定的新图只记采集观察。知识点采用一次生成加程序规则校验，要求具体主知识点、图像依据与知识解析，有效正文至少 200 字。依据和解析须共用至少两个不同的具体图像证据。未通过校验的生成结果会标为失败，可在「批次管理 → 运行详情 → 一键补跑 AI」重试，已通过筛查的图片复用识别结果。

在已结束的旧采集批次中，可从「运行详情 → 按新标准复核旧批次」手动提交符合条件的记录。复核重新判断相关性并为合格图片生成解析，保留原图和人工修改。导入样例、演示批次以及已人工编辑或审核的记录不参与。旧记录复核只在用户点击并确认后启动。

「图文审核」可按 AI 状态筛选，勾选本页图片或跨页处理全部符合条件的筛选结果。批量 AI 只处理已结束采集、尚未被人工编辑或审核的待处理或失败图片。运行结果会保留在审核页，关闭页面不影响任务。

## 试点约束

- 每个 ZIP 必须含且仅含一份 CSV，字段和顺序固定为 `id,file,discipline,subfield,image_type,knowledge_point,description`，UTF-8 编码。
- 支持 JPEG/PNG；单 ZIP 最大 100 MB，最多 5000 条，每张图片最大 30 MB。
- 图片来源和许可仅用于内部追溯，不会加入正式 7 列 CSV。导出仅包含已通过复核、许可已填写且已确认核验的记录。
- 采集入口默认不按许可/授权状态拦截：`collector.policy=open` 时任意来源都会进入适配与采集尝试，`acquisition` 里的申请/采购/授权提示只写入事件供参考。`strict` 可恢复旧的拦截行为。
- 每来源不设采集张数上限，单批不设图片总容量上限。可在「设置 → 采集策略」配置单张图片下载上限（默认 20 MiB，可设 1–100 MiB）和原图最低分辨率（默认不限，支持 720p、1080p、自定义长短边）。横图和竖图都按长边和短边判定，不达标直接跳过。下载和分辨率设置由来源任务启动时读取。
- 保留 JSON 翻页上限和请求间隔。采集器限制域名、跳转次数和响应大小，默认禁止私网/非公网地址（可用 `collector.allow_private_hosts` 为内网镜像单独开启）；需要登录、验证码或付费的来源在无凭据时记录硬失败原因，不尝试绕过访问控制。
- 许可核验是导出前置条件：未核验记录不会进入正式 7 列 CSV，授权判断从采集入口前移到复核与导出闸门。
- 内置执行器支持公开 HTML（含 `srcset`、`og:image`、`<a>` 直链兜底）、模型声明的 `json_list` 分页接口与 `sitemap.xml`，均只解析 JSON/XML 结构，不执行模型生成的任意代码。PDF、压缩包、HF/云桶等仍需后续实现固定适配器；不支持的响应类型记为 `partial` 事件而不终止整批。
- Codex CLI 需安装在运行 FastAPI 的同一环境中。配置页的连接检查只验证模型 API，不验证 Codex CLI 能否运行批次，也不会在保存时自动发起模型调用。
- Codex CLI 由本机后端以只读 sandbox 启动，Worker 使用经过校验的适配规则。自主探索保存搜索轮次、候选和当前结果页，图库续采保存分页断点。后端重启可恢复自主探索和续采任务。中断的旧批次复核、手选来源任务和单独发起的图库重新验证可手动重试。
- 本地元数据保存在 `data/app.db`，图片保存在 `data/images/`。两者均已加入 `.gitignore`。

## API

- `POST /api/batches/discovery`（`name`、`discipline`、`topic`、`target_sources`）, `POST /api/config/discovery/search-check`, `GET/POST /api/config/discovery`
- `POST /api/sources/{id}/run`（`revalidate`、`discipline`）, `PATCH /api/sources/{id}/schedule`（`paused`）
- `GET /api/dashboard`, `GET /api/batches`, `GET /api/records`（支持 `vision_state` 筛选及分页）
- `GET /api/sources`（`limit`、`offset` 和 `manual_available`）, `POST /api/sources/import`（multipart `file`，Excel）, `PATCH /api/sources/{id}`（`extra_hosts`、`access_policy`）
- `GET/POST /api/config/collector`（`policy`、`allow_private_hosts`、`max_pages`、`max_image_mib`、`resolution_mode`、`custom_long_edge`、`custom_short_edge`）, `POST /api/sources/{id}/credentials`（加密保存会话 Cookie/请求头）
- `POST /api/config/agent`, `POST /api/config/vision`, `POST /api/config/{kind}/models`, `POST /api/config/{kind}/test`
- `POST /api/batches/from-sources`, `GET /api/batches/{id}/sources`（`source_offset`、`candidate_offset`，含 AI 任务统计）, `POST /api/batches/{id}/cancel`, `POST /api/batches/{id}/sources/{source_id}/retry`, `POST /api/batches/{id}/vision/retry`, `POST /api/batches/{id}/vision/recheck`
- `POST /api/import`（multipart `file`）
- `GET /api/records/{id}`, `PATCH /api/records/{id}`
- `POST /api/records/{id}/review`, `POST /api/records/{id}/generate`
- `POST /api/records/vision/jobs`（按记录 ID 或筛选条件提交）, `GET /api/records/vision/job`（查看最近一次任务）
- `GET /api/export/{batch_id}`
