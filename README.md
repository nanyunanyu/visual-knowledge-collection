# 多学科视觉知识生产工作台（试点）

本项目提供自主探索公开图库、定期增量采集、按来源采集、本地样例导入、视觉模型辅助标注、专家复核、许可追溯和 7 列 CSV + 图片 ZIP 导出。

## 本地启动

需要 Docker Compose。PostgreSQL 使用本地已有的 `postgres:16-bookworm` 镜像，监听 `127.0.0.1:15432`。仓库根目录下运行：

```bash
docker compose up -d --build --wait
```

工作台入口为 `http://127.0.0.1:18080`。如已有 `backend/.env`，Compose 读取其中的模型配置。新环境可以复制 `backend/.env.example`，或在工作台设置页配置模型。数据库和 Redis 使用命名卷。API、采集和视觉进程共享 `data/images/` 与 `data/.secrets/`。重启服务时保留这两个目录和命名卷。

### 运行结构

- FastAPI 启动 4 个 HTTP 进程。HTTP 路由位于 `backend/app/api/`，通过业务服务调用采集、图库、审核和配置模块。
- 采集 Worker 有 8 个执行槽，入库前的识图与采集共用这些槽。它处理手选来源、图库发现、续采和相关性筛查。通过筛查的图片与后续视觉生成任务在同一事务内入库。
- 视觉 Worker 有 8 个执行槽。它处理知识点生成、人工触发的复核和失败补跑。
- Beat 调度维护 Worker。业务写入与待投递任务同一事务提交，维护 Worker 将任务投递到 Redis 并检查超时租约。重复消息由 PostgreSQL 的任务状态和执行序号去重。中断的付费调用进入失败状态供手动重试。已经保存断点且本轮尚未发起外部模型调用的图库任务可自动恢复。
- SQLAlchemy 管理 PostgreSQL 事务和连接池。Alembic 独立升级数据库。采集和审核相关的查询与写入由各业务模块及 `backend/app/repositories/` 管理。图像落盘与采集审计由共享入库服务处理。

### 回归测试

```bash
python3 -m venv backend/.venv
backend/.venv/bin/pip install -e 'backend[test]'
docker compose up -d postgres
docker compose exec -T postgres createdb -U workbench visual_knowledge_test
TEST_DATABASE_URL=postgresql://workbench:workbench-local-dev@127.0.0.1:15432/visual_knowledge_test \
  backend/.venv/bin/pytest -q backend/tests
npm --prefix frontend ci
npm --prefix frontend run build
```

测试会为用例创建独立 PostgreSQL schema。并发验收使用独立 Compose 项目及离线模型响应，可与正式本地工作台并行运行。

```bash
docker compose -p visual-knowledge-acceptance -f compose.yaml -f deploy/compose.acceptance.yaml up -d --build --wait
DATABASE_URL=postgresql://workbench:workbench-local-dev@127.0.0.1:25432/visual_knowledge_acceptance \
  PYTHONPATH=backend backend/.venv/bin/python scripts/check_concurrency.py
docker compose -p visual-knowledge-acceptance -f compose.yaml -f deploy/compose.acceptance.yaml down
```

### 从旧版 SQLite 切换

先停止使用 SQLite 的旧版服务和采集脚本。以下命令从仓库根目录执行。`--dry-run` 会用空的演练数据库验证整个导入事务并回滚。

```bash
umask 077
mkdir -p data/backups
backup=$(mktemp -d "$PWD/data/backups/cutover-$(date +%Y%m%d-%H%M%S)-XXXXXX")
export PYTHONPATH="$PWD/backend"
backend/.venv/bin/python -m app.commands.migrate_sqlite "$backup/app.db" \
  --backup-from data/app.db --backup-only
cp -Rp data/images data/.secrets "$backup/"

# 先升级空的目标库，再导入备份。
docker compose up -d postgres
docker compose run --rm --build --no-deps migrations
export DATABASE_URL=postgresql://workbench:workbench-local-dev@127.0.0.1:15432/visual_knowledge
backend/.venv/bin/python -m app.commands.migrate_sqlite "$backup/app.db" --data-dir "$backup"
docker compose up -d --build --wait
```

导入程序校验 SQLite 完整性、图片路径和加密配置，逐表比对 PostgreSQL 数据，并记录快照摘要。重复导入同一快照会返回 `already_imported`。

切换后如需回到 SQLite，先停止新工作台及后台 Worker，并保留 PostgreSQL 卷及其切换后写入。若已有新写入，切回前需先核对并同步这些变化。将切换备份中的 `app.db`、`images/` 和 `.secrets/` 放到旧版工作区的 `data/`，再用切换前的代码启动旧版服务。已生成的切换备份包含 `legacy-code.tar.gz` 和 `SHA256SUMS`。

## 自主探索与每周续采

在「设置 → 自主探索与续采」用已保存的主 Agent 配置检查网页搜索。检查会调用 Responses 网页搜索并验证返回的出处，可能计费。搜索通过后，在「批次管理 → 新建采集批次」可选择学科、主题和目标图库数。省略学科时优先补齐覆盖较少的重点学科。

目标图库数和单批来源数均可按需填写。搜索按轮推进，达到目标或连续 3 轮没有发现新候选后停止，并在批次详情报告结果。搜索遵循 [数据集需求](docs/多学科专业视觉知识图文数据集_需求.md) 中的学科、图像类型和证据要求。来源工作簿可提供检索线索，Agent 也可以探索目录之外的网站。

Agent 把图库入口、出处和验证结果登记到来源台账，后续批次通过规范入口及别名匹配原来源。再次找到已登记且从未有图片入库的图库时，系统按台账中的接入与暂停状态补做首采。同一图库每批最多尝试一次。图库首次有合格图片入库时计入本批目标。执行器根据入口结构使用 HTML、JSON 或 sitemap 规则，从实际图片中做质量、学科和主题筛查。主 Agent 或子 Agent 的建议用于排序和定位栏目，已识别的公开分页由执行器继续遍历。台账可查看验证信息、许可线索和历史运行结果，也可重新验证或立即续采。

每周续采默认关闭。开启后，后端运行期间每 7 天更新已验证图库，恢复运行时补跑到期任务。每轮按当前页面提取图片和后续链接，按条目 ID、URL 和图片哈希去重。遇到旧静态规则或已失效的适配结构时，自动重新验证一次。图片目标为 0 时，沿已识别的栏目和分页扫描。单轮到达页数上限时公布断点和「待继续」状态。扫描结束且零新增时显示「无新增」。首采与续采均在新图入库前进行相关性筛查，通过后生成知识点。原 URL 上的图片替换按已有条目处理。自主采集使用受限的公开 HTTP(S) 连接并遵守站点 `robots.txt`。

批次管理支持项目、批次状态与关键词筛选。新建时可指定项目，也可在批次列表中改组。历史批次和未指定项目的任务归入「未分组」。

## Agent 与视觉模型

在“系统配置”页分别设置 Agent 与视觉模型。Agent 使用 Codex CLI 和 OpenAI Responses 兼容接口；主 Agent 对用户选定的来源排序调度，每个子 Agent 为一个来源给出受限的适配策略。在设置页可调整主 Agent 和子 Agent 的全局思考强度，默认 `high`。更改强度后需重新检查网页搜索。视觉模型使用独立的 OpenAI Chat Completions 兼容接口，支持图片输入，可配置低成本模型。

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

### 来源台账

「来源台账 → 导入来源」支持拖放或同时上传最多 5 个 XLSX、CSV、Markdown（`.md`）和 TXT 文件，每个不超过 20 MiB。标准表头直接映射；非标准表头和文字清单使用已配置的主 Agent（需要网关支持 Responses 结构化输出，不需要网页搜索）。Agent 不访问文件中的网址，也不替缺少网址的条目搜索入口。不要上传凭据或敏感信息。

处理由后台 Worker 执行，可在「导入任务」查看历史、重试失败文件或修正单条记录。合格来源直接登记，不自动采集；缺少名称或有效入口的条目修正后才入库。按规范入口或别名查重，已存在的来源只补空白说明字段，不覆盖已存配置。旧 XLSX 接口和图文 ZIP 导入仍可用。

台账支持全选本页、跨页勾选、全选筛选结果和排除个别来源。批量菜单提供新建采集批次、立即续采、暂停／恢复定期续采和修改采集策略。确认前先检查范围及跳过原因；确认后只处理预览内仍符合条件的来源。

视觉筛查要求图中有足够细节支持一个可解释的具体知识点。不相关或不确定的新图只记采集观察。知识点采用一次生成加程序规则校验，要求具体主知识点、图像依据与知识解析，有效正文至少 200 字。依据和解析须共用至少两个不同的具体图像证据。未通过校验的生成结果会标为失败，可在「批次管理 → 运行详情 → 一键补跑 AI」重试，已通过筛查的图片复用识别结果。

在已结束的旧采集批次中，可从「运行详情 → 按新标准复核旧批次」手动提交符合条件的记录。复核重新判断相关性并为合格图片生成解析，保留原图和人工修改。导入样例、演示批次以及已人工编辑或审核的记录不参与。旧记录复核只在用户点击并确认后启动。

「图文审核」可按 AI 状态筛选，勾选本页图片或跨页处理全部符合条件的筛选结果。批量 AI 只处理已结束采集、尚未被人工编辑或审核的待处理或失败图片。运行结果会保留在审核页，关闭页面不影响任务。

## 试点约束

- 每个 ZIP 必须含且仅含一份 CSV，字段和顺序固定为 `id,file,discipline,subfield,image_type,knowledge_point,description`，UTF-8 编码。
- 支持 JPEG/PNG；单 ZIP 最大 100 MB，最多 5000 条，每张图片最大 30 MB。
- 图片来源、许可和署名仅用于内部追溯，不会加入正式 7 列 CSV。导出包含已通过复核且图片检查通过的记录，不要求填写许可或署名。
- 采集入口默认不按许可/授权状态拦截：`collector.policy=open` 时任意来源都会进入适配与采集尝试，`acquisition` 里的申请/采购/授权提示只写入事件供参考。`strict` 可恢复旧的拦截行为。
- 每来源不设采集张数上限，单批不设图片总容量上限。可在「设置 → 采集策略」配置单张图片下载上限（默认 20 MiB，可设 1–100 MiB）和原图最低分辨率（默认不限，支持 720p、1080p、自定义长短边）。横图和竖图都按长边和短边判定，不达标直接跳过。下载和分辨率设置由来源任务启动时读取。
- 保留 JSON 翻页上限和请求间隔。采集器限制域名、跳转次数和响应大小，默认禁止私网/非公网地址（可用 `collector.allow_private_hosts` 为内网镜像单独开启）；需要登录、验证码或付费的来源在无凭据时记录硬失败原因，不尝试绕过访问控制。
- 许可和署名可以留空。导出只看复核是否通过以及图片检查是否通过，不再把许可核验或用途范围当作前置条件。
- 内置执行器支持公开 HTML（含 `srcset`、`og:image`、`<a>` 直链兜底）、模型声明的 `json_list` 分页接口与 `sitemap.xml`，均只解析 JSON/XML 结构，不执行模型生成的任意代码。PDF、压缩包、HF/云桶等仍需后续实现固定适配器；不支持的响应类型记为 `partial` 事件而不终止整批。
- Codex CLI 随镜像安装，由采集 Worker 启动。配置页的连接检查只验证模型 API，不验证 Codex CLI 能否运行批次，也不会在保存时自动发起模型调用。
- Codex CLI 由采集 Worker 以只读 sandbox 启动，Worker 使用经过校验的适配规则。自主探索保存搜索轮次、候选和当前结果页，图库续采保存分页断点。维护 Worker 根据断点和任务状态恢复自主探索和续采。中断的旧批次复核、手选来源任务和单独发起的图库重新验证可手动重试。
- 运行时元数据保存在 PostgreSQL 中，原图保存在 `data/images/`。旧版 `data/app.db` 可用作迁移源。

## API

新版前端使用 `/api/v1`。旧版 `/api` 保留一版兼容期。

- `POST /api/v1/batches` 接收 `kind: "manual"` 或 `kind: "discovery"`。前者提交 `source_ids`，后者提交学科、主题、来源目标和图片目标。
- `POST /api/v1/records/{id}/generate` 以及批次和审核任务提交返回 `202`。使用 `GET /api/v1/jobs/{id}` 查看状态和结果，使用 `GET /api/v1/jobs` 按批次、来源、记录或任务类型查找任务。
- `GET /api/v1/dashboard`、`GET /api/v1/batches/{id}/sources`、`GET /api/v1/records` 分别提供仪表板、批次详情和分页审核记录。
- `GET /api/v1/settings` 提供采集和模型配置摘要。`/api/v1/settings/discovery/search-check` 检查搜索配置。
- `POST /api/v1/import` 接收图片与 CSV 的 ZIP，`POST /api/v1/sources/import` 接收来源 Excel。`GET /api/v1/export/{batch_id}` 下载已通过复核且图片检查通过的记录。
- `POST /api/v1/sources/imports` 异步上传来源文件（multipart `files`），配套列表、详情、重试和单条修正；`POST /api/v1/sources/bulk/preview` 与 `POST /api/v1/sources/bulk/{id}/execute` 提供范围预览和确认执行。
