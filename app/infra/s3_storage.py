"""S3 兼容对象存储：与 `storage.Storage` 同一套发布接口。

两个容易踩的坑，都在这里处理掉了：

1. **预签名 URL 不能存进数据库**。presigned URL 会过期（默认 1 小时），
   存成产物地址后，用户第二天点开就是 403。所以对外地址只能是
   `MEDIA_URL_PREFIX`（CDN 或公开桶域名）拼出来的固定 URL；没配就在启动自检
   里直接报错，而不是等到用户点开才发现。

2. **上传必须自带超时与有限重试**。boto3 默认重试会在网络抖动时长时间挂住，
   把整个 worker 槽位占死。这里显式给 connect/read 超时和 max_attempts。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.config import Settings
from app.core.exceptions import AppError


def _storage_error(message: str) -> AppError:
    return AppError(message, code="storage_error", status_code=502)


class S3Storage:
    def __init__(self, settings: Settings, *, client: Any | None = None) -> None:
        if not settings.S3_BUCKET:
            raise _storage_error("S3_BUCKET 未配置，无法使用对象存储")
        self.settings = settings
        self.bucket = settings.S3_BUCKET
        self.prefix = settings.S3_KEY_PREFIX.strip("/")

        if client is not None:
            # 测试注入桩客户端：不走 boto3，也就不需要真实凭证
            self._client = client
            return

        try:
            import boto3
            from botocore.config import Config as BotoConfig
        except ImportError as exc:  # 可选依赖：不用 S3 时无需安装
            raise _storage_error("缺少 boto3，请先 pip install boto3") from exc

        self._client = boto3.client(
            "s3",
            endpoint_url=settings.S3_ENDPOINT or None,
            aws_access_key_id=settings.S3_ACCESS_KEY or None,
            aws_secret_access_key=settings.S3_SECRET_KEY or None,
            config=BotoConfig(
                connect_timeout=settings.S3_TIMEOUT,
                read_timeout=settings.S3_TIMEOUT,
                retries={"max_attempts": 3, "mode": "standard"},
            ),
        )

    def _key(self, name: str) -> str:
        return f"{self.prefix}/{name}" if self.prefix else name

    def publish(self, local_path: Path, name: str) -> str:
        """上传成片并返回可长期访问的 URL。"""
        key = self._key(name)
        self.save(local_path, key)
        return self.public_url(key)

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
        """临时直链。只用于**即时预览**，不要写进数据库当产物地址。"""
        try:
            return self._client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": name},
                ExpiresIn=expires_in,
            )
        except Exception as exc:  # botocore 异常类型在依赖缺失时不便提前导入
            raise _storage_error(f"生成预签名 URL 失败: {exc}") from exc

    def public_url(self, name: str) -> str:
        """固定对外地址，必须来自 `MEDIA_URL_PREFIX`（CDN 或公开桶域名）。"""
        prefix = self.settings.MEDIA_URL_PREFIX.rstrip("/")
        if not prefix.startswith(("http://", "https://")):
            raise _storage_error(
                "STORAGE_BACKEND=s3 时 MEDIA_URL_PREFIX 必须是 http(s) 地址"
                f"（当前为 {prefix!r}）：预签名 URL 会过期，不能当作产物地址存库。"
            )
        return f"{prefix}/{name}"
