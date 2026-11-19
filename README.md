# 多学科视觉知识生产工作台（试点）

本项目提供本地样例导入、图片质量检查、按来源采集批次、Codex 主/子 Agent 适配策略、视觉模型辅助标注、专家复核、许可追溯和 7 列 CSV + 图片 ZIP 导出。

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

选择来源并创建批次后，主 Agent 仅在该批次中排序，子 Agent 每来源生成 JSON 适配策略（html_images / json_list / sitemap / api_images / manual）；固定采集 Worker 按声明式适配信息抓取同站 HTML、JSON 列表与 sitemap 中的图片，采集仍需人工复核。模型输出保持待复核状态。

## 试点约束

- 每个 ZIP 必须含且仅含一份 CSV，字段和顺序固定为 `id,file,discipline,subfield,image_type,knowledge_point,description`，UTF-8 编码。
- 支持 JPEG/PNG；单 ZIP 最大 100 MB，最多 5000 条，每张图片最大 30 MB。
- 图片来源和许可仅用于内部追溯，不会加入正式 7 列 CSV。导出仅包含已通过复核、许可已填写且已确认核验的记录。
- 采集入口默认不按许可/授权状态拦截：`collector.policy=open` 时任意来源都会进入适配与采集尝试，`acquisition` 里的申请/采购/授权提示只写入事件供参考。`strict` 可恢复旧的拦截行为。
- 采集器仍禁止私网/非公网地址（可用 `collector.allow_private_hosts` 为内网镜像单独开启），限制同站域名、跳转次数、响应大小、频率和每来源条数；需要登录、验证码或付费的来源在无凭据时记录硬失败原因，不尝试绕过访问控制。
- 许可核验是导出前置条件：未核验记录不会进入正式 7 列 CSV，授权判断从采集入口前移到复核与导出闸门。
- 内置执行器支持公开 HTML（含 `srcset`、`og:image`、`<a>` 直链兜底）、模型声明的 `json_list` 分页接口与 `sitemap.xml`，均只解析 JSON/XML 结构，不执行模型生成的任意代码。PDF、压缩包、HF/云桶等仍需后续实现固定适配器；不支持的响应类型记为 `partial` 事件而不终止整批。
- Codex CLI 需安装在运行 FastAPI 的同一环境中。配置页的连接检查只验证模型 API，不验证 Codex CLI 能否运行批次，也不会在保存时自动发起模型调用。
- 这是单机试点：Codex CLI 由本机后端以只读 sandbox 启动，采集 Worker 不执行 Agent 生成的代码；任务状态落 SQLite，但运行中的 Python 后台线程不是进程崩溃可恢复的持久队列。尚未实现容器级 Agent 隔离或重启恢复调度。
- 本地元数据保存在 `data/app.db`，图片保存在 `data/images/`。两者均已加入 `.gitignore`。

## API

- `GET /api/dashboard`, `GET /api/batches`, `GET /api/records`
- `GET /api/sources`, `POST /api/sources/import`（multipart `file`，Excel）, `PATCH /api/sources/{id}`（`extra_hosts`、`access_policy`）
- `GET/POST /api/config/collector`（`policy`、`allow_private_hosts`、`max_pages`）, `POST /api/sources/{id}/credentials`（加密保存会话 Cookie/请求头）
- `POST /api/config/agent`, `POST /api/config/vision`, `POST /api/config/{kind}/models`, `POST /api/config/{kind}/test`
- `POST /api/batches/from-sources`, `GET /api/batches/{id}/sources`, `POST /api/batches/{id}/cancel`, `POST /api/batches/{id}/sources/{source_id}/retry`
- `POST /api/import`（multipart `file`）
- `GET /api/records/{id}`, `PATCH /api/records/{id}`
- `POST /api/records/{id}/review`, `POST /api/records/{id}/generate`
- `GET /api/export/{batch_id}`
