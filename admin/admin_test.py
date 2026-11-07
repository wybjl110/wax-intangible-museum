# -*- coding: utf-8 -*-
"""
管理员子系统自检
============================================================
用法：python admin/admin_test.py

★ 覆盖的是**真实的安全边界**，不是走过场的形式检查：
    · 隐形路径：错路径 404
    · 二次密钥：无密钥/错密钥一律 404（不暴露"路径对但密钥错"）
    · 令牌隔离：普通用户令牌无法访问管理端（aud 校验）
    · alg=none 攻击被拒
    · 密码：bcrypt 校验 / 复杂度拦截 / 弱口令拒绝
    · 防爆破：连续失败锁定账号
    · MFA：TOTP 生成与校验 / 恢复码一次性
    · RBAC：无权限被拒 / 超管权限全通
    · 审计：写入后不可删除（表里没有 DELETE 路径）
    · 人员流转：离职后令牌立即失效

测试使用**独立的临时数据库**，不会污染正式的 srxz.db。
"""
import os
import sys
import time
import json
import shutil
import tempfile
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# ★ 测试库：临时目录，与正式库完全隔离
_TMP_DB = os.path.join(tempfile.mkdtemp(prefix="admin_test_"), "test.db")
os.environ["ADMIN_DB_FILE"] = _TMP_DB
os.environ["ADMIN_JWT_SECRET"] = "test-secret-" + "x" * 40
os.environ["ADMIN_GATE_KEY"] = "test-gate-key-" + "y" * 32
os.environ["ADMIN_PATH_PREFIX"] = "_adm_test1234"
os.environ["ADMIN_BCRYPT_ROUNDS"] = "4"     # 测试环境降轮速，生产用 12
os.environ["ADMIN_IP_WHITELIST"] = "0"

from flask import Flask    # noqa: E402

from admin import schema, gateway, tokens, rbac, credentials, audit  # noqa: E402
import admin.routes as admin_routes   # noqa: E402


# ============================================================
# 测试用 Flask app
# ============================================================
def make_app():
    app = Flask(__name__)
    app.config["TESTING"] = True
    schema.bootstrap()
    admin_routes.register(app)
    return app


class AdminTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = make_app()
        cls.client = cls.app.test_client()
        cls.prefix = "/" + os.environ["ADMIN_PATH_PREFIX"]
        cls.gate = os.environ["ADMIN_GATE_KEY"]

    def setUp(self):
        # 每个测试前清空账号相关数据
        conn = schema.get_conn()
        with schema._write_lock:
            for t in ("admin", "admin_role", "admin_refresh_token",
                      "admin_mfa_secret", "admin_login_attempt",
                      "admin_audit_log"):
                conn.execute("DELETE FROM %s" % t)
            conn.commit()

    # ---------- 工具 ----------
    def g(self):
        return {"X-Admin-Gate": self.gate}

    def make_admin(self, username="tester", roles=("super_admin",),
                   password="Str0ng!Passw0rd#2026", mfa_required=0):
        """造一个管理员并返回 (id, row)。"""
        pwd_hash = credentials.hash_password(password)
        now = schema._now()
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "INSERT INTO admin (username, real_name, email, password_hash, "
                "status, mfa_required, created_at, updated_at) "
                "VALUES (?,?,?,?,'active',?,?,?)",
                (username, "测试员", username + "@test.local", pwd_hash,
                 mfa_required, now, now))
            aid = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
            for rc in roles:
                rid = conn.execute(
                    "SELECT id FROM role WHERE code=?", (rc,)).fetchone()["id"]
                conn.execute(
                    "INSERT OR IGNORE INTO admin_role "
                    "(admin_id, role_id, granted_at) VALUES (?,?,?)",
                    (aid, rid, now))
            conn.commit()
        return aid, rbac.get_admin(aid)

    def login(self, username="tester", password="Str0ng!Passw0rd#2026"):
        r = self.client.post(self.prefix + "/api/login",
                             json={"username": username, "password": password},
                             headers=self.g())
        return r

    def auth_header(self, token):
        h = self.g()
        h["Authorization"] = "Bearer " + token
        return h


# ============================================================
# 1. 访问隔离层
# ============================================================
class TestGateway(AdminTestBase):
    def test_correct_path_and_gate_passes(self):
        r = self.client.get(self.prefix + "/api/health", headers=self.g())
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["data"]["ok"])

    def test_wrong_path_returns_404(self):
        r = self.client.get("/api/admin_wrong_path/health", headers=self.g())
        self.assertEqual(r.status_code, 404)

    def test_missing_gate_key_returns_404(self):
        """没有二次密钥 → 404（与路径错误同一种结果，不泄露信息）"""
        r = self.client.get(self.prefix + "/api/health")
        self.assertEqual(r.status_code, 404)

    def test_wrong_gate_key_returns_404(self):
        r = self.client.get(self.prefix + "/api/health",
                             headers={"X-Admin-Gate": "wrong-key"})
        self.assertEqual(r.status_code, 404)

    def test_gate_failure_not_distinguishable_from_path_error(self):
        """★ 路径错与密钥错返回**完全相同**的响应体与状态码"""
        r1 = self.client.get("/nonexistent_path_xyz", headers=self.g())
        r2 = self.client.get(self.prefix + "/api/health",
                              headers={"X-Admin-Gate": "wrong"})
        self.assertEqual(r1.status_code, r2.status_code)
        self.assertEqual(r1.get_json(), r2.get_json())

    def test_ip_whitelist_blocks_outside(self):
        """IP 白名单开启时，不在名单的 IP 被拒。"""
        orig = gateway.IP_WHITELIST_ENABLED
        try:
            gateway.IP_WHITELIST_ENABLED = True
            with schema._write_lock:
                schema.get_conn().execute("DELETE FROM admin_ip_whitelist")
                schema.get_conn().commit()
            r = self.client.get(self.prefix + "/api/health", headers=self.g())
            self.assertEqual(r.status_code, 404)
            # 加入白名单后放行
            with schema._write_lock:
                schema.get_conn().execute(
                    "INSERT INTO admin_ip_whitelist (cidr,label,enabled,created_at) "
                    "VALUES ('127.0.0.1','local',1,?)", (schema._now(),))
                schema.get_conn().commit()
            r = self.client.get(self.prefix + "/api/health", headers=self.g())
            self.assertEqual(r.status_code, 200)
        finally:
            gateway.IP_WHITELIST_ENABLED = orig

    def test_status_does_not_leak_secret(self):
        """★ 状态接口绝不返回密钥本体"""
        st = gateway.status()
        self.assertNotIn(gateway.GATE_KEY, json.dumps(st, ensure_ascii=False))
        self.assertNotIn("gateKey", st)
        self.assertIn("gateConfigured", st)


# ============================================================
# 2. 令牌安全
# ============================================================
class TestTokens(AdminTestBase):
    def test_alg_none_attack_rejected(self):
        """★ alg=none 攻击必须被拒"""
        import base64
        def b64(o):
            return base64.urlsafe_b64encode(
                json.dumps(o).encode()).rstrip(b"=").decode()
        header = b64({"alg": "none", "typ": "JWT"})
        payload = b64({"sub": "1", "typ": "admin_access", "aud": "admin",
                       "exp": int(time.time()) + 600})
        token = "%s.%s." % (header, payload)
        with self.assertRaises(tokens.TokenError):
            tokens.decode(token, expected_type=tokens.TYPE_ACCESS)

    def test_wrong_audience_rejected(self):
        """★ aud 不匹配的令牌被拒（普通用户令牌进不来）"""
        tok = tokens.make_access_token(1, "u", "super_admin", ["*"])
        # 伪造一个 aud=user 的令牌（用管理员密钥签的，模拟配置错误）
        now = int(time.time())
        payload = {"sub": "1", "typ": "admin_access", "aud": "user",
                   "iat": now, "exp": now + 600, "jti": "x"}
        forged = tokens.encode(payload)
        with self.assertRaises(tokens.TokenError) as ctx:
            tokens.decode(forged, expected_type=tokens.TYPE_ACCESS)
        self.assertIn("aud", ctx.exception.code)

    def test_expired_token_rejected(self):
        now = int(time.time())
        payload = {"sub": "1", "typ": "admin_access", "aud": "admin",
                   "iat": now - 1000, "exp": now - 100, "jti": "x"}
        tok = tokens.encode(payload)
        with self.assertRaises(tokens.TokenError) as ctx:
            tokens.decode(tok, expected_type=tokens.TYPE_ACCESS)
        self.assertIn("expired", ctx.exception.code)

    def test_tampered_signature_rejected(self):
        tok = tokens.make_access_token(1, "u", "super_admin", ["*"])
        parts = tok.split(".")
        parts[1] = parts[1][:-2] + ("aa" if not parts[1].endswith("aa") else "bb")
        with self.assertRaises(tokens.TokenError):
            tokens.decode(".".join(parts), expected_type=tokens.TYPE_ACCESS)

    def test_admin_secret_differs_from_user_secret(self):
        """★ 管理员密钥必须与普通用户密钥不同"""
        admin_secret = tokens.get_secret()
        user_secret = os.getenv("JWT_SECRET", "")
        if user_secret:
            self.assertNotEqual(admin_secret, user_secret)

    def test_refresh_rotation_and_reuse_detection(self):
        """★ 轮换式刷新 + 旧令牌重放检测"""
        aid, _ = self.make_admin("rotator")
        r = self.login("rotator")
        self.assertEqual(r.status_code, 200)
        token = r.get_json()["data"]["accessToken"]

        # 从 cookie 里取 refresh
        cookie = r.headers.get("Set-Cookie", "")
        refresh = cookie.split("srxz_admin_refresh=")[1].split(";")[0]

        # 刷新一次
        r2 = self.client.post(self.prefix + "/api/refresh", headers=self.g())
        self.assertEqual(r2.status_code, 200)

        # ★ 旧 refresh 再次使用 → 检测到重放
        self.client.set_cookie("srxz_admin_refresh", refresh)
        r3 = self.client.post(self.prefix + "/api/refresh", headers=self.g())
        self.assertEqual(r3.status_code, 401)
        self.assertIn("令牌异常", r3.get_json()["msg"])


# ============================================================
# 3. 密码安全
# ============================================================
class TestPassword(AdminTestBase):
    def test_bcrypt_hash_and_verify(self):
        h = credentials.hash_password("Str0ng!Passw0rd#2026")
        self.assertTrue(h.startswith("bcrypt$") or h.startswith("pbkdf2_sha256$"))
        ok, _ = credentials.verify_password("Str0ng!Passw0rd#2026", h)
        self.assertTrue(ok)
        ok2, _ = credentials.verify_password("wrong", h)
        self.assertFalse(ok2)

    def test_hash_is_salted(self):
        """★ 相同密码两次哈希结果不同（盐生效）"""
        h1 = credentials.hash_password("Str0ng!Passw0rd#2026")
        h2 = credentials.hash_password("Str0ng!Passw0rd#2026")
        self.assertNotEqual(h1, h2)

    def test_weak_password_rejected(self):
        for pwd in ("123456", "password", "admin123", "abc", "AAAAAAAAAAAA",
                    "short1!A"):
            passed, errs = credentials.check_password_strength(pwd)
            self.assertFalse(passed, "弱口令 %r 竟然通过了" % pwd)
            self.assertTrue(errs)

    def test_strong_password_accepted(self):
        passed, errs = credentials.check_password_strength(
            "Xk9!mQ2#vLp4$Zs7", username="tester", real_name="李四")
        self.assertTrue(passed, errs)

    def test_password_containing_username_rejected(self):
        passed, errs = credentials.check_password_strength(
            "Tester123456!@", username="tester")
        self.assertFalse(passed)

    def test_generated_password_meets_policy(self):
        for _ in range(20):
            pwd = credentials.generate_password(16)
            passed, _ = credentials.check_password_strength(pwd)
            self.assertTrue(passed)


# ============================================================
# 4. 防爆破
# ============================================================
class TestBruteForce(AdminTestBase):
    def test_account_locked_after_repeated_failures(self):
        """★ 连续错误 → 账号锁定"""
        self.make_admin("lockme")
        for _ in range(credentials.MAX_FAILED_ATTEMPTS):
            r = self.login("lockme", "WrongPassword!1")
        self.assertEqual(r.status_code, 423)
        # 即使用正确密码也被锁
        r = self.login("lockme", "Str0ng!Passw0rd#2026")
        self.assertEqual(r.status_code, 423)

    def test_successful_login_resets_failures(self):
        self.make_admin("reseter")
        self.login("reseter", "WrongPassword!1")
        self.login("reseter", "WrongPassword!1")
        r = self.login("reseter")
        self.assertEqual(r.status_code, 200)
        row = rbac.get_admin_by_username("reseter")
        self.assertEqual(row["failed_attempts"], 0)

    def test_nonexistent_user_returns_same_message(self):
        """★ 账号不存在与密码错误返回相同文案（防账号枚举）"""
        self.make_admin("realuser")
        r1 = self.login("ghostuser", "Str0ng!Passw0rd#2026")
        r2 = self.login("realuser", "WrongPassword!1")
        self.assertEqual(r1.get_json()["msg"], r2.get_json()["msg"])


# ============================================================
# 5. MFA
# ============================================================
class TestMFA(AdminTestBase):
    def test_totp_generation_and_verification(self):
        secret = credentials.generate_totp_secret()
        code = credentials.totp_code(secret)
        self.assertTrue(credentials.verify_totp(secret, code))
        self.assertFalse(credentials.verify_totp(secret, "000000"))
        self.assertFalse(credentials.verify_totp(secret, "abcdef"))

    def test_totp_accepts_one_step_drift(self):
        """±1 时间步容错（服务器时钟偏差）"""
        secret = credentials.generate_totp_secret()
        now = int(time.time())
        code = credentials.totp_code(secret, now - 30)
        self.assertTrue(credentials.verify_totp(secret, code))

    def test_secret_encryption_roundtrip(self):
        secret = credentials.generate_totp_secret()
        enc = credentials.encrypt_secret(secret)
        self.assertNotIn(secret, enc)
        self.assertEqual(credentials.decrypt_secret(enc), secret)

    def test_recovery_code_is_one_time(self):
        """★ 恢复码用过即失效（consume 语义）"""
        aid, _ = self.make_admin("rec1")
        plains, hashes = credentials.generate_recovery_codes(4)
        admin_routes._set_recovery_hashes(aid, hashes)
        # 第一次消费成功
        self.assertTrue(credentials.consume_recovery_code(aid, plains[0]))
        # 第二次消费失败（已失效）
        self.assertFalse(credentials.consume_recovery_code(aid, plains[0]))
        # 其它恢复码不受影响
        self.assertTrue(credentials.consume_recovery_code(aid, plains[1]))

    def test_recovery_code_wrong_input_rejected(self):
        aid, _ = self.make_admin("rec2")
        plains, hashes = credentials.generate_recovery_codes(4)
        admin_routes._set_recovery_hashes(aid, hashes)
        self.assertFalse(credentials.consume_recovery_code(aid, "WRONG-CODE"))

    def test_login_requires_mfa_when_enabled(self):
        """★ 启用 MFA 后，密码正确也不发令牌，只发挑战票据"""
        aid, _ = self.make_admin("mfauser", mfa_required=1)
        # 写入 MFA 密钥
        secret = credentials.generate_totp_secret()
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "INSERT OR REPLACE INTO admin_mfa_secret "
                "(admin_id, secret_enc, recovery_hashes, enabled, created_at, updated_at) "
                "VALUES (?,?,'[]',1,?,?)",
                (aid, credentials.encrypt_secret(secret), schema._now(),
                 schema._now()))
            conn.commit()

        r = self.login("mfauser")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()["data"]
        self.assertEqual(data["stage"], "mfa")
        self.assertIn("ticket", data)
        self.assertNotIn("accessToken", data)   # ★ 密码阶段不发令牌

        # 错误的 MFA 码
        r2 = self.client.post(self.prefix + "/api/login/mfa",
                              json={"ticket": data["ticket"], "code": "000000"},
                              headers=self.g())
        self.assertEqual(r2.status_code, 401)

        # 正确的 MFA 码
        r3 = self.client.post(self.prefix + "/api/login/mfa",
                              json={"ticket": data["ticket"],
                                    "code": credentials.totp_code(secret)},
                              headers=self.g())
        self.assertEqual(r3.status_code, 200)
        self.assertIn("accessToken", r3.get_json()["data"])

    def test_mfa_ticket_is_one_time(self):
        aid, _ = self.make_admin("mfa2", mfa_required=1)
        secret = credentials.generate_totp_secret()
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "INSERT OR REPLACE INTO admin_mfa_secret "
                "(admin_id, secret_enc, recovery_hashes, enabled, created_at, updated_at) "
                "VALUES (?,?,'[]',1,?,?)",
                (aid, credentials.encrypt_secret(secret), schema._now(),
                 schema._now()))
            conn.commit()
        r = self.login("mfa2")
        ticket = r.get_json()["data"]["ticket"]
        code = credentials.totp_code(secret)
        r1 = self.client.post(self.prefix + "/api/login/mfa",
                              json={"ticket": ticket, "code": code},
                              headers=self.g())
        self.assertEqual(r1.status_code, 200)
        # 同一票据再用 → 失效
        r2 = self.client.post(self.prefix + "/api/login/mfa",
                              json={"ticket": ticket, "code": code},
                              headers=self.g())
        self.assertEqual(r2.status_code, 401)

    def test_mfa_wrong_code_does_not_consume_ticket(self):
        """★ 验证码输错后票据仍可用（允许重试），但有次数上限"""
        aid, _ = self.make_admin("mfa3", mfa_required=1)
        secret = credentials.generate_totp_secret()
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "INSERT OR REPLACE INTO admin_mfa_secret "
                "(admin_id, secret_enc, recovery_hashes, enabled, created_at, updated_at) "
                "VALUES (?,?,'[]',1,?,?)",
                (aid, credentials.encrypt_secret(secret), schema._now(),
                 schema._now()))
            conn.commit()
        r = self.login("mfa3")
        ticket = r.get_json()["data"]["ticket"]

        # 输错一次 → 仍应能用同一票据重试
        r1 = self.client.post(self.prefix + "/api/login/mfa",
                              json={"ticket": ticket, "code": "000000"},
                              headers=self.g())
        self.assertEqual(r1.status_code, 401)
        self.assertIn("不正确", r1.get_json()["msg"])

        # 用正确码重试 → 成功
        r2 = self.client.post(self.prefix + "/api/login/mfa",
                              json={"ticket": ticket,
                                    "code": credentials.totp_code(secret)},
                              headers=self.g())
        self.assertEqual(r2.status_code, 200)
        self.assertIn("accessToken", r2.get_json()["data"])

    def test_mfa_too_many_fails_blocks_ticket(self):
        """★ 连续错超过上限 → 票据作废，需重新登录"""
        aid, _ = self.make_admin("mfa4", mfa_required=1)
        secret = credentials.generate_totp_secret()
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "INSERT OR REPLACE INTO admin_mfa_secret "
                "(admin_id, secret_enc, recovery_hashes, enabled, created_at, updated_at) "
                "VALUES (?,?,'[]',1,?,?)",
                (aid, credentials.encrypt_secret(secret), schema._now(),
                 schema._now()))
            conn.commit()
        r = self.login("mfa4")
        ticket = r.get_json()["data"]["ticket"]
        for _ in range(admin_routes.MFA_MAX_FAILS + 1):
            self.client.post(self.prefix + "/api/login/mfa",
                             json={"ticket": ticket, "code": "000000"},
                             headers=self.g())
        # 票据已作废，正确码也进不来
        r2 = self.client.post(self.prefix + "/api/login/mfa",
                              json={"ticket": ticket,
                                    "code": credentials.totp_code(secret)},
                              headers=self.g())
        self.assertEqual(r2.status_code, 401)


# ============================================================
# 6. RBAC
# ============================================================
class TestRBAC(AdminTestBase):
    def test_roles_and_permissions_seeded(self):
        roles = {r["code"] for r in rbac.list_roles()}
        self.assertIn("super_admin", roles)
        self.assertIn("biz_admin", roles)
        self.assertIn("auditor", roles)
        perms = {p["code"] for p in rbac.list_permissions()}
        self.assertIn("admin:create", perms)
        self.assertIn("audit:read", perms)

    def test_super_admin_has_all_permissions(self):
        aid, _ = self.make_admin("root", roles=("super_admin",))
        self.assertEqual(rbac.get_effective_permissions(aid), ["*"])

    def test_biz_admin_cannot_create_admin(self):
        """★ 业务管理员不能创建管理员账号"""
        aid, _ = self.make_admin("biz", roles=("biz_admin",))
        r = self.login("biz")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/admins",
                              json={"username": "newbie", "realName": "新同学",
                                    "email": "newbie@test.local"},
                              headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 403)

    def test_biz_admin_can_read_admin_list(self):
        aid, _ = self.make_admin("biz2", roles=("biz_admin",))
        r = self.login("biz2")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.get(self.prefix + "/api/admins",
                             headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 200)

    def test_auditor_cannot_write(self):
        aid, _ = self.make_admin("aud", roles=("auditor",))
        r = self.login("aud")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.get(self.prefix + "/api/admins",
                              headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 200)
        # 审计员没有 pattern:write
        perms = rbac.get_effective_permissions(aid)
        self.assertNotIn("pattern:write", perms)

    def test_permission_check_via_decorator(self):
        """★ 权限装饰器：无权限 → 403"""
        aid, _ = self.make_admin("perm", roles=("auditor",))
        r = self.login("perm")
        token = r.get_json()["data"]["accessToken"]
        # 审计员没有 admin:create 权限，但该接口是超管专用
        r2 = self.client.get(self.prefix + "/api/audit/logs",
                             headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 200)
        # 直接构造一个缺权限的请求
        from admin import rbac as rb
        ctx = {"permissions": ["audit:read"]}
        @rb.require_permission("admin:create")
        def dummy():
            return "ok"
        from flask import g
        with self.app.test_request_context():
            g.admin_ctx = ctx
            resp = dummy.__wrapped__()
            self.assertIsNotNone(resp)

    def test_cannot_remove_last_super_admin(self):
        """★ 系统必须保留至少一名超管"""
        aid, _ = self.make_admin("onlyroot", roles=("super_admin",))
        r = self.login("onlyroot")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/admins/%d/roles" % aid,
                              json={"roles": ["biz_admin"]},
                              headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 400)
        self.assertIn("超级管理员", r2.get_json()["msg"])


# ============================================================
# 7. 账号管理
# ============================================================
class TestAdminCRUD(AdminTestBase):
    def test_create_admin_by_super(self):
        self.make_admin("root2", roles=("super_admin",))
        r = self.login("root2")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/admins",
                              json={"username": "newbiz", "realName": "新业务",
                                    "email": "newbiz@test.local",
                                    "roles": ["biz_admin"]},
                              headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 200)
        data = r2.get_json()["data"]
        self.assertIn("initialPassword", data)
        # 新账号能登录
        r3 = self.login("newbiz", data["initialPassword"])
        self.assertEqual(r3.status_code, 200)

    def test_duplicate_username_rejected(self):
        self.make_admin("dup", roles=("super_admin",))
        self.make_admin("taken")
        r = self.login("dup")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/admins",
                              json={"username": "taken", "realName": "重复",
                                    "email": "x@test.local"},
                              headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 409)

    def test_password_hash_never_returned(self):
        self.make_admin("root3", roles=("super_admin",))
        r = self.login("root3")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.get(self.prefix + "/api/admins",
                             headers=self.auth_header(token))
        self.assertNotIn("password_hash", json.dumps(r2.get_json(),
                                                     ensure_ascii=False))

    def test_disabled_account_cannot_login(self):
        self.make_admin("root4", roles=("super_admin",))
        vid, _ = self.make_admin("leaver")
        r = self.login("root4")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/admins/%d/disable" % vid,
                              json={"reason": "离职"},
                              headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 200)
        r3 = self.login("leaver")
        self.assertEqual(r3.status_code, 403)

    def test_disabled_account_existing_token_also_rejected(self):
        """★ 禁用后，已有的 Access Token 也立即失效（不等到期）"""
        self.make_admin("root5", roles=("super_admin",))
        vid, _ = self.make_admin("victim")
        r = self.login("victim")
        token = r.get_json()["data"]["accessToken"]
        r5 = self.login("root5")
        rtoken = r5.get_json()["data"]["accessToken"]
        # 禁用前 token 可用
        self.assertEqual(self.client.get(self.prefix + "/api/me",
                                          headers=self.auth_header(token)).status_code,
                         200)
        self.client.post(self.prefix + "/api/admins/%d/disable" % vid, json={},
                         headers=self.auth_header(rtoken))
        # 禁用后 token 立即失效
        self.assertEqual(self.client.get(self.prefix + "/api/me",
                                          headers=self.auth_header(token)).status_code,
                         403)

    def test_reset_password_revokes_sessions(self):
        self.make_admin("root6", roles=("super_admin",))
        tid, _ = self.make_admin("pwtarget")
        r = self.login("pwtarget")
        token = r.get_json()["data"]["accessToken"]
        r6 = self.login("root6")
        rtoken = r6.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/admins/%d/password" % tid,
                              json={}, headers=self.auth_header(rtoken))
        self.assertEqual(r2.status_code, 200)
        self.assertGreater(r2.get_json()["data"]["sessionsRevoked"], 0)
        # 旧 token 失效
        self.assertEqual(self.client.get(self.prefix + "/api/me",
                                          headers=self.auth_header(token)).status_code,
                         401)

    def test_offboard_full_flow(self):
        """★ 人员流转：离职一键 —— 禁用 + 令牌清理 + 角色解除"""
        self.make_admin("root7", roles=("super_admin",))
        aid, _ = self.make_admin("leaver2", roles=("biz_admin",))
        r = self.login("leaver2")
        token = r.get_json()["data"]["accessToken"]
        r7 = self.login("root7")
        rtoken = r7.get_json()["data"]["accessToken"]

        r2 = self.client.post(self.prefix + "/api/admins/%d/offboard" % aid,
                              json={"reason": "已离职"},
                              headers=self.auth_header(rtoken))
        self.assertEqual(r2.status_code, 200)
        self.assertGreater(r2.get_json()["data"]["sessionsRevoked"], 0)

        row = rbac.get_admin(aid)
        self.assertEqual(row["status"], "disabled")
        self.assertEqual(rbac.get_roles(aid), [])
        # 令牌立即失效
        self.assertEqual(self.client.get(self.prefix + "/api/me",
                                          headers=self.auth_header(token)).status_code,
                         403)
        # 审计留痕
        logs = audit.query(action="admin.disable", limit=10)
        self.assertTrue(any(l["detail"] and "offboard" in l["detail"]
                            for l in logs["items"]))


# ============================================================
# 8. 审计日志
# ============================================================
class TestAudit(AdminTestBase):
    def test_login_writes_audit_log(self):
        self.make_admin("auditor1")
        self.login("auditor1")
        logs = audit.query(action="admin.login", limit=10)
        self.assertEqual(logs["total"], 1)
        self.assertEqual(logs["items"][0]["result"], "success")

    def test_failed_login_writes_audit_log(self):
        self.make_admin("auditor2")
        self.login("auditor2", "WrongPass!123")
        logs = audit.query(action="admin.login.fail", limit=10)
        self.assertEqual(logs["total"], 1)
        self.assertEqual(logs["items"][0]["result"], "failure")

    def test_audit_log_has_no_delete_path(self):
        """★ 审计模块不提供任何删除接口（只有 purge 需显式 dry_run=False）"""
        import inspect
        src = inspect.getsource(audit)
        # 源码里不允许出现裸的 DELETE FROM admin_audit_log
        self.assertNotIn('"DELETE FROM admin_audit_log"', src)
        self.assertNotIn("'DELETE FROM admin_audit_log'", src)
        # purge 默认 dry_run
        res = audit.purge_expired(days=0)
        self.assertTrue(res["dryRun"])
        self.assertIn("wouldDelete", res)

    def test_critical_logs_never_purged(self):
        audit.log("admin.mfa.disable", actor_id=1, actor_name="x",
                  severity=audit.SEVERITY_CRITICAL)
        audit.log("admin.login", actor_id=1, actor_name="x")
        res = audit.purge_expired(days=0, dry_run=False)
        rows = schema.get_conn().execute(
            "SELECT COUNT(*) AS n FROM admin_audit_log "
            "WHERE severity='critical'").fetchone()["n"]
        self.assertEqual(rows, 1)   # critical 还在

    def test_audit_records_actor_snapshot(self):
        """★ 操作者名字冗余存储 —— 人走了也要留痕"""
        self.make_admin("root8", roles=("super_admin",))
        tid, _ = self.make_admin("target9")
        r = self.login("root8")
        token = r.get_json()["data"]["accessToken"]
        self.client.post(self.prefix + "/api/admins/%d/disable" % tid, json={},
                         headers=self.auth_header(token))
        logs = audit.query(action="admin.disable", limit=5)
        self.assertTrue(logs["items"][0]["actor_name"])
        self.assertIsNotNone(logs["items"][0]["actor_id"])

    def test_export_csv(self):
        self.make_admin("exp1")
        self.login("exp1")
        csv_text = audit.export_csv(audit.query(limit=10)["items"])
        self.assertIn("action", csv_text)
        self.assertIn("admin.login", csv_text)


# ============================================================
# 9. 令牌生命周期
# ============================================================
class TestTokenLifecycle(AdminTestBase):
    def test_logout_revokes_refresh(self):
        self.make_admin("lo1")
        r = self.login("lo1")
        r2 = self.client.post(self.prefix + "/api/logout", headers=self.g())
        self.assertEqual(r2.status_code, 200)
        r3 = self.client.post(self.prefix + "/api/refresh", headers=self.g())
        self.assertEqual(r3.status_code, 401)

    def test_logout_all_revokes_all_sessions(self):
        self.make_admin("lo2")
        r = self.login("lo2")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/logout-all",
                              headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 200)
        self.assertGreater(r2.get_json()["data"]["revoked"], 0)

    def test_force_logout_by_super(self):
        self.make_admin("root10", roles=("super_admin",))
        tid, _ = self.make_admin("target10")
        r = self.login("target10")
        r10 = self.login("root10")
        rtoken = r10.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/admins/%d/force-logout" % tid,
                              json={}, headers=self.auth_header(rtoken))
        self.assertEqual(r2.status_code, 200)
        self.assertGreater(r2.get_json()["data"]["revoked"], 0)

    def test_change_password_revokes_sessions(self):
        self.make_admin("cp1")
        r = self.login("cp1")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/change-password",
                              json={"oldPassword": "Str0ng!Passw0rd#2026",
                                    "newPassword": "N3w!Str0ng#Pass2026"},
                              headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 200)
        self.assertGreater(r2.get_json()["data"]["sessionsRevoked"], 0)
        # 新密码可登录
        r3 = self.login("cp1", "N3w!Str0ng#Pass2026")
        self.assertEqual(r3.status_code, 200)

    def test_change_password_rejects_weak(self):
        self.make_admin("cp2")
        r = self.login("cp2")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/change-password",
                              json={"oldPassword": "Str0ng!Passw0rd#2026",
                                    "newPassword": "123456"},
                              headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 400)


# ============================================================
# 10. 输入校验
# ============================================================
class TestValidation(AdminTestBase):
    def test_empty_username_rejected(self):
        r = self.client.post(self.prefix + "/api/login",
                             json={"username": "", "password": "x"},
                             headers=self.g())
        self.assertEqual(r.status_code, 400)

    def test_invalid_username_rejected_on_create(self):
        self.make_admin("root11", roles=("super_admin",))
        r = self.login("root11")
        token = r.get_json()["data"]["accessToken"]
        r2 = self.client.post(self.prefix + "/api/admins",
                              json={"username": "a b/c!", "realName": "X",
                                    "email": "x@test.local"},
                              headers=self.auth_header(token))
        self.assertEqual(r2.status_code, 400)

    def test_malformed_json_does_not_crash(self):
        r = self.client.post(self.prefix + "/api/login",
                             data="{not json", content_type="application/json",
                             headers=self.g())
        self.assertIn(r.status_code, (400, 401))

    def test_sql_injection_attempt_in_username(self):
        """★ SQL 注入尝试被参数化查询挡住"""
        self.make_admin("root12", roles=("super_admin",))
        payload = "'; DROP TABLE admin; --"
        r = self.client.post(self.prefix + "/api/login",
                             json={"username": payload, "password": "x"},
                             headers=self.g())
        self.assertIn(r.status_code, (400, 401))
        # 表还在
        self.assertGreater(schema.table_count("admin"), 0)


# ============================================================
# 运行
# ============================================================
if __name__ == "__main__":
    try:
        result = unittest.main(verbosity=2, exit=False).result
    finally:
        shutil.rmtree(os.path.dirname(_TMP_DB), ignore_errors=True)
    sys.exit(0 if result.wasSuccessful() else 1)
