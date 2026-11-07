# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from server import app, recommended_channel_timeout  # noqa: E402

# 供 WSGI 服务器导入
application = app

_CHANNEL_TIMEOUT = int(os.getenv("CHANNEL_TIMEOUT", "0") or 0) or recommended_channel_timeout()

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))

    # 优先使用 waitress（纯 Python、跨平台、Windows 上比 gunicow 稳）
    try:
        from waitress import serve
        print(f"[生产模式] waitress 启动于 0.0.0.0:{port}"
              f"（8 线程，channel_timeout={_CHANNEL_TIMEOUT}s）")
        serve(app, host="0.0.0.0", port=port, threads=8,
              max_request_body_size=8 * 1024 * 1024 + 64 * 1024,
              channel_timeout=_CHANNEL_TIMEOUT)
    except ImportError:
        print("未安装 waitress，退回 Flask 开发服务器")
        print("  生产部署请先执行： pip install waitress")
        print("  或使用 gunicorn -w 4 -b 0.0.0.0:%d wsgi:app" % port)
        app.run(host="0.0.0.0", port=port, threaded=True, debug=False)