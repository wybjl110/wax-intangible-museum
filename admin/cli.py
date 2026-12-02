# -*- coding: utf-8 -*-
"""
管理员命令行工具
============================================================
用法：
    python -m admin.cli init          # 初始化建表 + 种子数据 + 首个超管
    python -m admin.cli status        # 查看系统状态（路径前缀、账号数等）
    python -m admin.cli create-admin  # 交互式创建管理员
    python -m admin.cli list-admins   # 列出管理员
    python -m admin.cli reset-pwd <username>   # 重置密码
    python -m admin.cli disable <username>     # 禁用（离职）
    python -m admin.cli offboard <username>    # 离职一键流程
    python -m admin.cli purge-tokens  # 清理过期令牌
    python -m admin.cli audit-stats   # 审计统计
    python -m admin.cli export-audit [outfile]  # 导出审计日志 CSV

★ init 会打印**隐形路径与二次密钥** —— 这是管理员第一次登录的必要信息，
  只在初始化时输出一次，之后可再次用 `status` 查看路径（密钥不可再取）。
"""
import os
import sys
import getpass
import argparse

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# ★ 必须在 import gateway **之前**读 .env：gateway 的 PATH_PREFIX / GATE_KEY
#   是在模块导入时求值的。这里不加载的话，CLI 会读到 admin/.admin_gate 的旧值，
#   并错误汇报「来源=本地文件」——和服务器实际生效的 .env 不一致，极难排查。
#   与 server.py 保持同一套行为：装了 dotenv 就用，没装则退回系统环境变量。
try:
    from dotenv import load_dotenv, find_dotenv
    load_dotenv(find_dotenv(usecwd=False) or os.path.join(BASE_DIR, ".env"))
except Exception:      # noqa: BLE001
    pass

from admin import schema, gateway, credentials, rbac, audit, tokens  # noqa: E402


# ============================================================
# 输出helpers
# ============================================================
def _line(char="-", n=62):
    print(char * n)


def _title(t):
    print()
    _line("=")
    print("  " + t)
    _line("=")


def _err(msg):
    print("[错误] " + str(msg))


def _ok(msg):
    print("[完成] " + str(msg))


# ============================================================
# init
# ============================================================
def cmd_init(args):
    """建表 + 种子 + 首个超级管理员。"""
    _title("初始化管理员体系")
    schema.bootstrap()
    _ok("数据表已就绪，内置角色与权限已写入")

    # 是否已有超管
    existing = schema.get_conn().execute(
        "SELECT COUNT(*) AS n FROM admin a "
        "JOIN admin_role ar ON ar.admin_id=a.id "
        "JOIN role r ON r.id=ar.role_id "
        "WHERE r.code='super_admin'").fetchone()["n"]
    if existing:
        print("已存在超级管理员，跳过创建。")
    else:
        print("\n请设置首个超级管理员（唯一拥有全部权限）：")
        while True:
            username = input("  账号名（字母开头，4-32位）: ").strip()
            if not rbac.__dict__.get("_x"):
                pass
            if not _valid_username(username):
                _err("账号名不合法")
                continue
            if schema.admin_exists(username=username):
                _err("该账号名已被占用")
                continue
            break
        real_name = input("  真实姓名: ").strip()
        while not real_name:
            _err("真实姓名不能为空")
            real_name = input("  真实姓名: ").strip()
        email = input("  邮箱: ").strip().lower()
        while "@" not in email:
            _err("邮箱格式不正确")
            email = input("  邮箱: ").strip().lower()
        if schema.admin_exists(email=email):
            _err("该邮箱已被占用，换一个")
            return 1
        while True:
            pwd = getpass.getpass("  初始密码（≥12位，含大小写+数字+符号）: ")
            passed, errs = credentials.check_password_strength(
                pwd, username=username, real_name=real_name)
            if passed:
                break
            for e in errs:
                _err(e)
        pwd2 = getpass.getpass("  再次输入: ")
        if pwd != pwd2:
            _err("两次输入不一致")
            return 1

        pwd_hash = credentials.hash_password(pwd)
        now = schema._now()
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "INSERT INTO admin (username, real_name, email, password_hash, "
                "status, mfa_required, created_at, updated_at) "
                "VALUES (?,?,?,?,'active',1,?,?)",
                (username, real_name, email, pwd_hash, now, now))
            aid = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
            rid = conn.execute(
                "SELECT id FROM role WHERE code='super_admin'").fetchone()["id"]
            conn.execute(
                "INSERT OR IGNORE INTO admin_role "
                "(admin_id, role_id, granted_by, granted_at) VALUES (?,?,NULL,?)",
                (aid, rid, now))
            conn.commit()
        _ok("超级管理员已创建：%s（%s）" % (username, real_name))

    # 输出访问信息
    _title("管理后台访问信息（请妥善保管）")
    print("  隐形路径前缀 : %s" % gateway.PATH_PREFIX)
    print("  登录入口     : http://<你的域名>%s/login" % gateway.PATH_PREFIX)
    print("  二次密钥头   : %s" % gateway.GATE_HEADER)
    print("  二次密钥     : %s" % gateway.GATE_KEY)
    print()
    print("  ★ 二次密钥只显示这一次，请立即保存到密码管理器。")
    print("  ★ 后续如需查看路径，可运行：python -m admin.cli status")
    _line("=")
    return 0


def _valid_username(name):
    import re
    return bool(re.match(r"^[A-Za-z][A-Za-z0-9._]{3,31}$", name or ""))


# ============================================================
# status
# ============================================================
def cmd_status(args):
    _title("管理员体系状态")
    print("  隐形路径前缀 : %s" % gateway.PATH_PREFIX)
    print("  二次密钥头   : %s" % gateway.GATE_HEADER)
    print("  密钥已配置   : %s" % ("是" if gateway.GATE_KEY else "否"))
    print("  IP 白名单    : %s（%d 条）"
          % ("启用" if gateway.IP_WHITELIST_ENABLED else "关闭",
             schema.table_count("admin_ip_whitelist")))
    print()
    print("  管理员总数   : %d" % schema.table_count("admin"))
    print("  角色数       : %d" % schema.table_count("role"))
    print("  权限点数     : %d" % schema.table_count("permission"))
    print("  审计日志     : %d 条" % schema.table_count("admin_audit_log"))
    print("  有效会话     : %d" % tokens.count_active())
    print()
    print("  密码算法     : %s" % credentials.kdf_info()["algorithm"])
    print("  JWT 密钥     : %s" % ("已配置" if tokens.secret_is_configured() else "未配置"))
    _line("=")
    return 0


# ============================================================
# show-entry（查固定管理入口与 Gate Key）
# ============================================================
def cmd_show_entry(args):
    """
    打印管理入口路径与二次密钥，供管理员登录时照抄。

    ★ 这里会明文输出 Gate Key —— 这是**有意为之**：
      能执行本命令的人本来就能直接读 admin/.admin_gate 或 .env，
      不构成新增暴露面；反而省掉「密钥在哪个文件、哪一段」的排查成本。
      但所以**不要**在录屏、共享终端或 CI 日志里跑它。
    """
    _title("管理入口（固定值）")
    port = (os.getenv("PORT") or "5000").strip()
    print("  入口路径 : %s" % gateway.PATH_PREFIX)
    print("  登录页面 : http://127.0.0.1:%s/governance.html" % port)
    print("  接口前缀 : http://127.0.0.1:%s%s/api/..." % (port, gateway.PATH_PREFIX))
    print("  二次密钥 : %s" % gateway.GATE_KEY)
    src = ".env（ADMIN_GATE_KEY）" if (os.getenv("ADMIN_GATE_KEY") or "").strip() \
        else "admin/.admin_gate（本地文件）"
    print("  密钥来源 : %s" % src)
    print()
    print("  ⚠ 本输出含密钥，勿贴进公开渠道；改值后需重启服务才生效。")
    _line("=")
    return 0


# ============================================================
# create-admin
# ============================================================
def cmd_create_admin(args):
    _title("创建管理员")
    username = args.username
    if not _valid_username(username):
        _err("账号名不合法")
        return 1
    if schema.admin_exists(username=username):
        _err("该账号名已被占用")
        return 1
    real_name = args.real_name
    email = (args.email or "").lower()
    if "@" not in email:
        _err("邮箱格式不正确")
        return 1
    if schema.admin_exists(email=email):
        _err("该邮箱已被占用")
        return 1

    pwd = args.password or credentials.generate_password(16)
    passed, errs = credentials.check_password_strength(
        pwd, username=username, real_name=real_name)
    if not passed:
        for e in errs:
            _err(e)
        return 1

    role_codes = args.roles or ["biz_admin"]
    role_ids, err = _resolve(role_codes)
    if err:
        _err(err)
        return 1

    pwd_hash = credentials.hash_password(pwd)
    now = schema._now()
    conn = schema.get_conn()
    with schema._write_lock:
        conn.execute(
            "INSERT INTO admin (username, real_name, email, password_hash, "
            "status, mfa_required, created_at, updated_at) "
            "VALUES (?,?,?,?,'active',?,?,?)",
            (username, real_name, email, pwd_hash,
             1 if "super_admin" in role_codes else 0, now, now))
        aid = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        for rid in role_ids:
            conn.execute(
                "INSERT OR IGNORE INTO admin_role "
                "(admin_id, role_id, granted_at) VALUES (?,?,?)",
                (aid, rid, now))
        conn.commit()

    audit.log("admin.create", actor_id=None, actor_name="cli",
              target_type="admin", target_id=aid, target_name=username,
              detail={"roles": role_codes, "via": "cli"},
              severity=audit.SEVERITY_HIGH)
    _ok("管理员已创建：%s（%s）" % (username, real_name))
    print("  角色       : %s" % ", ".join(role_codes))
    print("  初始密码   : %s" % pwd)
    print("  ★ 请通过安全渠道交给本人，并要求首次登录后立即修改。")
    return 0


def _resolve(codes):
    valid = {r["code"]: r["id"] for r in rbac.list_roles()}
    ids = []
    for c in codes:
        if c not in valid:
            return [], "未知角色：%s" % c
        ids.append(valid[c])
    if not ids:
        return [], "至少需要一个角色"
    return ids, ""


# ============================================================
# list-admins
# ============================================================
def cmd_list_admins(args):
    _title("管理员列表")
    items = rbac.list_admins(limit=200)
    if not items:
        print("  （空）")
        return 0
    print("  %-4s %-16s %-12s %-10s %-22s %s"
          % ("ID", "账号", "姓名", "状态", "角色", "最后登录"))
    print("  " + "-" * 92)
    for a in items:
        roles = ",".join(r["code"] for r in a["roles"]) or "-"
        print("  %-4s %-16s %-12s %-10s %-22s %s"
              % (a["id"], a["username"], a["real_name"], a["status"],
                 roles, a.get("last_login_at") or "从未登录"))
    _line("=")
    return 0


# ============================================================
# reset-pwd / disable / offboard
# ============================================================
def cmd_reset_pwd(args):
    row = rbac.get_admin_by_username(args.username)
    if not row:
        _err("账号不存在")
        return 1
    pwd = credentials.generate_password(16)
    pwd_hash = credentials.hash_password(pwd)
    conn = schema.get_conn()
    with schema._write_lock:
        conn.execute(
            "UPDATE admin SET password_hash=?, password_changed_at=?, "
            "failed_attempts=0, locked_until=NULL, updated_at=? WHERE id=?",
            (pwd_hash, schema._now(), schema._now(), row["id"]))
        conn.commit()
    n = tokens.revoke_all_for_admin(row["id"], "password_reset")
    audit.log("admin.reset_password", actor_id=None, actor_name="cli",
              target_type="admin", target_id=row["id"],
              target_name=row["username"],
              detail={"sessionsRevoked": n, "via": "cli"},
              severity=audit.SEVERITY_HIGH)
    _ok("密码已重置")
    print("  账号     : %s" % row["username"])
    print("  新密码   : %s" % pwd)
    print("  已下线会话: %d" % n)
    return 0


def cmd_disable(args):
    row = rbac.get_admin_by_username(args.username)
    if not row:
        _err("账号不存在")
        return 1
    conn = schema.get_conn()
    with schema._write_lock:
        conn.execute(
            "UPDATE admin SET status='disabled', updated_at=? WHERE id=?",
            (schema._now(), row["id"]))
        conn.commit()
    n = tokens.revoke_all_for_admin(row["id"], "account_disabled")
    audit.log("admin.disable", actor_id=None, actor_name="cli",
              target_type="admin", target_id=row["id"],
              target_name=row["username"],
              detail={"reason": args.reason or "", "sessionsRevoked": n,
                      "via": "cli"},
              severity=audit.SEVERITY_HIGH)
    _ok("账号已禁用，已下线 %d 个会话" % n)
    return 0


def cmd_offboard(args):
    """离职一键流程：禁用 + 吊销令牌 + 解除角色 + 关闭 MFA。"""
    row = rbac.get_admin_by_username(args.username)
    if not row:
        _err("账号不存在")
        return 1
    conn = schema.get_conn()
    with schema._write_lock:
        conn.execute(
            "UPDATE admin SET status='disabled', failed_attempts=0, "
            "locked_until=NULL, updated_at=? WHERE id=?",
            (schema._now(), row["id"]))
        conn.commit()
    n = tokens.revoke_all_for_admin(row["id"], "offboarded")
    rbac.set_admin_roles(row["id"], [], None)
    audit.log("admin.disable", actor_id=None, actor_name="cli",
              target_type="admin", target_id=row["id"],
              target_name=row["username"],
              detail={"offboard": True, "reason": args.reason or "成员离职",
                      "sessionsRevoked": n, "via": "cli"},
              severity=audit.SEVERITY_CRITICAL)
    _ok("离职流程完成：%s 已禁用、%d 个会话下线、角色已解除" % (row["username"], n))
    return 0


# ============================================================
# 运维
# ============================================================
def cmd_purge_tokens(args):
    n = tokens.purge_expired()
    _ok("清理了 %d 条过期令牌记录" % n)
    return 0


def cmd_audit_stats(args):
    _title("审计日志统计")
    st = audit.stats()
    print("  总条数     : %d" % st["total"])
    print("  最早记录   : %s" % (st["oldest"] or "-"))
    print("  最新记录   : %s" % (st["newest"] or "-"))
    print("  留存期(天) : %d" % st["retentionDays"])
    print()
    print("  按严重级别 : %s" % st["bySeverity"])
    print("  按结果     : %s" % st["byResult"])
    _line("=")
    return 0


def cmd_export_audit(args):
    result = audit.query(limit=50000)
    out = args.outfile or ("admin_audit_%s.csv"
                           % __import__("datetime").datetime.now().strftime("%Y%m%d"))
    with open(out, "w", encoding="utf-8-sig", newline="") as fp:
        fp.write(audit.export_csv(result["items"]))
    audit.log("audit.export", actor_id=None, actor_name="cli",
              target_type="admin_audit_log",
              detail={"count": len(result["items"]), "via": "cli"},
              severity=audit.SEVERITY_HIGH)
    _ok("已导出 %d 条到 %s" % (len(result["items"]), out))
    return 0


# ============================================================
# main
# ============================================================
COMMANDS = {
    "init": cmd_init,
    "status": cmd_status,
    "show-entry": cmd_show_entry,
    "create-admin": cmd_create_admin,
    "list-admins": cmd_list_admins,
    "reset-pwd": cmd_reset_pwd,
    "disable": cmd_disable,
    "offboard": cmd_offboard,
    "purge-tokens": cmd_purge_tokens,
    "audit-stats": cmd_audit_stats,
    "export-audit": cmd_export_audit,
}


def main(argv=None):
    argv = list(argv or sys.argv[1:])
    if not argv or argv[0] in ("-h", "--help"):
        print("管理员命令行工具\n")
        print("  init                          初始化（建表+种子+首个超管）")
        print("  status                        查看系统状态")
        print("  show-entry                    查看固定管理入口与 Gate Key（含明文密钥）")
        print("  create-admin                  创建管理员")
        print("  list-admins                   列出管理员")
        print("  reset-pwd <username>          重置密码")
        print("  disable <username>            禁用账号")
        print("  offboard <username>           离职一键流程")
        print("  purge-tokens                  清理过期令牌")
        print("  audit-stats                   审计统计")
        print("  export-audit [outfile]        导出审计日志")
        return 0

    cmd = argv[0]
    if cmd not in COMMANDS:
        print("未知命令：%s（用 --help 看用法）" % cmd)
        return 1

    parser = argparse.ArgumentParser(prog="admin.cli")
    parser.add_argument("username", nargs="?")
    parser.add_argument("--real-name", dest="real_name", default="")
    parser.add_argument("--email", default="")
    parser.add_argument("--password", default="")
    parser.add_argument("--roles", nargs="*", default=None)
    parser.add_argument("--reason", default="")
    parser.add_argument("--outfile", default="")
    args = parser.parse_args(argv[1:])

    schema.bootstrap()
    return COMMANDS[cmd](args) or 0


if __name__ == "__main__":
    sys.exit(main())
