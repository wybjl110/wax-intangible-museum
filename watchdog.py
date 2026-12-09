#!/usr/bin/env python
# -*- coding: utf-8 -*-
import os
import sys
import time
import socket
import logging
import argparse
import subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))
LOCK = os.path.join(ROOT, ".watchdog.lock")
LOG_DIR = os.path.join(ROOT, "logs")
LOG_FILE = os.path.join(LOG_DIR, "watchdog.log")
PORT = int(os.environ.get("SRXZ_PORT", "5000"))
HOST = "127.0.0.1"
INTERVAL = 6.0
PYTHONW = sys.executable

# Windows 下必须加 CREATE_NO_WINDOW，否则分离出的子进程会闪一个黑框。
#
# ★★★ 真实事故（2026-10-19，第二轮）：只加 DETACHED_PROCESS 还不够。
#   DETACHED_PROCESS 只保证「不共用控制台」，进程仍然留在**父进程所在的 Job
#   对象**里。父进程一旦被终止/被杀（会话回收、ctrl-c、任务管理器结束进程树），
#   Windows 会连带终结整个 Job 内的所有进程 —— 实测就是：
#     --daemon 派生的 worker 成功写了日志、拉起了后端，
#     但父进程被 SIGTERM 时 worker 一起消失，端口重新变空。
#   ⇒ 必须额外加 CREATE_BREAKAWAY_FROM_JOB (0x01000000)，让子进程跳出 Job，
#     此后与父进程彻底无关。
#   该标志在父进程本身位于 Job 中时可能失败（ERROR_ACCESS_DENIED），
#   因此逐个尝试，宁可少一个标志也不能让整个启动失败。
DETACH_FLAGS = 0
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

if os.name == "nt":
    _candidates = [
        CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB,
        CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        CREATE_NO_WINDOW | DETACHED_PROCESS,
        CREATE_NO_WINDOW,
    ]

    def _resolve_flags():
        # 没有可用标志时退化为「直接 Popen」，宁可没脱离也不能不启动。
        if not _candidates:
            return 0
        return _candidates[0]

    DETACH_FLAGS = _resolve_flags()


def _flag_combos():
    """返回待尝试的 creationflags 组合，按脱离程度从高到低。"""
    if os.name != "nt":
        return [0]
    return [
        CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB,
        CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        CREATE_NO_WINDOW | DETACHED_PROCESS,
        CREATE_NO_WINDOW,
        0,
    ]


def _setup_logging():
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()],
    )


def port_alive(timeout=1.5):
    """只判断「有人在这个端口上应答」——比只看 ESTABLISHED 可靠。"""
    try:
        with socket.create_connection((HOST, PORT), timeout=timeout):
            return True
    except OSError:
        return False


def backend_healthy(timeout=3.0):
    """进一步确认对面确实是本项目后端，而不是别的进程占了 5000。"""
    try:
        import json
        import urllib.request
        req = urllib.request.Request(
            "http://%s:%d/api/ai/health" % (HOST, PORT), method="GET"
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return False
            body = json.loads(r.read().decode("utf-8", "replace"))
        return body.get("ok") is True and body.get("service") == "srxz-ai"
    except Exception:
        return False


# =====================启动模式说明（务必读完再改）=====================
# ★★ 真实事故（2026-10-19）：`start_server.bat` 原来写的是
#   `start "" /b %PY% watchdog.py`
#   `/b` = 不新建窗口、在当前 cmd 控制台里跑 ⇒ watchdog 的生命周期被绑在那个
#   黑色窗口上。用户一关窗口（或会话被回收），watchdog 一起死 ⇒ 6 秒自愈机制
#   完全失效 ⇒ 后端永远起不来。证据：logs/watchdog.log 是 **0 字节**，
#   即watchdog 一次都没成功进入主循环；而手动运行 `watchdog.py` 7 秒就拉起了后端。
#
# 三层修复：
#   第1 层  `--daemon`：父进程把 worker 以 DETACHED_PROCESS 拉起后**立刻退出**。
#           worker 不占控制台 ⇒ 关窗口/回收会话都不影响它。这是根治点。
#   第 2 层  `--ensure`：加锁跑 worker 循环。锁保证任何时刻只有一个守护。
#   第 3 层  `--install`：注册两个 Windows 计划任务（登录时 + 每 5 分钟）。
#           5 分钟那个是「watchdog 自己万一崩了」的兜底——它调--ensure，
#           发现锁空着就重新拉起，锁不空就秒退。
# ---------------------------------------------------------------------------

def _rotate_log(logpath, max_bytes=8 * 1024 * 1024):
    """单代轮转：超过阈值就改名为 .1（覆盖旧的 .1），下次从空文件重新写。

    ★ 为什么要它：server.log 原先只 append 从不轮转，实测已到 13MB / 171k 行。
      真正的报错会被无限增长的历史日志淹没，长期还会撑爆磁盘。
      只保留一代是为了简单——需要长期归档请接 logrotate / journald。
    """
    try:
        if os.path.exists(logpath) and os.path.getsize(logpath) > max_bytes:
            backup = logpath + ".1"
            if os.path.exists(backup):
                os.remove(backup)
            os.replace(logpath, backup)
    except OSError:
        pass          # 轮转失败不能阻塞启动，宁可继续往旧文件里写


def _spawn(args, logname="watchdog.log"):
    """以完全脱离控制台/Job 的方式启动一个子进程（无黑框、不随父进程消亡）。

    CREATE_BREAKAWAY_FROM_JOB 在某些宿主下会返回 ERROR_ACCESS_DENIED，
    这里按「标志组合」逐级重试：只要能成功启动就行，脱离程度越高越好。
    """
    os.makedirs(LOG_DIR, exist_ok=True)
    _rotate_log(os.path.join(LOG_DIR, logname))
    last_err = None
    combos = _flag_combos()
    for i, flags in enumerate(combos):
        try:
            logf = open(os.path.join(LOG_DIR, logname), "ab", buffering=0)
        except OSError:
            logf = subprocess.DEVNULL
        try:
            return subprocess.Popen(
                [PYTHONW] + list(args),
                cwd=ROOT,
                stdout=logf,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                close_fds=(os.name != "nt"),
                creationflags=flags,
            )
        except OSError as e:
            last_err = e
            logging.warning("启动子进程失败(flags=0x%08X): %s，尝试降级", flags, e)
    raise last_err if last_err else OSError("无法启动子进程")


def spawn_backend():
    """分离启动 server.py：脱离本进程，即使守护被关也不会带走后端。"""
    return _spawn([os.path.join(ROOT, "server.py")], logname="server.log")


def daemonize():
    """第 1 层。父进程拉起脱离的 worker 后立刻退出，自身不持锁、不进循环。

    注意：**不要**在父进程里调用 acquire_lock()，否则父子会互抢锁。
    锁只由 worker 持有。
    """
    worker = _spawn([os.path.abspath(__file__), "--ensure"], logname="watchdog.log")
    logging.info("已派生脱离式守护 worker pid=%s，本进程退出", worker.pid)
    return 0


def acquire_lock():
    if _pid_alive_in_lock():
        return False
    try:
        with open(LOCK, "w") as fh:
            fh.write(str(os.getpid()))
        return True
    except OSError as e:
        logging.error("无法写锁文件 %s: %s", LOCK, e)
        return False


def release_lock():
    try:
        os.remove(LOCK)
    except OSError:
        pass


def _run_out(cmd):
    
    try:
        r = subprocess.run(
            cmd, capture_output=True,
            encoding="utf-8", errors="replace", timeout=20,
        )
        return r.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _pid_alive_in_lock():
    """锁文件里的 PID 是否还活着。读不出/空 ⇒ 视为有实例（保守）。"""
    try:
        with open(LOCK) as f:
            raw = (f.read() or "").strip()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not raw:
        return True
    try:
        pid = int(raw)
    except ValueError:
        return True
    if pid <= 0:
        return True
    if pid == os.getpid():
        return False
    if os.name == "nt":
        out = _run_out(["tasklist", "/FI", "PID eq %d" % pid])
        if str(pid) not in out:
            return False
        # ★ PID 重用防线：锁里记的必须是 python 进程。
        #   早先只判断「PID 活着」，别的进程重用了这个 PID 会让守护
        #   永远认为「已有实例」而拒绝启动（自愈机制整体失效）。
        return "python" in out.lower()
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def is_backend_running():
    """5000 上是否已是健康的本项目后端（含别人的实例）。"""
    return backend_healthy()


def ensure_backend():
    """确保后端在跑。返回状态字符串供日志用。"""
    if is_backend_running():
        return "already-healthy"
    if port_alive():
        # 端口有人占但不是本项目后端 → 不抢，也不重启，交日志说明
        return "port-taken-by-other"
    logging.warning("后端未运行，正在拉起 server.py ...")
    try:
        spawn_backend()
    except Exception as e:
        logging.error("拉起失败: %s", e)
        return "spawn-failed:%s" % e
    for _ in range(20):          # 最多等 ~20s
        time.sleep(1.0)
        if is_backend_running():
            logging.info("后端已就绪 http://%s:%d", HOST, PORT)
            return "started"
    logging.error("拉起后 20 秒仍未就绪，请看 logs/server.log")
    return "started-but-unhealthy"


def stop_all():
    stopped = []
    # 1) 先结束 worker（守护）自身，否则它会在下一轮把后端又拉起来
    for label, path in (("watchdog", LOCK),):
        try:
            with open(path) as f:
                pid = int((f.read() or "").strip())
        except Exception:
            continue
        if pid > 0 and pid != os.getpid():
            subprocess.run(["taskkill", "/F", "/PID", str(pid), "/T"],
                           capture_output=True)
            stopped.append("%s pid=%s" % (label, pid))
    release_lock()

    # 2) 再杀掉真正 LISTENING 在 5000 的后端进程
    if os.name == "nt":
        out = _run_out(["netstat", "-ano", "-p", "TCP"])
        pids = set()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(":%d" % PORT) and parts[3] == "LISTENING":
                pids.add(parts[4])
        for pid in pids:
            subprocess.run(["taskkill", "/F", "/PID", pid, "/T"],
                           capture_output=True)
            stopped.append("backend pid=%s" % pid)
    else:
        subprocess.run(["pkill", "-f", "server.py"], capture_output=True)
        stopped.append("backend")
    return stopped


TASK_LOGON = "SRXZ-Backend-AtLogon"
TASK_KEEPALIVE = "SRXZ-Backend-KeepAlive"

# ★★ 为什么不用「Windows 计划任务」：schtasks /Create 需要管理员权限，
#   且在部分受管环境里 schtasks.exe、reg.exe 会被安全策略拉黑。
#   改用「启动文件夹 + VBS + pythonw」：
#     - 启动文件夹是普通用户可写的，不需要管理员；
#     - VBS 由 wscript 独立拉起 pythonw.exe（无控制台），
#       **不由当前进程派生** ⇒ 不在父 Job 内 ⇒ 会话回收也带不走它。
#   启动项只保证「登录后守护在跑」；运行期的 6 秒自愈由 worker 自己负责。

STARTUP_DIR = os.path.join(
    os.environ.get("APPDATA", ""),
    "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
STARTUP_VBS = os.path.join(STARTUP_DIR, "SRXZ-Backend.vbs")


def _pythonw():
    """优先 pythonw.exe（无控制台）；找不到就退回当前解释器。"""
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(cand):
        return cand
    return exe


def _schtasks(*args):
    return _run_out(["schtasks"] + list(args))


def _install_startup_vbs():
    """在启动文件夹放一个 VBS，登录后自动拉起脱离式守护。返回 True/False。"""
    try:
        os.makedirs(STARTUP_DIR, exist_ok=True)
        pyw = _pythonw()
        script = os.path.abspath(__file__)
        body = (
            "' Auto-generated by SRXZ watchdog.py --install\r\n"
            "' Starts the detached backend guardian at logon (no console window).\r\n"
            "Set sh = CreateObject(\"WScript.Shell\")\r\n"
            "sh.Run \"\"\"%s\"\" \"\"%s\"\" --ensure\", 0, False\r\n"
        ) % (pyw, script)
        with open(STARTUP_VBS, "w", encoding="ascii", newline="") as f:
            f.write(body)
        return True
    except Exception as e:
        logging.error("写入启动项失败 %s: %s", STARTUP_VBS, e)
        return False


def _remove_startup_vbs():
    try:
        os.remove(STARTUP_VBS)
        return True
    except OSError:
        return False


def _task_installed(name):
    """计划任务是否真的注册上了。任何失败（未安装 / 被拦 / 无权限）都当作 False，
    不抛异常 —— 注册失败时的兜底路径是启动文件夹 VBS。"""
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", name],
                           capture_output=True, timeout=15)
        return r.returncode == 0
    except Exception:
        return False


def install_tasks():
    """安装开机自启。优先计划任务（若可用），否则退回启动文件夹 VBS。"""
    task_ok = True
    ensure = '"%s" "%s" --ensure' % (PYTHONW, os.path.abspath(__file__))
    try:
        _schtasks("/Create", "/TN", TASK_LOGON, "/TR", ensure,
                  "/SC", "ONLOGON", "/RL", "LIMITED", "/F")
        task_ok = task_ok and _task_installed(TASK_LOGON)
        _schtasks("/Create", "/TN", TASK_KEEPALIVE, "/TR", ensure,
                  "/SC", "MINUTE", "/MO", "5", "/RL", "LIMITED", "/F")
        task_ok = task_ok and _task_installed(TASK_KEEPALIVE)
    except Exception:
        task_ok = False

    if task_ok:
        logging.info("计划任务已就绪：%s / %s", TASK_LOGON, TASK_KEEPALIVE)
        _remove_startup_vbs()          # 两者只留一种，避免重复拉起
        return 0

    if _install_startup_vbs():
        logging.info("已写入启动项 %s（无需管理员权限）", STARTUP_VBS)
        return 0
    logging.error("开机自启安装失败（计划任务需管理员，启动项写入也失败）")
    return 1


def uninstall_tasks():
    for t in (TASK_LOGON, TASK_KEEPALIVE):
        subprocess.run(["schtasks", "/Delete", "/TN", t, "/F"],
                       capture_output=True)
    if _remove_startup_vbs():
        logging.info("已删除启动项 %s", STARTUP_VBS)
    logging.info("自启项清理完成")
    return 0


def _convert_to_hidden_if_console(args):
    """★★ 控制台启动 → 自动转为 pythonw 静默运行（2026-12-09）。

    真实事故：计划任务 KeepAlive 的 /TR 误用了 python.exe（带控制台），
    每 5 分钟弹一个黑窗，用户抱怨「一直跳出来」。
    本函数让**任何**用 python.exe 拉起的守护长跑模式在进入循环前
    先把自己转交给 pythonw（无窗口）再退出 —— 无论启动方是计划任务、
    bat 还是手动双击，都不再出现可见黑窗。

    只对「进入守护循环」的模式生效（--ensure / 无参数）；
    --status / --stop / --install / --uninstall 是快速命令，
    保持原地执行以便直接看到输出。
    """
    if os.name != "nt":
        return False
    exe = os.path.abspath(sys.executable or "")
    if os.path.basename(exe).lower() == "pythonw.exe":
        return False                      # 已经是静默解释器，无需转换
    pyw = _pythonw()
    if not os.path.exists(pyw):
        return False                      # 找不到 pythonw 就原地跑（不失败）
    flags = (CREATE_NO_WINDOW | DETACHED_PROCESS |
             CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB)
    for f in (flags, CREATE_NO_WINDOW | DETACHED_PROCESS, CREATE_NO_WINDOW):
        try:
            child = subprocess.Popen(
                [pyw, os.path.abspath(__file__), "--ensure"],
                cwd=ROOT, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=f, close_fds=False,
            )
            logging.info("检测到控制台启动，已转交 pythonw 静默守护 pid=%s，本进程退出",
                         child.pid)
            return True
        except OSError as e:
            logging.warning("转交 pythonw 失败(flags=0x%08X): %s，降级重试", f, e)
    return False


def worker_loop():
    """第 2 层。真正的守护循环：持锁，周期性保证后端存活。"""
    if not acquire_lock():
        logging.warning("已有守护实例在运行，本实例退出。")
        return 0

    logging.info("守护启动 pid=%d，探测端口 %d，每 %.0fs 一轮",
                 os.getpid(), PORT, INTERVAL)
    try:
        while True:
            result = ensure_backend()
            if result == "port-taken-by-other":
                logging.error("5000 端口被非本项目进程占用，未处理。"
                              "请关闭占用者或改 SRXZ_PORT。")
            elif result.startswith("spawn-failed"):
                logging.error(result)
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        logging.info("收到 Ctrl+C，守护退出（后端继续运行）")
    finally:
        release_lock()
    return 0


def status():
    alive = is_backend_running()
    lock = os.path.exists(LOCK)
    print("端口 %d: %s" % (PORT, "健康运行中" if alive else "无响应"))
    print("守护锁: %s" % ("已占用(守护在跑)" if lock else "无"))
    print("日志  : %s" % LOG_FILE)
    try:
        with open(LOCK) as f:
            print("守护pid: %s" % (f.read() or "").strip())
    except OSError:
        pass
    return 0 if alive else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--daemon", action="store_true",
                    help="派生脱离式守护后立刻退出（供 bat 使用）")
    ap.add_argument("--ensure", action="store_true",
                    help="加锁并进入守护循环（供计划任务调用）")
    ap.add_argument("--install", action="store_true",
                    help="注册计划任务（登录时 + 每5分钟兜底）")
    ap.add_argument("--uninstall", action="store_true", help="删除计划任务")
    ap.add_argument("--start", action="store_true", help="同 --daemon")
    ap.add_argument("--stop", action="store_true")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    _setup_logging()

    if args.status:
        return status()
    if args.stop:
        for s in stop_all():
            print("已停止:", s)
        return 0
    if args.uninstall:
        return uninstall_tasks()
    if args.install:
        rc = install_tasks()
        if rc == 0:
            print("开机自启已安装。")
        else:
            print("开机自启安装失败，不影响本次使用；"
                  "下次手动运行 start_server.bat 会重试。")
        return rc

    # --daemon / --start：派生脱离式 worker 后立刻退出（不持锁）
    if args.daemon or args.start:
        return daemonize()

    # --ensure 或无参数：进入守护循环
    # ★ 控制台 python 拉起的长跑模式先转交 pythonw 静默版，杜绝黑窗
    if _convert_to_hidden_if_console(args):
        return 0
    return worker_loop()


if __name__ == "__main__":
    sys.exit(main())