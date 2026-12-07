"""S3 兼容对象存储：接口与 storage.Storage 对齐（save / public_url）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.config import Settings
from app.core.exceptions import AppError


def _storage_error(message: str) -> AppError:
    return AppError(message, code="storage_error", status_code=502)


class S3Storage:
    def __init__(self, settings: Settings) -> None:
        if not settings.S3_BUCKET:
            raise _storage_error("S3_BUCKET 未配置，无法使用对象存储")
        try:
            import boto3
        except ImportError as exc:  # 可选依赖：不用 S3 时无需安装
            raise _storage_error("缺少 boto3，请先 pip install boto3") from exc
        self.settings = settings
        self.bucket = settings.S3_BUCKET
        self._client: Any = boto3.client(
            "s3",
            endpoint_url=settings.S3_ENDPOINT or None,
            aws_access_key_id=settings.S3_ACCESS_KEY or None,
            aws_secret_access_key=settings.S3_SECRET_KEY or None,
        )

    def save(self, src: str | Path, name: str) -> str:
        """上传本地文件，返回对象 key。"""
        try:
            self._client.upload_file(str(src), self.bucket, name)
        except Exception as exc:  # botocore 异常类型在依赖缺失时不便提前导入
            raise _storage_error(f"上传对象存储失败: {exc}") from exc
        return name

    def put_bytes(self, data: bytes, name: str, *, content_type: str | None = None) -> str:
        kwargs: dict[str, object] = {"Bucket": self.bucket, "Key": name, "Body": data}
        if content_type:
            kwargs["ContentType"] = content_type
        try:
            self._client.put_object(**kwargs)  # type: ignore[arg-type]
        except Exception as exc:  # botocore 异常类型在依赖缺失时不便提前导入
            raise _storage_error(f"写入对象存储失败: {exc}") from exc
        return name

    def get_bytes(self, name: str) -> bytes:
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=name)
        except Exception as exc:  # botocore 异常类型在依赖缺失时不便提前导入
            raise _storage_error(f"读取对象存储失败: {exc}") from exc
        return response["Body"].read()

    def presigned_url(self, name: str, *, expires_in: int = 3600) -> str:
        try:
            return self._client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": name},
                ExpiresIn=expires_in,
            )
        except Exception as exc:  # botocore 异常类型在依赖缺失时不便提前导入
            raise _storage_error(f"生成预签名 URL 失败: {exc}") from exc

    def public_url(self, name: str) -> str:
        """配置了 MEDIA_URL_PREFIX（CDN）时返回固定地址，否则返回预签名 URL。"""
        prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")
        if prefix.startswith("http"):
            return f"{prefix}/{name}"
        return self.presigned_url(name)
