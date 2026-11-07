#!/usr/bin/env bash
# ============================================================
#素染新章 · 阿里云 Linux3 + 宝塔 一键部署
#  APP_DIR = /www/wwwroot/123.57.162.188  (宝塔站点根)
#  Python 3.11 /systemd / Nginx 1.28
#  幂等：可重复执行
# ============================================================
set -uo pipefail

APP_DIR=/www/wwwroot/123.57.162.188
VENV="$APP_DIR/venv"
LOG_DIR="$APP_DIR/logs"
SERVICE=/etc/systemd/system/srxz-backend.service
VHOST=/www/server/panel/vhost/nginx/123.57.162.188.conf
MIRROR="https://pypi.tuna.tsinghua.edu.cn/simple"

echo "=========================================="
echo " 素染新章 · 部署"
echo "=========================================="

# ---------- 1. Python 3.11 ----------
echo "[1/6] 准备 Python 3.11..."
BASE_PY=""
for c in /usr/bin/python3.11 /usr/bin/python3.10 /usr/bin/python3.9; do
    [ -x "$c" ] && BASE_PY="$c" && break
done
if [ -z "$BASE_PY" ]; then
    echo "  dnf install -y python3.11 python3.11-pip python3.11-devel"
    dnf install -y python3.11 python3.11-pip python3.11-devel gcc >/dev/null 2>&1
    BASE_PY=/usr/bin/python3.11
fi
echo "  使用: $BASE_PY ($($BASE_PY -V 2>&1))"

if [ ! -x "$VENV/bin/python" ]; then
    rm -rf "$VENV"
    $BASE_PY -m venv "$VENV" || $BASE_PY -m venv --without-pip "$VENV"
fi
[ -x "$VENV/bin/pip" ] || $VENV/bin/python -m ensurepip --upgrade >/dev/null 2>&1

# ---------- 2. 依赖 ----------
echo "[2/6] 安装 Python 依赖..."
"$VENV/bin/pip" install -q --upgrade pip >/dev/null 2>&1
"$VENV/bin/pip" install -r "$APP_DIR/requirements.txt" -i "$MIRROR" \
    || "$VENV/bin/pip" install -r "$APP_DIR/requirements.txt"
echo "  OK"

# ---------- 3. 密钥 ----------
echo "[3/6] 密钥配置..."
mkdir -p "$LOG_DIR"
if [ ! -f "$APP_DIR/.env" ] && [ -f "$APP_DIR/.env.example" ]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
fi
if [ -f "$APP_DIR/.env" ]; then
    chmod 600 "$APP_DIR/.env"
    if grep -q '^ARK_API_KEY=.+' "$APP_DIR/.env" 2>/dev/null; then
        echo "  ARK_API_KEY已配置"
    else
        echo "  [待填] ARK_API_KEY 尚未配置（AI 生图不可用，其余功能正常）"
    fi
fi

# ---------- 4. systemd ----------
echo "[4/6] 注册后端守护服务..."
cat > "$SERVICE" <<UNIT
[Unit]
Description=SRXZ Backend (Flask)
After=network.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
Environment="PATH=$VENV/bin:/usr/local/bin:/usr/bin:/bin"
# ★ INDEX_STYLE=deploy —— 服务器伺服根目录的 index.html（静态资源带
#   frontend/public/pages/ 前缀，由 nginx 从 web root 伺服）。
#   纹样数据由后端从数据库注入，首页必须走后端。见 server._pick_index_file()。
Environment="INDEX_STYLE=deploy"
EnvironmentFile=-$APP_DIR/.env
ExecStart=$VENV/bin/python $APP_DIR/server.py
Restart=always
RestartSec=5
StandardOutput=append:$LOG_DIR/server.out
StandardError=append:$LOG_DIR/server.err

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable srxz-backend >/dev/null 2>&1
systemctl restart srxz-backend
sleep 1
echo "  systemctl: $(systemctl is-active srxz-backend)"

# ---------- 5. 等待就绪 ----------
echo "[5/6] 等待后端就绪..."
OK=0
for i in $(seq 1 40); do
    if curl -fsS -m 5 "http://127.0.0.1:5000/api/ai/health" >/dev/null 2>&1; then
        OK=1; break
    fi
    sleep 2
done
if [ "$OK" = "1" ]; then
    echo "  [OK] /api/ai/health 已就绪"
else
    echo "  [FAIL] 后端未就绪"
    tail -20 "$LOG_DIR/server.err" 2>/dev/null
fi

# ---------- 6. Nginx ----------
echo "[6/6] 配置 Nginx..."
if [ -f "$VHOST" ]; then
    cp "$VHOST" "$VHOST.bak.$(date +%s)"
    # 在最后一个 }; 之前注入 SRXZ 配置
    python3 - "$VHOST" <<'PYEOF' || echo "  [警告] nginx 注入失败，请手动配置"
import sys, re
p = sys.argv[1]
s = open(p, encoding="utf-8").read()
BLOCK = """
# ===== SRXZ 素染新章 =====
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
location @srxz_asset {
    root /www/wwwroot/123.57.162.188;
    rewrite ^/((?:database|chroma_knowledge)/.*)$ /frontend/public/$1 last;
    rewrite ^/(.*)$ /frontend/public/pages/$1 last;
}
location ~* \\.(jpg|jpeg|png|gif|webp|svg|ico|css|js|mjs|mp4|webm|woff2?|ttf|eot|pdf)$ {
    root /www/wwwroot/123.57.162.188;
    try_files $uri @srxz_asset;
    expires 7d;
}
# ===== /SRXZ 素染新章 =====
"""
if "SRXZ 素染新章" in s:
    print("already injected"); sys.exit(0)
i = s.rfind("}")
if i < 0:
    sys.exit(1)
s = s[:i] + BLOCK + s[i:]
open(p, "w", encoding="utf-8").write(s)
print("injected")
PYEOF
    /www/server/nginx/sbin/nginx -t 2>&1 | tail -2
    /www/server/nginx/sbin/nginx -s reload 2>&1 || systemctl reload nginx 2>&1
    echo "  Nginx 已重载"
fi

# ---------- 7. 权限 ----------
chown -R www:www "$APP_DIR" 2>/dev/null
chmod -R a+rX "$APP_DIR" 2>/dev/null
echo ""
echo "=========================================="
echo " 部署完成"
echo "=========================================="
echo " 站点   : http://123.57.162.188/"
echo " 后端   : http://127.0.0.1:5000/api/ai/health"
echo " 日志   : tail -f $LOG_DIR/server.err"
echo " 重启   : systemctl restart srxz-backend"
echo "=========================================="