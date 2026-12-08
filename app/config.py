from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    APP_NAME: str = "AIGC_FREE"
    LOG_LEVEL: str = "INFO"

    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/aigc"
    REDIS_URL: str = "redis://localhost:6379/0"
    # 数据库兜底：连接超时防止 DNS/网络挂起，语句超时防止锁等待拖死 worker，
    # pool_pre_ping 防止拿到已被服务端断开的死连接。
    DB_CONNECT_TIMEOUT: float = 10.0
    DB_COMMAND_TIMEOUT: float = 30.0
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_RECYCLE: int = 1800
    DB_POOL_PRE_PING: bool = True
    # Redis 兜底：没有 socket 超时时，一次网络抖动就能让 SSE / 事件发布永久挂住
    REDIS_SOCKET_TIMEOUT: float = 5.0
    REDIS_CONNECT_TIMEOUT: float = 5.0
    REDIS_PUBLISH_RETRIES: int = 2

    # 运行模式：memory 便于本地无依赖跑通，db / redis / celery 用于生产
    REPOSITORY: str = "memory"  # memory | db
    EVENT_BUS: str = "memory"  # memory | redis
    QUEUE_BACKEND: str = "memory"  # memory | celery

    STORAGE_BACKEND: str = "local"  # local | s3
    LOCAL_STORAGE_DIR: str = "./storage"
    MEDIA_URL_PREFIX: str = "/media"
    # ---------------- 对象存储（STORAGE_BACKEND=s3 时生效） ----------------
    # 只有成片会发布到对象存储；分镜图/片段/配音是中间产物，留在本地即可。
    S3_BUCKET: str = ""
    S3_ENDPOINT: str = ""
    S3_ACCESS_KEY: str = ""
    S3_SECRET_KEY: str = ""
    # 对象 key 前缀，便于和同桶里的其他数据分开
    S3_KEY_PREFIX: str = "media"
    # 上传的 connect/read 超时（秒）。boto3 默认可挂很久，会占死 worker 槽位
    S3_TIMEOUT: float = 30.0
    FFMPEG_BINARY: str = "ffmpeg"  # 可为命令名或绝对路径
    # ffmpeg 合成超时（秒）。挂起会让任务永久卡在 composing 状态
    FFMPEG_TIMEOUT: float = 900.0
    # ---------------- AI 生成内容标识（合规） ----------------
    # 《人工智能生成合成内容标识办法》要求视频起始画面有显著标识、文件元数据有隐式标识。
    # 关闭标识属于合规风险，仅在内部测试时使用。
    AI_LABEL_ENABLED: bool = True
    AI_LABEL_TEXT: str = "AI生成"
    AI_LABEL_FONT_SIZE: int = 36
    AI_LABEL_SECONDS: float = 3.0
    # 中文字体文件路径；留空时由 ffmpeg 通过 fontconfig 解析，容器内可能缺中文字体
    AI_LABEL_FONT_FILE: str = ""
    # 隐式标识里的服务提供者名称或编码
    AI_LABEL_PROVIDER_NAME: str = "AIGC_FREE"
    # ---------------- 背景音乐 ----------------
    # 本地音频文件路径（mp3/wav/m4a）。留空即不混 BGM。
    # 注意版权：用于对外服务时必须是已获授权的曲目，程序不做任何来源校验。
    BGM_PATH: str = ""
    # BGM 相对旁白的音量（0~1）。太高会盖住人声，0.1~0.2 是常见区间
    BGM_VOLUME: float = 0.15
    # 按项目比例生图（16:9 就生成 1664x928）。能避免合成时补黑边，
    # 但「厂商是否接受该尺寸」必须先在真实账户验证一张图，故默认关闭。
    IMAGE_SIZE_FROM_ASPECT: bool = False

    CORS_ORIGINS: str = "http://localhost:5173"
    RETENTION_DAYS: int = 7
    # SSE 事件流兜底：心跳防止反代按空闲断连；定期回读状态覆盖丢事件；
    # 总时长上限避免连接永久挂着。
    SSE_HEARTBEAT_SECONDS: float = 15.0
    SSE_STATUS_POLL_SECONDS: float = 30.0
    SSE_MAX_SECONDS: float = 3600.0
    # 就绪探针单个依赖的超时（秒）。探针本身必须比业务请求更快失败，
    # 否则编排会以为接口卡住而不是依赖不可用。
    READINESS_TIMEOUT: float = 3.0

    # ---------------- 鉴权与限流 ----------------
    # 护栏状态（限流/并发闸门/日配额/段数预算/幂等）的后端：
    # memory = 进程内存，零依赖但多副本各算一份（N 副本 = N 倍额度）；
    # redis  = 跨副本共享同一份计数，多副本部署必须用它。
    GUARD_BACKEND: str = "memory"  # memory | redis
    # 键前缀，便于和同实例上的其他数据分开
    GUARD_REDIS_PREFIX: str = "aigc:guard"
    # Redis 故障后多少秒内不再尝试它，直接走内存。
    # 降级期间保护力度变弱，但比「Redis 抖一下整个提交入口全 503」更合理。
    GUARD_REDIS_FALLBACK_SECONDS: float = 30.0
    # API_KEYS 为空表示关闭鉴权（仅限本地开发）；生产必须配置，格式：key1,key2
    API_KEYS: str = ""
    # 每个身份每分钟允许的请求数（读接口）
    RATE_LIMIT_PER_MINUTE: int = 120
    # 每个身份每分钟允许的「提交任务」次数——提交会触发付费 AI 调用，必须更严
    RATE_LIMIT_CREATE_PER_MINUTE: int = 6
    # 全局同时在跑的任务上限，防止并发提交把余额刷爆
    MAX_CONCURRENT_PROJECTS: int = 3
    # 单个身份同时在跑的任务上限
    MAX_CONCURRENT_PROJECTS_PER_KEY: int = 2
    # 每日生成配额（0 表示不限）。限流按分钟管「刷多快」，这里按天管「烧多少」：
    # 只有分钟限流时，一个泄漏的 key 一天仍能提交上万次付费任务。
    DAILY_PROJECT_QUOTA_PER_KEY: int = 20
    # 全站每日上限，防止多个泄漏 key 叠加把账户余额一次清空
    DAILY_PROJECT_QUOTA: int = 60
    # 每日「视频段数」预算（0 表示不限）。项目配额粒度太粗：一个任务可能 1 段
    # 也可能 20 段，成本差 20 倍，20 个任务/天可能等于 400 段。
    # 真正贴着账单走的是「视频接口被调了几次」，所以按段数单独计一层，
    # 并在提交时按 scene_count 预扣——等 worker 跑到一半才发现超限，钱已经花了。
    DAILY_VIDEO_SEGMENTS_PER_KEY: int = 10
    # 全站每日视频段数上限，防止多个泄漏 key 叠加
    DAILY_VIDEO_SEGMENTS: int = 30
    # 单任务分镜上限（可调业务上限）。请求体里还有 le=20 的硬约束防离谱值，
    # 这里是真正的成本闸门：20 个分镜提交一次就是 20 次付费视频调用。
    MAX_SCENE_COUNT: int = 6

    # Celery 长任务超时（秒）。视频生成是分钟级，必须有上限，
    # 否则一个卡死的任务会永久占住 worker 槽位。
    CELERY_TASK_SOFT_TIME_LIMIT: int = 1800
    CELERY_TASK_TIME_LIMIT: int = 1900

    DEFAULT_STYLE: str = "cinematic"
    DEFAULT_VIDEO_SECONDS: float = 5.0
    MAX_PARALLEL_SCENES: int = 4

    LLM_PROVIDER: str = "openai"
    IMAGE_PROVIDER: str = "openai"
    VIDEO_PROVIDER: str = "kling"
    TTS_PROVIDER: str = "edge"

    # image2video: 文生图→图生视频（多分镜一致性强）；text2video: 提示词一步成片（单镜头）
    VIDEO_MODE: str = "image2video"  # image2video | text2video
    T2V_API_BASE_URL: str = ""  # 文生视频 API 根地址，留空表示未配置
    T2V_API_KEY: str = ""
    T2V_MODEL: str = ""
    T2V_TIMEOUT: float = 300.0
    T2V_POLL_INTERVAL: float = 5.0
    T2V_SUBMIT_PATH: str = "/v1/videos/generations"
    T2V_TASK_PATH: str = "/v1/videos/generations/{task_id}"

    PROVIDER_RETRIES: int = 3
    PROVIDER_BACKOFF: float = 1.0
    # 单次尝试的硬上限（秒）。HTTP 调用有 httpx timeout 兜着，但 Edge TTS 的
    # websocket 流没有，必须靠这层 wait_for 才能不挂死。
    PROVIDER_ATTEMPT_TIMEOUT: float = 120.0
    # 退避上限：3 次重试的理论等待是 1+2+4，加大重试次数时不至于指数爆炸
    PROVIDER_MAX_BACKOFF: float = 30.0
    EDGE_TTS_TIMEOUT: float = 60.0

    OPENAI_API_KEY: str = ""
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    OPENAI_LLM_MODEL: str = "gpt-4o-mini"
    OPENAI_IMAGE_MODEL: str = "dall-e-3"
    OPENAI_IMAGE_SIZE: str = "1024x1024"
    OPENAI_TIMEOUT: float = 60.0

    KLING_ACCESS_KEY: str = ""
    KLING_SECRET_KEY: str = ""
    KLING_BASE_URL: str = "https://api.klingai.com"
    KLING_VIDEO_MODEL: str = "kling-v1-6"
    KLING_TIMEOUT: float = 300.0
    KLING_POLL_INTERVAL: float = 5.0

    EDGE_TTS_VOICE: str = "zh-CN-XiaoxiaoNeural"

    # 硅基流动（SiliconFlow）：一个密钥覆盖 LLM / 生图 / 视频 / 语音
    SILICONFLOW_API_KEY: str = ""
    SILICONFLOW_BASE_URL: str = "https://api.siliconflow.cn/v1"
    SILICONFLOW_LLM_MODEL: str = "Qwen/Qwen3-8B"
    SILICONFLOW_IMAGE_MODEL: str = "Kwai-Kolors/Kolors"
    SILICONFLOW_IMAGE_SIZE: str = "1024x1024"
    SILICONFLOW_VIDEO_MODEL: str = "MiniMaxAI/MiniMax-H3"
    SILICONFLOW_VIDEO_RESOLUTION: str = "768p"  # 480p | 768p
    SILICONFLOW_TTS_MODEL: str = "FunAudioLLM/CosyVoice2-0.5B"
    SILICONFLOW_TTS_VOICE: str = "FunAudioLLM/CosyVoice2-0.5B:anna"
    SILICONFLOW_TIMEOUT: float = 120.0
    SILICONFLOW_VIDEO_TIMEOUT: float = 900.0
    SILICONFLOW_VIDEO_POLL_INTERVAL: float = 10.0
    SILICONFLOW_ENABLE_WATERMARK: bool = True

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.CORS_ORIGINS.split(",") if item.strip()]

    @property
    def api_key_list(self) -> list[str]:
        return [item.strip() for item in self.API_KEYS.split(",") if item.strip()]

    @property
    def auth_enabled(self) -> bool:
        return bool(self.api_key_list)


@lru_cache
def get_settings() -> Settings:
    return Settings()
