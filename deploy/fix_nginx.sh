#!/usr/bin/env bash
# 修正 SRXZ nginx 路由：消除 @srxz_asset 的 rewrite 死循环
set -euo pipefail

VHOST=/www/server/panel/vhost/nginx/123.57.162.188.conf
ROOT=/www/wwwroot/123.57.162.188
export SRXZ_ROOT="$ROOT"

python3 - "$VHOST" <<'PYEOF'
import sys, re, os

p = sys.argv[1]
ROOT = os.environ["SRXZ_ROOT"]
s = open(p, encoding="utf-8").read()

# 1. 删掉之前注入的整块（从起始标记到结束标记）
start = s.find("# ===== SRXZ 素染新章 =====")
end = s.find("# ===== /SRXZ 素染新章 =====")
if start != -1 and end != -1:
    s = s[:start] + s[end + len("# ===== /SRXZ 素染新章 ====="):]
    print("removed old block")

# 2. 去掉会把静态 404 吞掉的 error_page（改由本项目自己返回 404）
s = s.replace("    error_page 404 /404.html;\n", "    error_page 404 = @srxz_404;\n")

BLOCK = """# ===== SRXZ 素染新章 =====
location /api/ {
    proxy_pass http://127.0.0.1:5000;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_read_timeout 600s;
    proxy_send_timeout 600s;
    proxy_buffering off;
    proxy_request_buffering off;
}

# 素材库/ 知识库实际位于 frontend/public/ 下，用 alias 做精确映射，
# 不做 rewrite，避免命名 location 里的 last 造成重定向死循环。
location ^~ /database/ {
    alias __ROOT__/frontend/public/database/;
    autoindex off;
    expires 7d;
}
location ^~ /chroma_knowledge/ {
    alias __ROOT__/frontend/public/chroma_knowledge/;
    autoindex off;
    expires 7d;
}

# 首页放在站点根（部署版），静态资源带 frontend/public/pages/ 前缀
location = / {
    index index.html;
    try_files /index.html =404;
}
location = /index.html {
    root __ROOT__;
}

location @srxz_404 {
    default_type application/json;
    return 404 '{"error":"not found","service":"srxz"}';
}
# ===== /SRXZ 素染新章 =====
""".replace("__ROOT__", ROOT)

i = s.rfind("}")
s = s[:i] + BLOCK + s[i:]
open(p, "w", encoding="utf-8").write(s)
print("injected new block")
PYEOF

/www/server/nginx/sbin/nginx -t 2>&1 | tail -2
/www/server/nginx/sbin/nginx -s reload 2>&1 || systemctl reload nginx 2>&1
echo "RELOADED"