# -*- coding: utf-8 -*-
"""
wsgi.py —— 生产环境 WSGI 入口

Flask 内置开发服务器不适合多人并发生产使用，原因：
  · 单进程（虽有 threaded，但仍不抗高并发）
  · 无进程守护，崩溃即服务中断
  · 无请求队列上限，易被慢请求占满

部署时改用 WSGI 服务器 + 多进程。

用法
  本机：      python wsgi.py
  生产(推荐)： waitress-serve --port=5000 --threads=8 wsgi:app
  Linux：     gunicorn -w 4 -b 0.0.0.0:5000 wsgi:app
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from server import app  # noqa: E402

# 供 WSGI 服务器导入
application = app

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))

    # 优先使用 waitress（纯 Python、跨平台、Windows 上比 gunicow 稳）
    try:
        from waitress import serve
        print(f"[生产模式] waitress 启动于 0.0.0.0:{port}（8 线程）")
        serve(app, host="0.0.0.0", port=port, threads=8,
              max_request_body_size=8 * 1024 * 1024 + 64 * 1024,
              channel_timeout=120)
    except ImportError:
        print("未安装 waitress，退回 Flask 开发服务器")
        print("  生产部署请先执行： pip install waitress")
        print("  或使用 gunicorn -w 4 -b 0.0.0.0:%d wsgi:app" % port)
        app.run(host="0.0.0.0", port=port, threaded=True, debug=False)