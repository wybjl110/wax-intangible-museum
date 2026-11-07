#!/usr/bin/env bash
# ============================================================
#  素染新章 · 阿里云一键部署脚本 (Ubuntu/Debian)
#  用法：sudo bash deploy_aliyun.sh
#  幂等：可重复执行，不会破坏已有数据
# ============================================================
set -euo pipefail

APP_DIR=/var/www/srxz
PY=python3

echo "=========================================="
echo " 素染新章 · 阿里云部署"
echo "=========================================="

# ---------- 1. 系统依赖 ----------
echo "[1/7] 安装系统依赖..."
$PY -m pip install --upgrade pip >/dev/null
apt-get update -qq
apt-get install -y -qq nginx python3-venv python3-pip >/dev/null

# ---------- 2. 虚拟环境 ----------
echo "[2/7] 准备 Python 虚拟环境..."
if [ ! -d "$APP_DIR/venv" ]; then
    $PY -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt" \
    -i https://pypi.tuna.tsinghua.edu.cn/simple || \
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

# ---------- 3. 目录与密钥 ----------
echo "[3/7] 检查密钥配置..."
if [ ! -f "$APP_DIR/.env" ]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
    echo "  [!] 已从模板生成 .env，请编辑填入真实密钥后重启服务"
    echo "      vi $APP_DIR/.env"
fi
chmod 600 "$APP_DIR/.env" 2>/dev/null || true

# ---------- 4. 后端 systemd ----------
echo "[4/7] 注册后端服务..."
cp "$APP_DIR/deploy/srxz-backend.service" /etc/systemd/system/srxz-backend.service
systemctl daemon-reload
systemctl enable srxz-backend >/dev/null 2>&1 || true
systemctl restart srxz-backend

# ---------- 5. Nginx ----------
echo "[5/7] 配置 Nginx..."
cp "$APP_DIR/deploy/nginx-srxz.conf" /etc/nginx/conf.d/srxz.conf
# 移除默认站点，避免抢占 80 端口
rm -f /etc/nginx/sites-enabled/default
nginx -t

# ---------- 6. 等待后端就绪 ----------
echo "[6/7] 等待后端就绪..."
ok=0
for i in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:5000/api/ai/health" >/dev/null 2>&1; then
        ok=1; break
    fi
    sleep 2
done
if [ "$ok" = "1" ]; then
    echo "  [OK] 后端已就绪"
else
    echo "  [!] 后端未就绪，查看日志：journalctl -u srxz-backend -n 50 --no-pager"
fi

# ---------- 7. 重载 Nginx ----------
echo "[7/7] 重载 Nginx..."
systemctl enable nginx >/dev/null 2>&1 || true
systemctl reload nginx || systemctl restart nginx

echo ""
echo "=========================================="
echo " 部署完成"
echo "=========================================="
echo "  本机访问：http://127.0.0.1/"
echo "  后端状态：systemctl status srxz-backend"
echo "  错误日志：journalctl -u srxz-backend -f"
echo ""
echo " 防火墙：ufw allow 80/tcp && ufw allow 443/tcp"
echo ""
