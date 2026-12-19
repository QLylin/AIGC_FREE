# 智绘工坊 · 在线创作台（web-demo）

单端口 FastAPI 服务：多角色 Agent 策划 + 逐幕可控的真视频生成。

## 运行

```bash
pip install -r requirements.txt
python start.py            # 读取 PORT，默认 8000
```

无需 ffprobe：只有 `imageio-ffmpeg` 自带的 ffmpeg 也能跑，探测会退化成解析 `ffmpeg -i` 的 stderr。
所有 ffmpeg 子进程都带 `-nostdin`，在无终端环境（systemd / 容器 / 后台进程）下不会被 stdin 卡死。

## 结构

- `server.py`  HTTP 接口（方案 / 逐幕生成 / 延长 / 合成 / 作品库 / 批量任务轮询）
- `agents.py`  导演、编剧、分镜设计、抽卡、音频设计五个角色
- `llm.py`     OpenAI 兼容模型客户端（硅基流动 / DeepSeek / OpenAI / Gemini / 自定义）
- `pipeline.py` 文生图 → 配音 → 图生视频（异步提交 + 轮询）
- `media.py`   ffmpeg 画质层：探测、抽末帧、缩略图、字幕、拼接与混音
- `index.html` / `styles.css` / `app.js` 三栏工作台（含分镜级生产台）
- `cloud.js`  云端账号与隐私隔离层：手机号验证码 / 微信扫码登录、云端记录与素材读写；登录后换取后端 HttpOnly 会话 Cookie
- `auth.py`   服务端鉴权：云端 access_token 校验、内测邀请码、HMAC 会话 Cookie、请求归属识别
- `limits.py` 内测防护阈值：滑动窗口限流、单账号并发保护、每日上传额度账本、磁盘水位与配额
- `intents.py` 意图图谱：角色/场景/风格/情绪/节奏/镜头作为一等公民节点，独立存画布目录 `intents.json`，支持影响闭包（改一处只算受影响的镜头）
- `style_dna.py` 风格 DNA：色调/质感/景别/运镜/节奏/音色 + 视觉锚点图，独立存画布目录 `style_dna.json`，支持抽取、注入新幕与一致性对比
- `versions.py` 版本 DAG：A/B/C 分支、回放路径、并排评选、归档召回，独立存画布目录 `versions.json`，引用 P18 的 history 快照
- `budget.py` 预算感知调度：节点成本估算、预算切批、增量重生成计划、每日额度账本，独立存画布目录 `budget.json`，把意图图谱的影响闭包接到执行上
- `legal.html` 内测版服务条款与隐私说明（`/legal`）
- `ops_backup.py` 运维备份/恢复脚本（资产库、角色、分享、模板、任务与额度账本）
- `vendor/workbuddy-cloud-sdk.js`  本地化的官方云服务 SDK（不依赖 CDN）

## 生产台能控制什么

对齐即梦 / LibTV 的可控项，每一幕独立设置，参数原样透传给厂商：

| 类别 | 能力 |
| --- | --- |
| 画面 | 首帧提示词、抽 3 张候选再选、参考图、更换首帧（镜头自动标记过期） |
| 运镜 | 12 种运镜 × 运动幅度 1–10，拼成英文运镜提示词 |
| 首尾帧 | 尾帧提示词 → 出尾帧；厂商侧以 `first_frame` / `last_frame` 两个角色传入 |
| 采样 | 种子（同种子可复现）、负向提示词 |
| 时长 | 3 / 5 / 8 / 10 秒四档，旁白更长时自动按旁白加长而不是压短镜头 |
| 延长 | 抽上一段末帧续写 3 秒，接在同一幕后，标记「N 段」，合成时按各段实测求和 |
| 声音 | 逐幕音色、合成旁白、BGM 上传 + 音量、旁白自动闪避 BGM |
| 成片 | 720p / 1080p、字幕位置与字号、AI 标识开关、转场（硬切 / 淡入淡出）、无损副产物 |

## 画质策略（同款模型同效果）

合成时先判断是否需要「动画面」，不需要就绝不二次编码：

- **copy 模式**：所有片段分辨率 / 帧率 / 编码一致，且没开字幕、标识、转场、补帧时，走
  concat 流拷贝（`-c:v copy`），画面与模型原片逐帧一致，成片时长精确等于各段之和。
- **encode 模式**：只要烧字幕 / 标识 / 淡入淡出 / 需要补帧，就整体只编码一次，`crf 16` +
  `yuv420p` + 24fps，同时可产出 `final-clean.mp4`（纯流拷贝、无字幕无标识）给二次剪辑。

接口返回 `mode` / `note` / `size_text`，界面直接把策略与理由写在成片说明里。

## 性能

- 逐幕三段（画面 / 旁白 / 镜头）各自 `asyncio.gather` 并行，信号量限流：生图 3、配音 4、镜头 2，
  可用 `CC_IMAGE` / `CC_AUDIO` / `CC_VIDEO` 覆盖。
- 服务端再加一道 `VIDEO_GATE`（`CC_VIDEO_SERVER`，默认 2），避免多标签页叠加把厂商并发打满。
- 前端批量轮询 `GET /api/jobs?ids=a,b,c`：一屏三幕只有一个轮询流，日志按任务去重。
- 素材与元数据落盘（`meta.json`），换浏览器、服务重启后按会话恢复。

## 账号与隐私隔离

线上版本是多人系统：未登录只能看到登录页；登录后才加载创作数据。

- 登录方式：手机号验证码，或微信扫码。会话由云服务 SDK 维护，退出后立即回到登录页。
- 数据归属：`projects`（项目文本 / 设置 / 分镜方案）与 `records`（首帧、尾帧、抽卡候选、旁白、镜头、延长、成片）两表都带
  `owner_id DEFAULT auth.uid()`，并开启 RLS，四个操作（增 / 查 / 改 / 删）各自限定 `owner_id = auth.uid()`。
- 文件归属：图片 / 音频 / 视频上传到 `users/<uid>/projects/<project_id>/`，创作库只通过当前账号换取签名 URL。
- 「我的作品」改为只查当前登录用户的云端记录；旧的本地 `/api/gallery` 会枚举磁盘上全部会话，已停用并返回空列表。
- 本机 `127.0.0.1` / `localhost` 直连假厂商时自动跳过登录且不做云端留痕，方便离线调试；线上域名一律强制登录。前端隔离逻辑可用注入式假 Cloud 验证。

## 密钥

- 策划层密钥与媒体层（硅基流动）密钥都由浏览器随请求提交，服务端只在单次调用中使用，不落盘、不写日志、不进响应。
- 浏览器端默认只把密钥保存在 `sessionStorage`（关闭标签页即失效）；在参数面板主动勾选「在此设备记住密钥」后才落 `localStorage`，退出登录会清除已保存的密钥。

## 内测上线加固（P20）

线上默认 `AIGC_AUTH_MODE=cloud`：除 `/health`、`/api/config`、`/api/auth/*`、只读分享与静态页外，所有 `/api/*` 必须携带登录后签发的 HttpOnly 会话 Cookie。

- 登录流程：前端把 WorkBuddy Cloud `access_token`（与邀请码）提交 `POST /api/auth/login` → 后端向 `{AIGC_CLOUD_ENDPOINT}/.cloud/auth/v1/user/me` 校验 → 签发 HMAC-SHA256 签名 Cookie `aigc_sid`（`SameSite=Lax`、`HttpOnly`、线上默认 `Secure`，默认 7 天）。
- 资源归属：cloud 模式下账号 ID 只取签名 Cookie，忽略前端 `X-Owner-Id`；会话 `meta.json`、画布 `canvas.json`/`.owner` 记录归属，跨账号读/写/删/查任务一律拒绝或返回空/占位。
- 内测准入：`AIGC_INVITE_CODES`（逗号分隔，不区分大小写）配置后登录必须填邀请码。
- 限流与配额（单进程内存/本地账本，均可用环境变量覆盖）：
  - 限流：普通写 600/分、生成 30/分、上传 60/分、登录 15/分（按 IP），超限返回 429 + `Retry-After`；单账号并发生成/上传默认 4。
  - 配额：每日上传 300MB/账号（账本落盘 `.quotas.json`，重启不丢）、个人工作区 1GB、活跃会话 30、画布 30；后台任务排队上限 20；磁盘剩余低于 500MB 水位时先清理过期目录，仍不足返回 503。
- 安全：跨站 Origin 写请求 403；上传按文件魔数校验真实媒体类型（图片/视频/音频）且核对扩展名；统一安全响应头（CSP、`X-Frame-Options: DENY`、`Referrer-Policy`、`Permissions-Policy`、`nosniff`、反代 https 时 HSTS）与 API `Cache-Control: no-store`；访问日志对分享 token 打码，不记录查询串、Cookie 与密钥；cloud 模式关闭 `/docs` 与 `/openapi.json`。
- 分享：`/api/share/sh-*/` 与 `/api/share/sh-*/asset/*` 免登录只读，且仅放行该分享实际引用的媒体文件；成片/画布节点 URL 自动改写为分享只读路由，不暴露 `/api/asset`。
- 保留期：工作目录会话/画布默认 24 小时回收（`AIGC_RETENTION_HOURS`），资产库按账号保留。
- 运维备份（先停服务或在低峰执行）：

```bash
python ops_backup.py backup  --work-dir work --out backups      # 打包 _assets/_roles/_shares/_canvas_templates/.jobs.json/.quotas.json
python ops_backup.py list    --out backups
python ops_backup.py restore backups/xxx.tar.gz --work-dir work --yes
```

- 常用环境变量：`AIGC_AUTH_MODE=cloud|dev`（`dev` 仅本地/回归测试，允许 `X-Owner-Id`）、`AIGC_CLOUD_ENDPOINT`、`AIGC_CLOUD_PUBLISHABLE_KEY`、`AIGC_SESSION_SECRET`（未配置时启动随机生成，重启会使已登录 Cookie 失效，线上务必显式配置）、`AIGC_SESSION_TTL`、`AIGC_COOKIE_SECURE=0/1`、`AIGC_INVITE_CODES`、`AIGC_RL_*`、`AIGC_DAILY_UPLOAD_MB`、`AIGC_OWNER_DISK_MB`、`AIGC_DISK_WATERMARK_MB`、`AIGC_VIDEO_QUEUE_MAX`、`AIGC_MAX_SESSIONS_PER_OWNER`、`AIGC_MAX_CANVAS_PER_OWNER`、`AIGC_RETENTION_HOURS`。
- `/health` 返回 `build / auth_mode / disk_free_mb / active_jobs / video_queue_max / retention_hours / session_secret`，供发布与监控探活。

## 意图图谱（P21 · 第一步：数据结构）

把角色 / 场景 / 风格 / 情绪 / 节奏 / 镜头语言从「提示词里的词」提升为有稳定 ID、有版本、有绑定关系的一等公民节点。目标：改一个意图时只重生成相关镜头，其余保持像素级一致。

- 数据独立存到画布目录的 `intents.json`，不并入 `canvas.json`：**旧画布没有该文件也能照常打开**（读到空图谱，零破坏兼容）。
- 六类意图：`character / scene / style / emotion / pacing / camera`；每条含 `id / type / name / value / source / enabled / version / bindings`。
- 从创作台「导入会话到画布」自动播种：会话风格 → style，各幕语气/运镜去重 → emotion/camera，角色名 → character；style 绑到全部视觉节点，emotion/camera 按「第 N 幕」绑到对应节点。
- 版本与身份稳定：前端只提交 `type/value/bindings` 时，服务端按 `type+value` 复用上一版 `id`，内容没变不涨版本，避免误判。
- 影响闭包：`POST /api/canvas/intents/{cid}/impact` 传入变更的意图 ID 与画布连线，返回 `direct`（直接绑定节点）+ `downstream`（沿 `from→to` 传递的依赖节点）。画布「意图」面板点选即可查看。
- 接口：`GET /api/canvas/intents/{cid}`（旧画布返回空图）、`POST /api/canvas/intents/{cid}`（保存）、`POST .../impact`（闭包）；均按账号归属隔离，跨账号 404。

> 意图图谱的数据结构、持久化、播种、闭包计算与可视化已完成。把闭包接到「只重生成受影响节点」的实际执行、版本分支/并排对比、预算感知调度，属后续步骤。

## 风格 DNA（P22 · 第二步：项目级风格记忆）

把「风格」从每段提示词里重复写的词，提升为一份可复用、可人工编辑的结构化设定，让新镜头自动继承、并可检查已有镜头是否遵守。与意图图谱的分工：**意图图谱管「改一处影响哪些镜头」，风格 DNA 管「所有镜头该长成什么样」**。原则是自动抽取只给「可人工修正的默认值」，不做黑箱。

- 数据独立存到画布目录的 `style_dna.json`，不并入 `canvas.json`：旧画布无该文件返回默认空 DNA（零破坏兼容）。
- 六个维度：`palette / texture / shot / motion / pace / sound`（色调/质感/景别/运镜/节奏/音色）+ 视觉锚点图（最多 12 张，区分风格锚点/主体锚点）。
- 抽取：`extract_from_text` 从参考描述里保守识别维度关键词；`/extract` 接口给草案不落盘。
- 播种：`/seed` 从意图图谱（style/emotion/camera/pacing）+ 节点提示词抽一份草案；导入会话到画布时同步播种。
- 注入：`prompt_suffix` / `/apply` 把 DNA 拼成「统一风格设定」约束串，可追加或前置到新幕提示词。
- 一致性：`/consistency` 按关键词弱匹配对比每个镜头的覆盖率与缺失维度，给整体一致度；画布「风格DNA」面板可一键检查。
- 版本与身份稳定：内容变化才递增版本，锚点去重、字段截断、角色白名单；均按账号归属隔离，跨账号 404。
- 接口：`GET /api/canvas/style-dna/{cid}`、`POST .../style-dna/{cid}`（保存）、`POST .../seed`、`POST .../extract`、`POST .../apply`、`POST .../consistency`。

> 风格 DNA 的数据结构、抽取、播种、注入、一致性检查与可视化已完成。把锚点图真正接入多模态生成、一致性从「关键词弱匹配」升级为「视觉特征比对」，属后续步骤。

## 版本 DAG（P23 · 第三步：分支 / 回放 / 并排评选）

把「试了 A/B/C 三版，选一个，其余归档但可召回」变成一等公民。不重写 P18 已有的 `history/h-*.json` 快照与恢复机制，而是在其上加一层关系边（`versions.json`）。与风格 DNA 的分工：**风格 DNA 管「所有镜头该长成什么样」，版本 DAG 管「哪个方案被选中、其余怎么召回」**。

- 数据独立存到画布目录的 `versions.json`：旧画布无文件时，用现有 history 快照自动播种一条 main 分支（不写盘），零破坏兼容。
- 版本节点：`parent → children` 构成 DAG；`branch` 命名分支（main/A/B/C），每条分支有 head；状态 `active / archived`（归档不删除）；含评分、快照引用、意图/DNA 版本快照、标签。
- 派生分支：`/add` 从当前分支 head 派生；未指定 parent 时自动挂在 current 下，保持一棵连通 DAG；`auto_snapshot=1` 时先把当前画布留档。
- 回放：`/replay` 返回 root → 目标版本的完整路径（每步含标签与快照节点数），前端树视图可点选查看。
- 并排评选：`/compare` 取 2~4 个版本的元信息 + 快照内容 + 分叉点，标出评分最优；前端勾选后并排展示。
- 归档 / 召回：`/status` 切换 active ↔ archived；切换 current 用 `/current`。
- 接口：`GET /api/canvas/versions/{cid}`、`POST .../{cid}/add|current|status|score|compare|replay`；均按账号归属隔离，跨账号 404。

> 版本 DAG 的数据结构、派生、回放、评选、归档召回与可视化已完成。把「只重生成受影响节点」接到评选后的方案落地、以及真正的多模态成片并排播放，属后续步骤。

> 窄屏（≤780px）顶栏空间有限，意图图谱 / 风格 DNA / 版本分支 / 预算四个按钮会收起，统一从左侧「创作记忆」入口进入；桌面端顶栏直接可见。

## 预算感知调度（P24 · 第四步：增量重生成）

把前三步的数据结构真正接到执行上：意图图谱算出「改一处影响哪些镜头」，预算调度决定「在预算内先重生成哪些、花多少、还剩多少」。风格 DNA 管「长什么样」、版本 DAG 管「选哪版」，本模块管「怎么按预算增量落地」。

- 数据独立存到画布目录的 `budget.json`：旧画布无文件返回默认配置（单次预算 100、每日 500、依赖优先），零破坏兼容。
- 成本估算：按节点 kind（视频 ≫ 图像 > 音频 > 文本）、分辨率、时长档、候选数加权，得到与厂商无关的「信用点」，仅用于相对比较与预算约束，不等于真实账单。
- 三种调度策略：`dependency_first`（被依赖的先）、`cheapest_first`（便宜的先）、`scene_order`（按「第 N 幕」顺序）；排序后按预算切出可执行批次，超预算的节点标 `deferred` 延后，不执行。
- 增量闭包：计划可传 `intent_ids`（走意图图谱的 `impact_closure` 算受影响节点）、或直接传 `node_ids`；只纳入受影响节点，其余像素级不动。
- 每日额度账本：完成节点时把其成本记入当日账本，按天重置；计划同时受「单次预算」与「当日剩余额度」双重约束。
- 接口：`GET /api/canvas/budget/{cid}`（配置 + 今日已用/剩余）、`POST .../budget/{cid}`（保存配置）、`POST .../estimate`（成本预览，不落盘）、`POST .../plan`（生成增量计划）、`POST .../advance`（推进节点状态并记账）；均按账号归属隔离，跨账号 404。
- 前端画布「预算」面板：设置预算/额度/策略、填节点估算花费、生成增量计划（执行项 + 延后项 + 花费），今日额度实时显示；窄屏并入「创作记忆」统一入口。

> 预算调度的数据结构、估算、切批、账本与可视化已完成。把计划真正驱动「按批次重出图/视频」（执行器联动）、以及评选胜出方案一键落地为增量计划，属后续步骤。

## 批次执行器（P25 · 第五步：把预算计划真正跑成重生成）

P24 只产出「该重生成哪些节点、花多少」的计划，本步补上执行层：按计划步骤顺序逐节点真实生成、把结果回写画布节点、成功才记账，并支持取消与失败重试，让前三步+预算的数据结构闭环到实际产物。

- 新增 `executor.py`（纯逻辑状态机）：`runs.json` 存画布目录；批次状态 `queued → running → completed / partial / failed / cancelled`；步骤状态 `pending → running → done / failed / cancelled`；每次成功完成才把该步成本计入 `spent`，失败不扣额度。
- 服务端批次执行：`POST /api/canvas/budget/{cid}/execute` 按 `plan_id` 生成批次后台顺序执行；每步从 `canvas.json` 读取节点最新参数（改完提示词直接重试即可生效），文本/输出节点走聚合，图像/视频/音频走现有生成链路（免费或模型引擎）；结果通过统一回写函数落到节点并入库资产。同一计划执行中重复提交返回 409。
- 取消与重试：`POST /api/canvas/runs/{cid}/{run_id}/cancel` 中断当前生成、未完成步骤标 cancelled、已完成结果保留并已记账；`POST .../retry` 只把 failed 步骤重置回 pending 后重跑，已完成步骤不重跑、不重复扣费。服务重启遗留的 running 批次会被自动恢复为 failed 可重试。
- 账本联动：步骤真正落为 done 才通过 `budget.advance_plan` 记入当日账本（已取消/终态不扣额度）；同时修正 `budget.py`——`out` 汇总节点成本为 0 且排最后，`text` 节点成本 0 且排最前（先生成提示词）。
- 接口：`GET /api/canvas/runs/{cid}`（列表 + 每批次进度）、`POST .../budget/{cid}/execute`、`POST .../runs/{cid}/{run_id}/cancel`、`POST .../runs/{cid}/{run_id}/retry`；均按账号归属隔离，跨账号 404；旧画布无 `runs.json` 返回空列表。
- 前端画布「预算」面板新增「批次执行」区：执行计划 / 取消批次 / 重试失败项 / 刷新进度，展示每批次状态、进度百分比与逐节点结果/错误；执行期间每 1.5s 轮询进度，完成后自动刷新画布节点与今日额度。

> 批次执行器、账本联动、取消/重试与前端进度已完成。把「并排评选胜出方案」一键落地为增量计划、以及把多批次并行执行与跨设备恢复体验做深，属后续步骤。

## 意图路由（P26 · 第六步：自然语言 → 意图 → 计划草案）

P25 的执行器解决了「按计划真正重生成」，但计划的入口仍是手动选节点。本步补上最上层：用一句话描述想改什么，自动识别受限意图、算出影响节点、产出预算计划草案，再交给既有预算面板/批次执行器执行。核心设计是「快判层 + 可插拔 provider + 置信度门禁」，绝不把意图识别做成单点依赖。

- 新增 `router.py`（纯逻辑，可单测）：

  - **受限意图**：只输出 `action`（改风格/改某幕/重生成节点/切换候选/导出/追问）、`scope`（节点 id 或幕号）、`high_risk` 三个字段，不做自由生成；槽位（幕号、节点 id、改动描述）用规则从话里抽取。
  - **四 provider 可插拔、逐级降级**：`rules`（离线永远可用）→ `llm`（复用现有 `chat_json`）→ `jev` / `nemotron`（外部决策模型，走 OpenAI 兼容端点 + 复用 SSRF 校验）。任一外部 provider 不可达或返回非法都自动降级，并记录 `degraded_from` 原因；没配密钥功能不缺失。
  - **Jev / Nemotron 只做「快判断」**：把场景 + 受限问题（Choice 选动作/目标、Noul 判高风险）交给决策模型，取选项概率作置信度；慢思考（规划/创作）仍留给现有模型，符合「系统一/系统二」分工。
  - **置信度门禁**：≥0.85 自动出草案、0.6–0.85 必须预览确认、<0.6 回退需补充；高风险操作一律要求确认。
  - **动态规划草案**：显式节点 > 幕号 > 意图图谱影响闭包，解析出目标节点后调用 `budget.make_plan` 生成草案（不落盘、不执行），采纳时才写进 `budget.json` 成为可执行计划。

- 服务端接口（存画布目录 `router.json`，旧画布无文件返回空草案，跨账号 404）：`GET /api/canvas/router/{cid}`（草案 + 历史 + provider 列表）、`POST .../recognize`（只识别预览不落盘）、`POST .../draft`（识别并保存草案）、`POST .../adopt`（采纳为预算计划，带来源标记；低置信草案拒绝采纳）。外部端点配置可选填 Base URL / 模型 / 密钥。
- 前端画布「意图路由」面板：自然语言输入 + provider 选择（自动/规则/模型/Jev/Nemotron）+ 可选外部端点、识别预览、草案展示（动作/范围/置信度/来源/目标节点/花费/门禁）、一键采纳为预算计划并跳转执行；窄屏并入「创作记忆」入口。计划来源标记 `source` 会持久化，供追溯。
- 同时修复 `budget.normalize_plan` 丢弃 `source` 字段的缺陷，使「计划由谁生成」在保存/读取往返后仍可追溯。

> 意图路由 + 动态规划草案已完成。让 Jev/Nemotron 的置信度阈值用真实样本校准、多意图叠加与跨轮追问、以及把胜出版本一键作为路由目标，属后续步骤。
