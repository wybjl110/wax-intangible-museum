#!/usr/bin/env bash
# ============================================================
# 素染新章 · 站点配置优化（宝塔站点的 nginx 层）
# 幂等：可重复执行
# ============================================================
set -uo pipefail

VHOST=/www/server/panel/vhost/nginx/123.57.162.188.conf
ROOT=/www/wwwroot/123.57.162.188
NGINX=/www/server/nginx/sbin/nginx
LOGDIR=/www/wwwlogs

echo "=========================================="
echo " SRXZ 站点配置优化"
echo "=========================================="

cp "$VHOST" "$VHOST.bak.$(date +%s)" 2>/dev/null

python3 - "$VHOST" "$ROOT" <<'PYEOF'
import sys, os, re
v, ROOT = sys.argv[1], sys.argv[2]
s = open(v, encoding="utf-8").read()

# ---------- 1. server_name 补齐域名 ----------
m = re.search(r"server_name([^;]+);", s)
if m:
    names = m.group(1).split()
    for d in ("www.suranova.com", "suranova.com"):
        if d not in names:
            names.append(d)
    s = s[:m.start()] + "server_name " + " ".join(names) + ";" + s[m.end():]
    print("server_name:", " ".join(names))

# ---------- 2. 移除 PHP（本项目纯 Flask + 静态，PHP 是攻击面） ----------
s = re.sub(r"[ \t]*include enable-php-\d+\.conf;\n", "", s)

# ---------- 3. 移除宝塔 rewrite 引用（本项目不用伪静态） ----------
s = re.sub(r"[ \t]*include /www/server/panel/vhost/rewrite/[^;]+;\n", "", s)

# ---------- 4. 强化敏感文件屏蔽 ----------
OLD_DENY = re.search(r"    location ~ \^\(\\\.user\.ini.*?\n    \}\n", s, re.S)
DENY = """    # 敏感文件一律拒绝（覆盖 .env / .git / venv / 日志等）
    location ~* ^/(\\.git|\\.env|\\.svn|\\.user\\.ini|\\.htaccess|venv|__pycache__|logs|\\.workbuddy) {
        deny all;
        return 404;
    }
    location ~* \\.(py|pyc|sqlite|sqlite3|db|log|sh|bat|md5|map)$ {
        deny all;
        return 404;
    }
"""
if OLD_DENY:
    s = s[:OLD_DENY.start()] + DENY + s[OLD_DENY.end():]
elif "敏感文件一律拒绝" not in s:
    i = s.rfind("}")
    s = s[:i] + DENY + s[i:]
    print("deny block added")

# ---------- 5. 替换 SRXZ 块为增强版 ----------
start = s.find("# ===== SRXZ 素染新章 =====")
end = s.find("# ===== /SRXZ 素染新章 =====")
if start != -1 and end != -1:
    s = s[:start] + s[end + len("# ===== /SRXZ 素染新章 ====="):]

BLOCK = """# ===== SRXZ 素染新章 =====
# HTTP -> HTTPS（证书就绪后自动放开，见部署说明）
# return 301 https://$host$request_uri;

client_max_body_size 60m;

# gzip 压缩：文本类收益大，图片/视频已压缩不重复压
gzip on;
gzip_vary on;
gzip_min_length 1024;
gzip_comp_level 5;
gzip_types text/plain text/css application/json application/javascript
           application/xml text/xml image/svg+xml font/ttf font/otf;

# ---- API 反向代理 ----
location /api/ {
    proxy_pass http://127.0.0.1:5000;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    # 生图/3D 刻板耗时长，超时必须放宽
    proxy_read_timeout 600s;
    proxy_send_timeout 600s;
    proxy_connect_timeout 30s;
    proxy_buffering off;
    proxy_request_buffering off;
}

# ---- 素材库/知识库：实际位于 frontend/public/ 下 ----
location ^~ /database/ {
    alias __ROOT__/frontend/public/database/;
    autoindex off;
    expires 7d;
    add_header Cache-Control "public";
}
location ^~ /chroma_knowledge/ {
    alias __ROOT__/frontend/public/chroma_knowledge/;
    autoindex off;
    expires 7d;
    add_header Cache-Control "public";
}

# ---- 首页（部署版index.html 放在站点根）----
location = / {
    index index.html;
    try_files /index.html =404;
}
location = /index.html {
    root __ROOT__;
    add_header Cache-Control "no-cache";
}

# ---- 静态资源长缓存（文件名不带 hash，用协商缓存更稳）----
location ~* ^/frontend/public/pages/(js|css|resource|ai-img|pattern-img|jpg)/ {
    root __ROOT__;
    expires 30d;
    add_header Cache-Control "public";
    access_log off;
    log_not_found off;
}

location @srxz_404 {
    default_type application/json;
    add_header Cache-Control "no-store";
    return 404 '{"error":"not found","service":"srxz"}';
}
# ===== /SRXZ 素染新章 =====
""".replace("__ROOT__", ROOT)

i = s.rfind("}")
s = s[:i] + BLOCK + s[i:]
open(v, "w", encoding="utf-8").write(s)
print("block upgraded")
PYEOF

# ---------- 校验并重载 ----------
if $NGINX -t 2>&1 | tail -2; then
    $NGINX -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null
    echo "  nginx 已重载"
else
    echo "  [ERROR] 配置语法错误，已自动回滚"
    ls -t "$VHOST".bak.* | head -1 | xargs -I{} cp {} "$VHOST"
    $NGINX -s reload 2>/dev/null
    exit 1
fi

# ---------- 日志轮转（防止磁盘被撑满） ----------
cat > /etc/logrotate.d/srxz-nginx <<'ROTATE'
/www/wwwlogs/123.57.162.188*.log {
    daily
    rotate 14
    missingok
    notifempty
    compress
    delaycompress
    sharedscripts
    postrotate
        [ -f /www/server/nginx/sbin/nginx ] && /www/server/nginx/sbin/nginx -s reopen
    endscript
}
ROTATE
echo "  日志轮转已配置（保留 14 天）"

echo ""
echo "=========================================="
echo " 完成"
echo "=========================================="