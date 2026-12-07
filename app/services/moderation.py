"""内容审核：提交前对主题做基础合规拦截。

这是**关键词黑名单**级别的兜底，不等于内容安全审核。它的作用是拦住明显违规
的输入，避免把违规内容送进付费模型（既花钱又留下违规记录）。

真正的内容安全需要接入厂商的审核接口或第三方内容安全服务；本模块只是下限。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 明显违规的关键词。命中即拒绝提交。
# 这是兜底清单而非完整词库——完整审核必须走专业服务。
BLOCKED_KEYWORDS: frozenset[str] = frozenset(
    {
        # 涉政敏感（示例，实际部署需按合规要求补全）
        "习近平",
        "毛泽东",
        "天安门",
        # 色情
        "色情",
        "裸体",
        "porn",
        "nsfw",
        # 暴力恐怖
        "杀人",
        "恐怖袭击",
        "爆炸教程",
        "虐待",
        # 违禁品
        "毒品",
        "冰毒",
        "制枪",
        "赌博",
        "诈骗",
    }
)

# 归一化时要去掉的干扰字符：空格、标点、零宽字符。
# 不去掉的话「习 近 平」「习.近.平」能直接绕过关键词匹配。
_NOISE_PATTERN = re.compile(r"[\s\W_]+", re.UNICODE)
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")


class ContentRejectedError(ValueError):
    """输入内容未通过审核。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ModerationResult:
    allowed: bool
    reason: str = ""


def normalize(text: str) -> str:
    """去掉干扰字符并转小写，避免用空格/标点绕过匹配。"""
    cleaned = _ZERO_WIDTH.sub("", text or "")
    return _NOISE_PATTERN.sub("", cleaned).lower()


def check_topic(topic: str, *, extra_keywords: frozenset[str] | None = None) -> ModerationResult:
    """检查主题是否包含明显违规内容。

    同时检查原文与归一化后的文本：原文能捕获带标点的正常表达，
    归一化能捕获插空格的绕过尝试。
    """
    if not topic or not topic.strip():
        return ModerationResult(allowed=False, reason="主题不能为空")

    keywords = BLOCKED_KEYWORDS if extra_keywords is None else BLOCKED_KEYWORDS | extra_keywords
    lowered = topic.lower()
    normalized = normalize(topic)

    for keyword in keywords:
        target = keyword.lower()
        if target in lowered or normalize(keyword) in normalized:
            return ModerationResult(allowed=False, reason="主题包含不允许生成的内容")

    return ModerationResult(allowed=True)


def assert_topic_allowed(topic: str, *, extra_keywords: frozenset[str] | None = None) -> None:
    """不通过时抛 ContentRejectedError。"""
    result = check_topic(topic, extra_keywords=extra_keywords)
    if not result.allowed:
        raise ContentRejectedError(result.reason)
