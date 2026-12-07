"""AI 生成内容标识：显式（画面文字）+ 隐式（文件元数据）。

依据《人工智能生成合成内容标识办法》（2025-09-01 施行）：

- **显式标识**：视频应在「起始画面」和「播放周边适当位置」添加显著提示标识。
  起始画面用 ffmpeg drawtext 烧录文字，播放周边的提示由前端播放器承担。
- **隐式标识**：应在文件元数据中写入生成合成属性、服务提供者名称、内容编号。

两条都必须做：只做显式会缺元数据，只做隐式用户看不到提示。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# 显式标识文案。法规要求「显著」，字号与位置都按可读性取值。
DEFAULT_LABEL_TEXT = "AI生成"
DEFAULT_LABEL_FONT_SIZE = 36
DEFAULT_LABEL_MARGIN = 24
# 起始画面持续时间：法规要求起始画面有标识，这里固定覆盖前 3 秒
DEFAULT_LABEL_SECONDS = 3.0

# 候选字体，按优先级排列。drawtext 必须能加载到字体文件：
# Windows 上 ffmpeg 的 fontconfig 常因缺少配置直接失败，Linux 容器里则常常
# 没有装中文字体——两种情况都会让显式标识渲染不出来或显示成方块。
_FONT_CANDIDATES: tuple[str, ...] = (
    # Windows
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
    # Linux 常见中文字体
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    # macOS
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
)


def detect_font_file() -> str:
    """探测一个可用的字体文件。

    找不到时返回空串——此时 ffmpeg 会退回 fontconfig，可能失败。
    调用方应把「找不到字体」当作需要处理的告警，而不是静默忽略。
    """
    for candidate in _FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    logger.warning(
        "未找到可用的字体文件，drawtext 可能渲染失败或显示方块。"
        "请安装中文字体，或在 .env 配置 AI_LABEL_FONT_FILE。"
    )
    return ""


@dataclass(frozen=True)
class AiLabelOptions:
    """显式标识配置。"""

    text: str = DEFAULT_LABEL_TEXT
    font_size: int = DEFAULT_LABEL_FONT_SIZE
    margin: int = DEFAULT_LABEL_MARGIN
    seconds: float = DEFAULT_LABEL_SECONDS
    # 字体文件；留空时自动探测系统字体
    font_file: str = ""

    def resolved_font_file(self) -> str:
        """返回实际使用的字体路径：显式配置优先，否则自动探测。"""
        if self.font_file:
            return self.font_file
        return detect_font_file()


def drawtext_filter(options: AiLabelOptions) -> str:
    """构造起始画面的显式标识滤镜。

    用 enable 限定时长，只在开头几秒显示——全片常驻会遮挡字幕与画面主体。
    """
    if not options.text:
        return ""

    # drawtext 里冒号、单引号、反斜杠都必须转义，否则滤镜语法直接报错
    text = (
        options.text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
    )
    parts = [
        f"text='{text}'",
        f"fontsize={options.font_size}",
        "fontcolor=white@0.85",
        "box=1",
        "boxcolor=black@0.45",
        "boxborderw=10",
        f"x=w-tw-{options.margin}",
        f"y=h-th-{options.margin}",
        f"enable='lt(t,{options.seconds})'",
    ]
    font_file = options.resolved_font_file()
    if font_file:
        font_path = font_file.replace("\\", "/").replace(":", "\\:")
        parts.insert(1, f"fontfile='{font_path}'")
    return "drawtext=" + ":".join(parts)


def metadata_args(
    *,
    provider_name: str,
    content_id: str,
    model: str = "",
) -> list[str]:
    """构造隐式标识的 ffmpeg 元数据参数。

    法规要求隐式标识包含「生成合成内容属性信息、服务提供者名称或者编码、内容编号」。
    这里用标准 metadata 字段写入，播放器与平台可通过 ffprobe 读取。

    注意：mp4 muxer 只保留白名单内的标签，自定义键（如 AIGC）会被静默丢弃。
    因此关键信息必须写进 comment / description 这类标准字段，不能只靠自定义键。
    """
    if not provider_name:
        logger.warning("未配置服务提供者名称，隐式标识将缺少 provider 字段")

    provider = provider_name or "unknown"
    args: list[str] = [
        "-metadata",
        "comment=AI-generated content",
        "-metadata",
        f"description=AI生成合成内容；服务提供者={provider}；内容编号={content_id}；AIGC=1",
        "-metadata",
        f"title=AI生成视频 {content_id}",
    ]
    if model:
        args += ["-metadata", f"model={model}"]
    # 额外写一份自定义键：部分容器（mkv/webm）会保留，mp4 会丢弃，属于尽力而为
    args += ["-metadata", "AIGC=1"]
    return args
