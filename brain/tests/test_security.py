"""HomeCortex 统一后台安全机制单元测试（账号策略、验证码、限流封禁、会话吊销与审计日志）。"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

BRAIN_DIR = Path(__file__).resolve().parent.parent
if str(BRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(BRAIN_DIR))

from security import (
    CaptchaStore,
    SecurityRateLimiter,
    extract_client_ip,
    generate_random_admin_username,
    generate_strong_password,
    validate_password_strength,
    validate_username,
)


def test_username_and_password_policies() -> None:
    for bad in ("admin", "Admin", "root", "superuser", "token", "guest", "1abc", "a"):
        ok, _ = validate_username(bad)
        assert not ok, f"should reject {bad}"

    ok, _ = validate_username("home_ops99")
    assert ok

    gen_user = generate_random_admin_username()
    assert validate_username(gen_user)[0]
    gen_pw = generate_strong_password(16)
    assert validate_password_strength(gen_pw, gen_user)[0]

    assert not validate_password_strength("123456")[0]
    assert not validate_password_strength("abcdefghij")[0]
    assert not validate_password_strength("1234567890")[0]
    assert not validate_password_strength("myhome_ops123", "myhome_ops")[0]
    assert validate_password_strength("SafePass#2026", "myhome_ops")[0]


def test_captcha_one_time_and_no_replay() -> None:
    store = CaptchaStore(ttl_sec=60, max_items=10)
    issued = store.issue("203.0.113.5")
    cid = issued["captcha_id"]
    assert "<svg" in issued["svg"]
    real_code = store._items[cid].answer  # noqa: SLF001

    # 正确验证一次后立即销毁，禁止二次重放
    ok1, _ = store.verify_and_consume(cid, real_code.lower())
    assert ok1
    ok2, _ = store.verify_and_consume(cid, real_code)
    assert not ok2

    # 输错一次同样立即销毁
    issued2 = store.issue("203.0.113.5")
    cid2 = issued2["captcha_id"]
    real_code2 = store._items[cid2].answer  # noqa: SLF001
    assert not store.verify_and_consume(cid2, "ZZZZ")[0]
    assert not store.verify_and_consume(cid2, real_code2)[0]


def test_rate_limiter_lockout_and_ip_spoof_guard() -> None:
    # 公网直连绝不信任客户端自报 X-Forwarded-For
    assert extract_client_ip("198.51.100.22", {"X-Forwarded-For": "1.2.3.4", "X-Real-IP": "5.6.7.8"}) == "198.51.100.22"
    # 来自本机 Nginx 反代时信任 X-Real-IP
    assert extract_client_ip("127.0.0.1", {"X-Real-IP": "198.51.100.99"}) == "198.51.100.99"

    lim = SecurityRateLimiter()
    for _ in range(3):
        allowed, _ = lim.allow_request("test", "1.1.1.1", limit=3, window_sec=60.0)
        assert allowed
    allowed, retry = lim.allow_request("test", "1.1.1.1", limit=3, window_sec=60.0)
    assert not allowed and retry >= 1

    # 连续失败 5 次自动锁定 15 分钟，10 次锁 60 分钟
    ip = "203.0.113.77"
    for i in range(1, 5):
        fails, lock_sec = lim.record_login_failure(ip)
        assert fails == i and lock_sec == 0
    fails, lock_sec = lim.record_login_failure(ip)
    assert fails == 5 and lock_sec == 900
    locked, left = lim.check_login_locked(ip)
    assert locked and left > 800

    for _ in range(5):
        fails, lock_sec = lim.record_login_failure(ip)
    assert fails == 10 and lock_sec == 3600

    lim.clear_login_failure(ip)
    assert not lim.check_login_locked(ip)[0]


def test_db_bootstrap_credentials_rotation_and_audit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOMECORTEX_DB_PATH", str(tmp_path / "hc.db"))
    monkeypatch.setenv("HOMECORTEX_ADMIN_CRED_PATH", str(tmp_path / "admin_cred.txt"))
    monkeypatch.setenv("HC_ADMIN_USER", "admin")  # 刻意传禁用名，验证会自动改生成非 admin
    monkeypatch.delenv("HC_ADMIN_PASS", raising=False)

    import db as hc_db

    # 重置模块全局连接指向临时 DB
    hc_db._CONN = None  # noqa: SLF001
    hc_db.DB_PATH = tmp_path / "hc.db"
    hc_db.ADMIN_CRED_PATH = tmp_path / "admin_cred.txt"
    hc_db.load_agent_context()

    cred_text = (tmp_path / "admin_cred.txt").read_text(encoding="utf-8")
    kv = dict(line.split("=", 1) for line in cred_text.strip().splitlines())
    init_user = kv["username"]
    init_pass = kv["password"]
    assert init_user != "admin"
    assert init_user.startswith("hc_")

    # 登录两次产生 2 个会话
    s1 = hc_db.authenticate_user(init_user, init_pass, client_ip="198.51.100.1", user_agent="UA1")
    s2 = hc_db.authenticate_user(init_user, init_pass, client_ip="198.51.100.2", user_agent="UA2")
    assert s1 and s2
    assert hc_db.verify_session_token(s1["token"]) is not None
    assert len(hc_db.list_active_sessions(init_user, s2["token"])) == 2

    # 拒绝把账号改成 admin
    ok_bad, _, _ = hc_db.update_user_credentials(init_user, init_pass, new_username="admin")
    assert not ok_bad

    # 合法修改账号名 + 密码后，旧会话全部吊销，新会话可用
    ok_good, _, new_sess = hc_db.update_user_credentials(
        init_user,
        init_pass,
        new_username="family_owner",
        new_password="NewStrongPass2026!",
        client_ip="198.51.100.3",
        user_agent="UA3",
    )
    assert ok_good and new_sess and new_sess["username"] == "family_owner"
    assert hc_db.verify_session_token(s1["token"]) is None
    assert hc_db.verify_session_token(s2["token"]) is None
    assert hc_db.verify_session_token(new_sess["token"]) is not None

    hc_db.record_audit_log("login_success", username="family_owner", client_ip="198.51.100.3", ok=True, detail="ok")
    logs = hc_db.list_audit_logs(10)
    assert len(logs) == 1 and logs[0]["action"] == "login_success"
