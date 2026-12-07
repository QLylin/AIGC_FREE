"""统一异常类型：API 层据此映射 HTTP 状态码，Provider 层据此判定是否重试。"""

from __future__ import annotations


class AppError(Exception):
    """所有业务异常的基类。"""

    code = "internal_error"
    status_code = 500
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        if retryable is not None:
            self.retryable = retryable


class NotFoundError(AppError):
    code = "not_found"
    status_code = 404


class UnauthorizedError(AppError):
    """缺少或提供了无效的 API Key。"""

    code = "unauthorized"
    status_code = 401


class ForbiddenError(AppError):
    """身份有效但无权访问该资源。"""

    code = "forbidden"
    status_code = 403


class RateLimitError(AppError):
    """触发限流或并发闸门。"""

    code = "rate_limited"
    status_code = 429

    def __init__(self, message: str, *, retry_after: int = 60) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ConflictError(AppError):
    code = "conflict"
    status_code = 409


class PipelineError(AppError):
    code = "pipeline_error"
    status_code = 500


class ProviderError(AppError):
    """厂商调用失败且不可重试（鉴权、参数错误、协议不匹配等）。"""

    code = "provider_error"
    status_code = 502
    retryable = False


class ProviderTransientError(ProviderError):
    """限流、超时、5xx 等可重试错误。"""

    code = "provider_unavailable"
    status_code = 503
    retryable = True
