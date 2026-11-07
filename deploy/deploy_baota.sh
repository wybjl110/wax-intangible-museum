#!/usr/bin/env bash
# ============================================================
#  素染新章 · 宝塔面板环境部署脚本
#  前提：宝塔已安装 Nginx + Python项目管理器（或已装 python3）
#  用法：bash deploy_baota.sh
#  幂等：可重复执行
# ============================================================
set -euo pipefail

APP_DIR=/www/wwwroot/srxz
VENV="$APP_DIR/venv"
BT_PY=/www/server/panel/pyenv/bin/python3
SYS_PY=$(command -v python3 || echo /usr/bin/python3)

echo "=========================================="
echo " 素染新章 · 宝塔部署"
echo "=========================================="

# ---------- 1. Python 环境 ----------
echo "[1/6] 准备 Python 环境..."
# 宝塔自带 pyenv 优先（版本可控），否则用系统 python3
if [ -x "$BT_PY" ]; then
    BASE_PY="$BT_PY"
    echo "  使用宝塔 Python: $BT_PY"
elif [ -x "$SYS_PY" ]; then
    BASE_PY="$SYS_PY"
    echo "  使用系统 Python: $SYS_PY"
else
    echo "  [错误] 没找到 python3。宝塔面板 → 软件商店 → 安装 Python3.10+"
    exit 1
fi

if [ ! -d "$VENV" ]; then
    $BASE_PY -m venv "$VENV" 2>/dev/null || {
        echo "  [提示] venv 创建失败，改用 --without-pip + 手动装 pip"
        $BASE_PY -m venv --without-pip "$VENV"
        $VENV/bin/python -m ensurepip --upgrade 2>/dev/null || true
    }
fi
"$VENV/bin/pip" install -q --upgrade pip 2>/dev/null || true

echo "[2/6] 安装 Python 依赖（首次约 2-5 分钟）..."
"$VENV/bin/pip" install -q -r "$APP_DIR/requirements.txt" \
    -i https://pypi.tuna.tsinghua.edu.cn/simple 2>/dev/null || \
"$VENV/bin/pip" install -q -r "$APP_DIR/requirements.txt"

# ---------- 3. 密钥 ----------
echo "[3/6] 检查密钥..."
if [ ! -f "$APP_DIR/.env" ]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
    echo "  [!] 已生成 .env 模板，需要填入真实密钥：vi $APP_DIR/.env"
fi
chmod 600 "$APP_DIR/.env" 2>/dev/null || true

# ---------- 4. 后端进程 ----------
echo "[4/6] 配置后端守护..."
# 宝塔自带 systemd 或用 supervisor；这里优先用 systemd，不行再回落
if command -v systemctl >/dev/null 2>&1 && [ -d /etc/systemd/system ]; then
    sed "s#/var/www/srxz#$APP_DIR#g; s#\$APP_DIR/venv#$VENV#g" \
        "$APP_DIR/deploy/srxz-backend.service" > /etc/systemd/system/srxz-backend.service
    systemctl daemon-reload
    systemctl enable srxz-backend >/dev/null 2>&1 || true
    systemctl restart srxz-backend
    echo "  已注册 systemd 服务: srxz-backend"
else
    echo "  [提示] 无 systemd，改用 nohup 常驻"
    pkill -f "$APP_DIR/server.py" 2>/dev/null || true
    sleep 1
    cd "$APP_DIR" && nohup "$VENV/bin/python" server.py > logs/server.out 2>&1 &
    echo "  已用 nohup 启动"
fi

# ---------- 5. 等待就绪 ----------
echo "[5/6] 等待后端就绪..."
for i in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:5000/api/ai/health" >/dev/null 2>&1; then
        echo "  [OK] 后端已就绪"
        break
    fi
    sleep 2
    [ "$i" = "30" ] && echo "  [!] 后端未就绪，请看 journalctl -u srxz-backend -n 50"
done

# ---------- 6. Nginx ----------
echo "[6/6] 安装 Nginx 站点配置..."
BT_VHOST=/www/server/panel/vhost/nginx
if [ -d "$BT_VHOST" ]; then
    cp "$APP_DIR/deploy/nginx-srxz-baota.conf" "$BT_VHOST/srxz.conf"
    echo "  已写入 $BT_VHOST/srxz.conf"
    echo "  请在宝塔面板 → 网站 → 添加站点（域名填你的域名，根目录 $APP_DIR），"
    echo "  然后在站点'配置文件'里合并本配置，或直接在面板里配置反向代理到 127.0.0.1:5000"
else
    echo "  [!] 未找到宝塔 vhost 目录，请手动把 deploy/nginx-srxz-baota.conf"
    echo "     粘贴到 宝塔 → 网站 → 你的站点 → 配置文件"
fi

echo ""
echo "=========================================="
echo " 部署完成 · 剩余手动步骤"
echo "=========================================="
echo " 1) 宝塔 → 网站 → 添加站点"
echo "    域名   ：你的域名或公网 IP"
echo "    根目录 ：$APP_DIR"
echo "    PHP    ：纯静态"
echo ""
echo " 2) 站点 → 配置文件，把下面这段加进去（或直接用 deploy/nginx-srxz-baota.conf）："
echo "    location /api/ {"
echo "        proxy_pass http://127.0.0.1:5000;"
echo "        proxy_read_timeout 600s; proxy_send_timeout 600s;"
echo "        proxy_set_header Host \$host;"
echo "        proxy_set_header X-Real-IP \$remote_addr;"
echo "    }"
echo ""
echo " 3) 填密钥：vi $APP_DIR/.env  （ARK_API_KEY / DEEPSEEK_API_KEY）"
echo "    然后：systemctl restart srxz-backend"
echo ""
echo " 4) 验证：curl -I http://127.0.0.1/   应返回 200"
echo "=========================================="
