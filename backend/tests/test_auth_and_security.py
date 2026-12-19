"""鉴权、密码哈希、设置脱敏、SSH 指纹与 API 路由安全测试。"""
from __future__ import annotations

import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import auth, config, security, sshkey
from app.models import Event, Setting


def test_password_hash_and_legacy_plaintext(temp_db):
    hashed = auth._hash_password("MyStrongPass!")
    assert hashed.startswith("pbkdf2$")
    assert auth._check_password_match("MyStrongPass!", hashed) is True
    assert auth._check_password_match("wrong", hashed) is False
    # 兼容旧版明文
    assert auth._check_password_match("legacy123", "legacy123") is True
    assert auth._check_password_match("wrong", "legacy123") is False


def test_change_password_invalidates_old_jwt(temp_db, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "initial-pass")
    old_token = auth.create_token()
    assert auth.decode_token(old_token)["sub"] == "admin"

    assert auth.change_password("wrong", "new-pass-456") is False
    assert auth.change_password("initial-pass", "new-pass-456") is True

    db = temp_db()
    try:
        stored = db.query(Setting).filter(Setting.key == "admin_password").first().value
        assert stored.startswith("pbkdf2$")
        assert stored != "new-pass-456"
    finally:
        db.close()

    try:
        auth.decode_token(old_token)
        assert False, "旧 token 在改密后必须失效"
    except Exception:
        pass


def test_auto_generated_password_not_leaked_in_events(temp_db, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "")
    pw = auth.get_password()
    assert pw
    pw_file = config.DATA_DIR / "panel_password.txt"
    assert pw_file.exists()

    db = temp_db()
    try:
        msgs = [e.message for e in db.query(Event).all()]
        assert all(pw not in m for m in msgs), "初始明文密码不能写入 events 表"
    finally:
        db.close()


def test_settings_redaction_and_admin_password_blocked(client, temp_db):
    # 写入敏感设置
    db = temp_db()
    try:
        db.add(Setting(key="admin_password", value=auth._hash_password("secret99")))
        for k, v in (
            ("smtp_config", {"host": "smtp.qq.com", "password": "smtp-real-password"}),
            ("imap_config", {"host": "imap.qq.com", "password": "imap-real-password"}),
            ("notify_channels", {
                "telegram": {"enabled": True, "bot_token": "tg-token-123", "chat_id": "1"},
                "bark": {"enabled": True, "url": "https://api.day.app/REAL_KEY"},
                "webhook": {"enabled": True, "url": "https://example.com/hook", "secret": "wh-secret"},
            }),
            ("intel_hook_token", {"value": "hook-real-token"}),
        ):
            row = db.query(Setting).filter(Setting.key == k).first()
            if row:
                row.value = v
            else:
                db.add(Setting(key=k, value=v))
        db.commit()
    finally:
        db.close()

    # 改写 admin_password 后需用新密码重新登录获取 JWT
    login_resp = client.post("/api/auth/login", json={"password": "secret99"})
    assert login_resp.status_code == 200
    headers = {"Authorization": f"Bearer {login_resp.json()['token']}"}

    # admin_password 通用接口必须返回 403
    assert client.get("/api/settings/admin_password", headers=headers).status_code == 403
    assert client.put("/api/settings/admin_password", json={"value": "hacked"}, headers=headers).status_code == 403

    # 列表导出必须脱敏
    resp = client.get("/api/settings", headers=headers)
    assert resp.status_code == 200
    items = {x["key"]: x["value"] for x in resp.json()}
    assert "admin_password" not in items
    assert items["smtp_config"]["password"] == "******"
    assert items["imap_config"]["password"] == "******"
    assert items["notify_channels"]["telegram"]["bot_token"] == "******"
    assert items["notify_channels"]["bark"]["url"] == "******"
    assert items["notify_channels"]["webhook"]["secret"] == "******"
    assert items["intel_hook_token"]["value"] == "******"


def test_unknown_api_returns_404_json(client):
    resp = client.get("/api/nonexistent-endpoint")
    assert resp.status_code == 404
    assert "detail" in resp.json()


def test_fernet_roundtrip_and_ssh_fingerprint_ed25519_rsa():
    data = {"tenancy_ocid": "ocid1.tenancy.test", "secret": "你好"}
    token = security.encrypt_json(data)
    assert security.decrypt_json(token) == data
    assert security.mask("1234567890abcdef") == "1234********cdef"

    # Ed25519 忽略注释
    _, ed_pub = sshkey.generate_keypair()
    assert sshkey.keys_equal(ed_pub, f"{ed_pub} user@host")

    # RSA 公钥指纹不能报错且应忽略注释
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_pub = rsa_key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode("utf-8")
    fp1 = sshkey.fingerprint(rsa_pub)
    fp2 = sshkey.fingerprint(f"{rsa_pub} admin@laptop")
    assert fp1.startswith("SHA256:")
    assert fp1 == fp2
