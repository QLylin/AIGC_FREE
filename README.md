# AIGC_FREE · 项目架构

一个「输入主题 → 自动分镜 → 文生图 → 图生视频 → 配音字幕 → 合成成片」的 Python 后端骨架。核心设计目标是：**把生图、生视频、配音、合成做成可插拔的 Provider，把流程编排与具体厂商解耦**。

---

## 1. 核心链路（生图生视频）

```mermaid
flowchart LR
    A[用户主题 / 提示词] --> B[ScriptService<br/>LLM 拆分成 N 个分镜]
    B --> C[ImageService<br/>文生图 · 统一风格/角色参考]
    C --> E[AudioService<br/>TTS 旁白 + 实测时长]
    E --> D[VideoService<br/>图生视频 · 运镜提示词]
    D --> F[Subtitle/Compose<br/>字幕对齐 + ffmpeg 合成]
    F --> G[(成片 URL)]

    B -.进度事件.-> H[EventBus → SSE/WebSocket]
    C -.进度事件.-> H
    E -.进度事件.-> H
    D -.进度事件.-> H
    F -.进度事件.-> H
```

关键点：
- **分镜（Scene）是一等公民**：每个分镜自带 `narration / image_prompt / motion_prompt / duration`。
- **风格一致性**：同一项目复用 `style` + `seed` + 首帧参考图，避免每幕画风漂移。
- **先配音再生视频**：TTS 接口只返回音频流、不返回时长，而分镜时长是 LLM 估的。先实测旁白时长再请求视频，字幕才不会超出画面，也不会为多出来的秒数白付钱。
- **可观测**：每个环节发布 `ProgressEvent`，前端通过 SSE 实时看到进度。

> 背景音乐（BGM）：已实现，通过 `BGM_PATH` + `BGM_VOLUME` 配置。BGM 会循环覆盖整片、按旁白长度截断，并以旁白为主混音（不拉长成片）。版权需自行确保。

---

## 2. 目录结构与分块职责

```
AIGC_FREE/
├── app/
│   ├── config.py              # 全局配置（pydantic-settings，全部来自环境变量）
│   ├── domain/                # 领域模型：VideoProject / Scene / TaskStatus
│   ├── api/                   # 接入层：FastAPI 路由与请求响应 Schema
│   ├── core/                  # 编排层：pipeline 状态机 + 进度事件
│   ├── services/              # 业务层：脚本/图片/视频/音频/合成 5 大能力
│   ├── providers/             # 适配层：抽象接口 + 厂商实现（OpenAI/Kling/Edge…）
│   ├── workers/               # 异步层：Celery App 与任务定义
│   └── infra/                 # 基础设施：DB / 对象存储 / 事件总线
├── tests/                     # 单元测试（含 Fake Provider 的流水线测试）
├── pyproject.toml
├── .env.example
└── docker-compose.yml         # postgres + redis + api + worker
```

| 分块 | 职责 | 不该做什么 |
| --- | --- | --- |
| `api` | 参数校验、鉴权、创建任务、推送进度 | 不写业务逻辑 |
| `domain` | 纯数据结构与状态枚举 | 不依赖 FastAPI / Celery |
| `core` | 串联服务、管理状态与事件 | 不直接调用第三方 SDK |
| `services` | 每个能力一个服务，做参数归一化、重试、结果落盘 | 不关心 HTTP 与队列 |
| `providers` | 屏蔽厂商差异，统一输入输出 | 不含业务编排 |
| `workers` | 把 pipeline 丢到后台执行 | 不实现生成逻辑 |
| `infra` | 数据库连接、文件存储、Pub/Sub | 不含领域规则 |

---

## 3. 状态机

```
PENDING → SCRIPTING → GENERATING_IMAGES → GENERATING_VIDEOS
        → GENERATING_AUDIO → COMPOSING → COMPLETED
                    ↘ FAILED / CANCELLED（任意环节）
```

状态由 `core/pipeline.py` 统一推进，每推进一步发布一次 `ProgressEvent(progress=0~1)`。

---

## 4. 技术选型

- Web: FastAPI + uvicorn
- 配置: pydantic-settings
- 队列: Celery + Redis（broker/result backend）
- 存储: 本地文件系统（开发、单机）/ S3 兼容对象存储（多副本部署时发布成片）
- 元数据: PostgreSQL + SQLAlchemy async
- 合成: ffmpeg（concat + 混音 + 烧字幕）
- AI 能力: LLM / T2I / I2V / TTS 全部通过 `providers/base.py` 抽象接入

---

## 5. 本地启动

### 无 API Key 的演示模式（推荐先跑通）

需要本机有 ffmpeg。

**在 VS Code 里一键运行**：直接用 VS Code 打开 `D:\project\AIGC_FREE`，按 `Ctrl+Shift+B`
（或 `Ctrl+Shift+P` → `Tasks: Run Build Task` → 选 `AIGC_FREE: 启动开发服务`）。
仓库自带 `.vscode/tasks.json` 和 `.vscode/settings.json`，会显式使用 Git Bash 与已装好依赖的
Python/npm，不需要安装任何扩展，也不依赖你全局终端配置。同理可运行「冒烟测试」和「后端测试」任务。

命令行等价写法：

```bash
bash scripts/dev.sh
```

脚本会生成 `.env`、自动定位 winget 安装的 ffmpeg、在没有 `OPENAI_API_KEY` 时切到
`demo` Provider（ffmpeg 生成纯色分镜图、静态视频片段和正弦占位音），拉起 API:8000
与前端:5173。Docker 未运行时会跳过 postgres/redis，使用内存仓储。

此时生成的视频是**占位素材，不是 AI 生成结果**。要接真实模型，在 `.env` 填好密钥并把
`LLM_PROVIDER / IMAGE_PROVIDER / VIDEO_PROVIDER / TTS_PROVIDER` 改回
`openai / openai / kling / edge`。

冒烟验证：

```bash
FFMPEG_BINARY=/path/to/ffmpeg.exe python scripts/smoke_demo.py
```

### 两种视频生成模式

由 `.env` 的 `VIDEO_MODE` 决定：

- `image2video`（默认）：脚本 → 文生图 → 图生视频 → 配音 → 合成。适合多分镜、需要跨镜头主体一致。
- `text2video`：脚本 → 文生视频 → 配音 → 合成，**跳过生图**，提示词直接一步成片。画面细节更丰富，适合单镜头。

切换到文生视频模式：

```bash
VIDEO_MODE=text2video
VIDEO_PROVIDER=demo      # 无密钥演示；真实接入改为 text2video
LLM_PROVIDER=demo
```

真实接入时，只需填 `T2V_API_BASE_URL / T2V_API_KEY / T2V_MODEL`，并把
`VIDEO_PROVIDER=text2video`。`app/providers/video/text2video_provider.py` 已实现
提交（带幂等键，避免 502 重试二次计费）→ 轮询 → 签名 URL 落盘；若厂商字段不同，
改该文件里 `_extract_task_id / _extract_status / _extract_video_url` 三个解析函数即可。

提示词采用四要素镜头语言（主体动作 + 单一运镜 + 光线氛围 + 结束状态），
模板在 `app/prompts/storyboard.txt`。

### 接真实模型的完整启动

#### 方式一：硅基流动（一个密钥覆盖全链路，推荐）

在 `.env` 填好 `SILICONFLOW_API_KEY`，并把四个 Provider 都设为 `siliconflow`：

```bash
LLM_PROVIDER=siliconflow
IMAGE_PROVIDER=siliconflow
VIDEO_PROVIDER=siliconflow
TTS_PROVIDER=siliconflow
SILICONFLOW_API_KEY=sk-...
SILICONFLOW_VIDEO_MODEL=MiniMaxAI/MiniMax-H3
```

已实现的 Provider：

| 环节 | 文件 | 说明 |
|---|---|---|
| 分镜 | `providers/llm/siliconflow_provider.py` | 兼容 OpenAI Chat 协议；不发 `response_format`（部分模型不支持） |
| 生图 | `providers/image/siliconflow_provider.py` | 适配 `image_size` 字段与 `images[0].url` 响应，临时 URL 立即落盘 |
| 视频 | `providers/video/siliconflow_provider.py` | 文生视频 + 图生视频（首帧锚定）；`POST /video/submit` → `POST /video/status` 轮询 |
| 配音 | `providers/tts/siliconflow_provider.py` | CosyVoice2 / MOSS-TTSD，读取二进制音频流 |

注意事项：

- 视频时长必须是 **5–15 的整数秒**，Provider 内部已钳制，超出范围不会打到厂商。
- 视频成片地址是**临时 URL**（约 1 小时过期），Provider 拿到后立即下载到 `storage`。
- 状态字段区分大小写（`InQueue` / `InProgress` / `Succeed` / `Failed`），解析器不做归一化。
- `SILICONFLOW_VIDEO_MODEL` 换成 Wan 系列前，需先在控制台开通对应模型，否则返回 `403 Model disabled`。
- 余额不足会返回 `402`，属于不可重试错误，Provider 不会做无谓重试。

#### 方式二：OpenAI + Kling

```bash
pip install -e ".[dev]"
cp .env.example .env          # 填入你的 API Key
docker compose up -d          # postgres + redis
uvicorn app.api.routes:app --reload
celery -A app.workers.celery_app:celery_app worker --loglevel=info
```

请求示例：

```bash
curl -X POST http://localhost:8000/api/v1/videos \
  -H 'Content-Type: application/json' \
  -H 'X-API-Key: <你的 API_KEYS 之一>' \
  -d '{"topic":"一只猫在赛博城市里漫步","style":"cinematic","scene_count":4}'
# 返回 project_id，再订阅 GET /api/v1/videos/{id}/events 看实时进度
```

---

## 6. 怎么扩展

- **新增生视频厂商**：继承 `VideoProvider`，实现 `image_to_video()`，在 `config.py` 加一个枚举值，在 `services/video.py` 的工厂里注册即可，pipeline 不用改。
- **新增环节**（如数字人口播）：在 `domain/models.py` 加字段、在 `services/` 加一个服务、在 `core/pipeline.py` 插入一步并新增一个 `TaskStatus`。
- **换模型不动业务**：所有厂商差异都收敛在 `providers/`，业务层只认 `GenerationResult`。

> 说明：当前代码是可运行的骨架，Provider 实现为示例适配器（OpenAI / Kling / Edge TTS 的调用形状），接入真实厂商时补齐鉴权与回调轮询即可。

---

## 7. 合规与安全

### 7.1 AI 生成内容标识

依据《人工智能生成合成内容标识办法》（2025-09-01 施行），成片必须同时具备两类标识：

| 类型 | 实现 | 位置 |
| --- | --- | --- |
| 显式标识 | ffmpeg `drawtext` 在**起始画面**烧录「AI生成」（半透明底、右下角，默认前 3 秒） | `app/services/ai_label.py` |
| 隐式标识 | 写入 mp4 元数据：`comment` / `description`（含服务提供者、内容编号、`AIGC=1`）/ `title` | `metadata_args()` |
| 播放周边提示 | 播放器下方常驻「本视频由 AI 生成」 | `frontend/src/components/VideoPlayer.tsx` |

配置项：`AI_LABEL_ENABLED`（默认 `true`）、`AI_LABEL_TEXT`、`AI_LABEL_FONT_SIZE`、`AI_LABEL_SECONDS`、`AI_LABEL_FONT_FILE`、`AI_LABEL_PROVIDER_NAME`。

> 显式标识依赖**中文字体**。镜像已内置 `fonts-noto-cjk`；本地运行时若日志出现「未找到可用的字体文件」，请安装中文字体或在 `.env` 指定 `AI_LABEL_FONT_FILE`。关闭标识属于合规风险，仅限内部测试。

### 7.2 内容审核

提交任务时先过 `app/services/moderation.py` 的关键词审核，命中即返回 `400 content_rejected`，不产生任何 AI 调用费用。当前是轻量本地规则，接入厂商审核接口时替换 `check_topic` 实现即可。

### 7.3 鉴权与费用保护

| 机制 | 配置 | 说明 |
| --- | --- | --- |
| API Key | `API_KEYS` | 逗号分隔多把；**为空即关闭鉴权，仅限本地** |
| 读接口限流 | `RATE_LIMIT_PER_MINUTE` | 每身份每分钟请求数 |
| 提交限流 | `RATE_LIMIT_CREATE_PER_MINUTE` | 提交会触发付费调用，默认更严 |
| 全局并发 | `MAX_CONCURRENT_PROJECTS` | 同时在跑任务上限 |
| 每身份并发 | `MAX_CONCURRENT_PROJECTS_PER_KEY` | 防止单密钥刷爆余额 |
| 每日额度 | `DAILY_PROJECT_QUOTA_PER_KEY` / `DAILY_PROJECT_QUOTA` | 按自然日限「能烧多少」，超限 429 + `Retry-After` 到次日零点 |
| **视频段数预算** | `DAILY_VIDEO_SEGMENTS_PER_KEY` / `DAILY_VIDEO_SEGMENTS` | 按「一次视频调用 = 一段」计，**提交时按 `scene_count` 预扣**，不够直接 429 |
| 单任务分镜上限 | `MAX_SCENE_COUNT` | 压在请求体 `le=20` 的硬约束之内，默认 6 |
| 任务归属 | `owner_id` | 列表/查询按 key 隔离，越权读取返回 404 |

**为什么分钟限流不够**：每分钟 6 次听着很严，算下来一天仍允许 8640 次提交——一个泄漏的 key 缓慢刷一整天，足以清空余额。所以另加一层按日配额，两个维度都卡。

**为什么按任务数的日配额也不够**：一个任务可能 1 个分镜，也可能 20 个，成本差 20 倍。真正贴着账单走的是「视频接口被调了几次」，所以再加一层按段数计的预算，并且在**提交时预扣**——等 worker 生成到第 N 个分镜才发现预算不够，前面几段的钱已经花掉，任务还会失败，比直接拒绝更糟。

预扣不是自动退还的：失败任务通常已经调用过 LLM / 生图 / 配音。只有「落库失败」这类一分钱都没花的路径才回滚额度，否则一次数据库抖动就会永久吃掉当日预算和一个并发槽位。

`scripts/deploy.sh` 在 `API_KEYS` 为空时会**拒绝部署**。

#### 护栏状态存在哪：`GUARD_BACKEND`

上面这些计数器（限流窗口、并发闸门、日配额、段数预算）和幂等占位表都放在**进程内存**里，默认 `GUARD_BACKEND=memory`。这对单实例完全够用，但多副本部署时会失效：

> 3 个 API 副本 × `DAILY_VIDEO_SEGMENTS=12` → 实际放出 36 段。护栏看着在，实际被放大 3 倍。

改 `GUARD_BACKEND=redis` 后，这些状态搬到 Redis，所有副本读同一份计数：

| 状态 | Redis 结构 | 原子性 |
| --- | --- | --- |
| 滑动窗口限流 | ZSET（score = 毫秒时间戳） | Lua：裁剪 + 计数 + 写入一次完成 |
| 并发闸门 | ZSET（score = 成员过期时刻） | Lua：清理过期 → 判重 → 双上限校验 → 双写 |
| 日配额 / 段数预算 | STRING 计数器 + 到期清零 | Lua：两个计数器一起校验、一起自增 |
| 幂等占位 | STRING（`SET NX EX`） | `SET NX` 天然原子，完成/释放按指纹校验 |

两个设计取舍值得说明：

1. **必须用 Lua，不能用「先 GET 再 SET」**。分两步时两个并发请求会同时通过检查、同时写入，限流直接漏掉，配额会超发。
2. **闸门成员带过期时刻**。worker 崩溃没走到 `release` 时，成员到点自动消失，不会永久占死槽位——这比内存实现多一层兜底（内存实现只能靠进程重启）。

**Redis 挂了怎么办**：不会让提交入口 503，而是自动降级到进程内存，并熔断 `GUARD_REDIS_FALLBACK_SECONDS` 秒（默认 30），期间不再尝试 Redis、也不每个请求都等一次超时。降级期间保护力度变弱（回到 N 倍额度），但服务可用——护栏是防雪崩的，不是法定账本。降级次数记在 `aigc_guard_fallback_total` 指标里。

启动自检会在 `QUEUE_BACKEND=celery` + `GUARD_BACKEND=memory` 时告警，因为这是最容易踩的组合。

#### 提交幂等（`Idempotency-Key`）

提交是会真花钱的接口，而线上最常见的事故不是「请求没到」，是「请求到了、钱花了、响应丢了」。客户端一重试就会再建一个任务、再扣一次配额。带上 `Idempotency-Key` 头后：

| 情形 | 行为 |
| --- | --- |
| 首次 | `202`，正常创建 |
| 同 key 同请求体，已完成 | `200`，返回同一任务，**不再扣配额、不再跑流水线** |
| 同 key 同请求体，处理中 | `409`，让客户端稍后用同一 key 重试 |
| 同 key 不同请求体 | `409`，客户端 bug，不做猜测 |
| 不带该头 | 每次新建（老行为，兼容） |

幂等检查放在限流**之前**——否则客户端一重试就把自己限流掉，最坏情况是第一次其实成功、后面全是 429。执行失败（审核拒绝、落库失败）会释放占位，同一个 key 能重新提交。

边界：默认状态在进程内存，多副本时各副本独立判断；`GUARD_BACKEND=redis` 后改写为 `SET NX EX` 占位，跨副本共享同一份判断（见上一节的取舍说明）。

#### 健康与就绪

`/health` 是 liveness，只说明进程还活着，**不查依赖**——数据库抖动时若 liveness 失败，编排会不停重启容器，而重启解决不了「数据库不可用」，只会打断正在跑的任务。`/ready` 才会检查 `REPOSITORY=db` 时的数据库、`EVENT_BUS=redis` 时的 Redis、以及存储配置，不可用返回 `503`。两者都免鉴权（探针不会带 `X-API-Key`），`docker-compose.yml` 的 healthcheck 用的是 `/ready`。

### 7.4 密钥管理

**密钥只有一个来源：`.env`（或进程环境变量）。** 代码里一律通过 `app.config.Settings` 读取，源码、文档、脚本、测试中不出现真实密钥。

`.env` 已被 `.gitignore` / `.dockerignore` 排除，但仍建议：

- 生产用容器编排的 secret 或云厂商 KMS 注入，不要提交进任何仓库
- 密钥一旦在聊天、日志、截图中出现过，就视为已泄露，去厂商控制台轮换
- 不同环境使用不同密钥，便于按环境吊销

`API_KEYS` 一旦非空，所有接口（含 SSE）都必须带密钥。客户端两种填法：运行时在「API Key 设置」里填写（存 localStorage），或构建期设 `VITE_API_KEY`。测试夹具固定 `API_KEYS=""`，所以本地 `.env` 配了密钥不会让用例变成 401——鉴权行为只由用例自己显式声明。

配套工具与护栏：

| 工具 | 作用 |
| --- | --- |
| `.env.example` | 完整脱敏模板，所有密钥留空，新环境从这里复制 |
| `python scripts/sanitize_env.py` | 从当前 `.env` 生成 `.env.sanitized`：密钥清空、URL 密码打码、本机路径泛化，可直接分享 |
| `tests/unit/test_secrets_policy.py` | 扫描全仓库，出现 `sk-…` / `AKIA…` / 私钥块即测试失败 |
| `tests/unit/test_sanitize_env.py` | 保证脱敏脚本真的清空密钥而不是只改注释 |
| `app/infra/logging_redaction.py` | 日志全局脱敏：`api_key=` 只打码值保留参数名，厂商前缀密钥整段替换 |

**「密钥只在 `.env`」不等于「密钥只出现在 `.env`」。** 实际运行中至少三条路径会把它带出来，所以光靠“不写进代码”不够：

1. SSE 事件流只能用 query 传密钥（浏览器 `EventSource` 不支持自定义头），访问日志会把整行 URL 记下来
2. 厂商异常里可能带完整请求 URL（含 `api_key=`），而失败原文会进数据库、SSE 和接口响应
3. 第三方 SDK 的 debug 日志、本地调试时随手打印的 headers

对应处理：日志层挂 `RedactionFilter`（root + uvicorn/celery），失败信息在落库前过一遍 `redact_known()`。`scripts/smoke_local.py` 里有一条断言直接检查服务访问日志不出现明文密钥——脱敏失效会立刻变红。

### 7.5 超时与重试（兜底）

原则：**重试只在 Provider 层做一次**。服务层再包一层会把 3 次放大成 9 次付费调用，图生视频这种分钟级任务会直接失控。

| 环节 | 机制 | 配置 |
| --- | --- | --- |
| 厂商调用重试 | 指数退避，不可重试错误立即抛出 | `PROVIDER_RETRIES` / `PROVIDER_BACKOFF` / `PROVIDER_MAX_BACKOFF` |
| 单次尝试上限 | `asyncio.wait_for` 包裹每次尝试，超时转可重试错误 | 各厂商 `*_TIMEOUT`、`EDGE_TTS_TIMEOUT` |
| 视频任务轮询 | 总时长 deadline，不是次数上限 | `SILICONFLOW/KLING_VIDEO_TIMEOUT` |
| 提交幂等 | `Idempotency-Key`，超时重试不会二次建单 | 自动生成 |
| ffmpeg 合成 | 子进程超时，挂起即中止 | `FFMPEG_TIMEOUT` |
| 音频/视频探测 | ffprobe 超时 | `PROBE_TIMEOUT`（代码内常量） |
| 远程素材下载 | httpx 超时 + 错误分类 | `DOWNLOAD_TIMEOUT`（代码内常量） |
| 数据库 | 连接超时、语句超时、池健康检查 | `DB_CONNECT_TIMEOUT` / `DB_COMMAND_TIMEOUT` / `DB_POOL_PRE_PING` |
| Redis | socket 连接/读写超时；发布失败重试后降级为告警 | `REDIS_SOCKET_TIMEOUT` / `REDIS_CONNECT_TIMEOUT` / `REDIS_PUBLISH_RETRIES` |
| SSE 事件流 | 心跳、定期回读数据库、总时长上限 | `SSE_HEARTBEAT_SECONDS` / `SSE_STATUS_POLL_SECONDS` / `SSE_MAX_SECONDS` |
| 前端请求 | 15s 超时；GET 失败重试一次，POST 不重试 | `VITE_API_TIMEOUT_MS` |

为什么 POST 不重试：提交会建单计费，网络抖动不等于没提交成功。前端把决定权交给后端幂等键，而不是盲目重发。

### 7.6 运维兜底行为

- **进度事件丢了**：SSE 每 `SSE_STATUS_POLL_SECONDS` 回读一次数据库，任务终态直接补发给前端
- **Redis 挂了**：发布失败重试后只记 WARNING，不中断已付费的生成任务
- **worker 挂了**：事件源结束时回读状态；若仍是终态则补发，否则由浏览器 EventSource 自动重连
- **SSE 连接超上限**：到达 `SSE_MAX_SECONDS` 主动关闭，交给前端重连，避免连接永久堆积

### 7.7 运行指标（/metrics）

`GET /metrics` 输出 Prometheus 文本格式，与业务接口同一套鉴权（抓取端需带 `X-API-Key`）。

| 指标 | 类型 | 用途 |
| --- | --- | --- |
| `aigc_http_requests_total{method,path,status}` | counter | 哪个接口在报错；`path` 用路由模板，不会按项目 id 膨胀 |
| `aigc_http_request_duration_seconds{path}` | histogram | 慢在哪 |
| `aigc_task_total{status}` | counter | 任务成功率（completed / failed / cancelled / error） |
| `aigc_tasks_inflight` | gauge | 当前在跑任务数，持续不降说明 worker 卡了 |

抓取配置示例（Prometheus）：

```yaml
scrape_configs:
  - job_name: aigc
    scrape_interval: 30s
    authorization:
      type: Bearer   # 或改用 headers: { X-API-Key: "..." }
    metrics_path: /metrics
    static_configs:
      - targets: ["api:8000"]
```

值得配告警的两条：`aigc_task_total{status="failed"}` 增长速率、`aigc_tasks_inflight` 长时间不下降。

实现上刻意**不引第三方库**（`app/infra/metrics.py`，约 150 行）：这项目是单进程形态，需要的就计数器、仪表、直方图三类。中间件用纯 ASGI 而非 `@app.middleware("http")`，避免 `BaseHTTPMiddleware` 给 SSE 长连接再加一层缓冲把心跳吞掉。

### 7.8 背景音乐与画幅

**BGM**（`BGM_PATH` / `BGM_VOLUME`）：

- 音乐通常短于成片，用 `-stream_loop -1` 循环 + `atrim` 截到成片长度，否则后半段会突然静音
- 混音用 `amix duration=first`，以旁白长度为准，BGM 不会把成片拉长
- BGM 默认压到 15% 音量（`BGM_VOLUME=0.15`），人声优先
- 路径配错不会让任务失败：降级为无 BGM，启动自检与合成日志都会留告警
- **版权**：程序不做任何来源校验，对外服务必须是已获授权曲目

**画幅**：合成阶段按项目 `aspect_ratio` 归一化（`size_for_aspect`，短边 720），保证交付比例与用户请求一致。但厂商生图默认出方图，图生视频的画面比例又跟着源图走，所以 16:9 目前是「方图 + 左右补边」。

想彻底消除黑边，打开 `IMAGE_SIZE_FROM_ASPECT=true`（按比例生图，16:9 → 1664x928）。**开启前必须先用一张图验证厂商接受该尺寸**——这条路径还没在真实账户上验过，所以默认关闭，避免整批任务卡在生图。


---

## 8. 容器部署

```bash
cp .env.example .env      # 填 API_KEYS 与厂商密钥
bash scripts/deploy.sh    # 构建 + 拉起 + 迁移 + 校验版本
```

`docker-compose.yml` 的编排顺序：

1. `postgres` / `redis` 健康检查通过
2. `migrate` 一次性执行 `alembic upgrade head`（成功后才继续）
3. `api` / `worker` / `beat` 启动，均 `depends_on: migrate: service_completed_successfully`

**容器内环境变量会覆盖 `.env`**：`DATABASE_URL` 指向 `postgres`、`REDIS_URL` 指向 `redis`，并强制 `REPOSITORY=db` / `EVENT_BUS=redis` / `QUEUE_BACKEND=celery`。如果沿用 `.env` 里的 `localhost` 与 `memory`，api 与 worker 会各自持有独立的内存仓储，提交的任务永远查不到——这是最容易踩的坑。

### 8.1 启动自检

`api` 与 `worker` 启动时会执行一次配置自检（`app/infra/preflight.py`），把「能启动但必然失效」的组合直接打进日志：

| 自检项 | 级别 | 后果 |
| --- | --- | --- |
| `QUEUE_BACKEND=celery` + `REPOSITORY=memory` | error | worker 看不到 API 内存里的任务，永久排队 |
| `QUEUE_BACKEND=celery` + `EVENT_BUS=memory` | error | 进度事件跨不了进程，SSE 停在初始状态 |
| 开 AI 标识但找不到中文字体 | error | `drawtext` 失败，合成中断 |
| `REPOSITORY=db` 但 `DATABASE_URL` 为空 | error | 仓储初始化失败 |
| `STORAGE_BACKEND=s3` 但 `S3_BUCKET` 为空 | error | 产物无处存放 |
| `STORAGE_BACKEND=s3` 但 `MEDIA_URL_PREFIX` 不是 http(s) | error | 产物地址指向本地静态路由，前端 404；预签名 URL 又会过期 |
| `STORAGE_BACKEND=s3` 但未装 boto3 | error | 上传直接失败 |
| `STORAGE_BACKEND` 非法值 | error | 存储选路失败 |
| `VIDEO_MODE` 非法值 | error | 流水线无法选路 |
| 未配置 `API_KEYS` | warning | 付费接口无鉴权 |
| `AI_LABEL_ENABLED=false` | warning | 缺少法定标识 |

error 级只告警不阻止启动，避免把本地调试堵死；生产请以日志为准。

### 8.2 部署后自检

```bash
docker build -t aigc-free:verify .
bash scripts/verify_container.sh
```

脚本不调用任何付费接口，只验证四件事：

1. 镜像内存在 `alembic.ini` / `migrations`，且系统有中文字体、`drawtext` 能画出「AI生成」
2. `migrate` 服务退出码为 0，`alembic current` 指向最新版本
3. 数据库里 `video_projects` 表存在，且迁移 0002 的 `owner_id` 列已生效
4. 临时注入 `API_KEYS` 启动 api：无密钥 / 错密钥返回 401，正确密钥返回 200

跑完自动停容器。数据卷保留，不会误删。

**不需要 Docker 也能验的部分**：`python scripts/smoke_local.py` 会真起一个 uvicorn，用 demo Provider（纯色画面 + 正弦音，不调任何付费接口）跑通「提交 → 出片」，断言 20 项：401/422/400 拦截、跨密钥越权 404、成片 h264 1280×720 + aac 音轨、隐式 AI 标识写入容器元数据、SSE 终态、以及访问日志无明文密钥。约 1 分钟出结果。

**CI 兜底**：`.github/workflows/ci.yml` 的 `image` job 在 push 时构建镜像并断言「`alembic.ini` / `migrations` 存在」「`fc-match` 能解析出 CJK 字体」「`drawtext` 真能画出中文」——这三条正是本机 Docker 不可用时无法本地验证的部分，交给 CI 每次 push 强制跑。同一条流水线还会跑 `ruff check app tests scripts`、`pytest`、前端 `typecheck / test / build`，以及上面那个本地冒烟脚本。


