"""受控文件存储与签名链接。

当前没有企业 S3 接入条件，使用本地文件系统作为可替换的对象存储适配器：
- 元数据（名称、类型、声明大小、摘要）与二进制内容分开保存
- 上传/下载链接使用 HMAC 签名并带有效期
- 下载链接在每次下载时重新鉴权，撤权或停用立即失效
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any
from uuid import UUID

from app.core.config import get_settings
from app.core.errors import DomainError


class LocalObjectStore:
    """本地文件系统对象存储。对象键为 file_id，元数据存为同名 .json。"""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        settings = get_settings()
        self.base_dir = Path(base_dir or settings.object_store_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _data_path(self, file_id: UUID | str) -> Path:
        safe = str(UUID(str(file_id)))
        return self.base_dir / f"{safe}.bin"

    def _meta_path(self, file_id: UUID | str) -> Path:
        safe = str(UUID(str(file_id)))
        return self.base_dir / f"{safe}.json"

    def save_metadata(self, file_id: UUID | str, metadata: dict[str, Any]) -> None:
        path = self._meta_path(file_id)
        path.write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf8")

    def read_metadata(self, file_id: UUID | str) -> dict[str, Any] | None:
        path = self._meta_path(file_id)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf8"))
        except json.JSONDecodeError:
            return None

    def put_bytes(self, file_id: UUID | str, data: bytes) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._data_path(file_id).write_bytes(data)

    def get_bytes(self, file_id: UUID | str) -> bytes | None:
        path = self._data_path(file_id)
        if not path.exists():
            return None
        return path.read_bytes()

    def exists(self, file_id: UUID | str) -> bool:
        return self._data_path(file_id).exists()


def compute_checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def sign_token(purpose: str, payload: dict[str, Any], ttl_seconds: int) -> tuple[str, int]:
    """签发带用途与过期时间的签名令牌。返回 (token, expires_epoch)。"""
    settings = get_settings()
    expires = int(time.time()) + ttl_seconds
    body = {"purpose": purpose, "exp": expires, **payload}
    encoded = _b64encode(json.dumps(body, ensure_ascii=False, sort_keys=True).encode())
    signature = hmac.new(
        settings.file_signing_secret.encode(), encoded.encode(), hashlib.sha256
    ).digest()
    return f"{encoded}.{_b64encode(signature)}", expires


def verify_token(token: str, expected_purpose: str) -> dict[str, Any]:
    """校验签名令牌。无效、用途不符或过期均拒绝。"""
    settings = get_settings()
    try:
        encoded, signature = token.split(".", 1)
        expected = hmac.new(
            settings.file_signing_secret.encode(), encoded.encode(), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(expected, _b64decode(signature)):
            raise ValueError("bad signature")
        payload = json.loads(_b64decode(encoded).decode())
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise DomainError(403, "DENIED", "文件链接无效") from exc
    if payload.get("purpose") != expected_purpose:
        raise DomainError(403, "DENIED", "文件链接用途不符")
    if int(payload.get("exp", 0)) <= int(time.time()):
        raise DomainError(403, "DENIED", "文件链接已过期，请重新申请")
    return payload  # type: ignore[no-any-return]


def scan_bytes(data: bytes) -> tuple[bool, str | None]:
    """模拟病毒/内容扫描。

    真实环境接入企业扫描服务；这里识别测试标记与脚本注入特征，
    返回 (通过, 命中原因)。
    """
    if b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE" in data or b"EICAR" in data:
        return False, "命中恶意软件测试特征"
    if b"<script" in data.lower():
        return False, "包含未转义脚本内容"
    return True, None
