"""SSH 密钥对生成与管理。

- 抢机时若无用户公钥，自动生成 ed25519 密钥对：公钥注入实例，私钥加密入库。
- 私钥落库前用 Fernet 加密（复用 PANEL_SECRET_KEY 派生密钥），不明文存储。
- 下载时解密返回 OpenSSH PEM 文本，可直接用于 ssh -i。
"""
from __future__ import annotations

import base64
import hashlib
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from .security import decrypt, encrypt


def generate_keypair() -> tuple[str, str]:
    """生成 ed25519 密钥对，返回 (private_pem, public_openssh)。"""
    key = ed25519.Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_ssh = key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode("utf-8")
    return private_pem, public_ssh


def fingerprint(public_key: str) -> str:
    """计算 SSH 公钥的 SHA256 指纹（base64，去掉 =  padding）。"""
    try:
        key = serialization.load_ssh_public_key(public_key.encode("utf-8"))
        raw = key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
    except Exception:  # noqa: BLE001 非法公钥回退到文本哈希
        return "SHA256:" + hashlib.sha256((public_key or "").encode()).hexdigest()[:43]


def extract_public_keys(raw: str) -> list[str]:
    """从实例 metadata.ssh_authorized_keys 里拆出每一行公钥。

    OCI 的该字段可能是一行、多行（换行分隔），或带注释的用户名前缀。
    """
    if not raw:
        return []
    out = []
    for line in str(raw).replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        # 每行形如 "ssh-ed25519 AAAA... comment" 或 "ssh-rsa AAAA..."
        if line.startswith(("ssh-", "ecdsa-", "sk-")):
            out.append(line)
    return out


def keys_equal(a: str, b: str) -> bool:
    """比较两把公钥是否相同（忽略注释与空白），用指纹比对。"""
    if not a or not b:
        return False
    return fingerprint(a) == fingerprint(b)


def encrypt_private(private_pem: str) -> str:
    return encrypt(private_pem)


def decrypt_private(private_enc: str) -> str:
    return decrypt(private_enc)


def auto_ensure_key(db, name: str) -> Any:
    """生成一对新密钥并写入 SshKey 表，返回 ORM 对象（含明文 public_key）。"""
    from .models import SshKey

    private_pem, public_ssh = generate_keypair()
    row = SshKey(
        name=name,
        public_key=public_ssh,
        private_key_enc=encrypt_private(private_pem),
        fingerprint=fingerprint(public_ssh),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row
