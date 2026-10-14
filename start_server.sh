#!/usr/bin/env bash
# ============================================
# 素染新章 · 跨平台启动脚本（macOS / Linux）
# Windows 用户请双击 start_server.bat
# ============================================
set -euo pipefail

cd "$(dirname "$0")"

# 自动寻找可用的 Python 解释器
PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1; then
    if "$c" -c "import flask" >/dev/null 2>&1; then
      PY="$c"; break
    fi
    [ -z "$PY" ] && PY="$c"
  fi
done

if [ -z "$PY" ]; then
  echo "❌ 未找到 Python，请先安装 Python 3.9+"
  exit 1
fi

# 缺少依赖时自动安装
if ! "$PY" -c "import flask, requests, openai, dotenv" >/dev/null 2>&1; then
  echo "📦 正在安装依赖..."
  "$PY" -m pip install -r requirements.txt
fi

# 缺少 .env 时从模板复制
if [ ! -f .env ]; then
  echo "⚠️未找到 .env，正在从模板创建..."
  cp .env.example .env
  echo "   请编辑 .env 填入 API Key 后重新运行本脚本"
  exit 1
fi

PORT="$("$PY" -c "import os;from dotenv import load_dotenv;load_dotenv();print(os.getenv('PORT','5000'))" 2>/dev/null || echo 5000)"

echo ""
echo "  素染新章 · 民族纹样数字基因库"
echo "  ----------------------------------------"
echo "  本地地址: http://127.0.0.1:${PORT}"
echo "  停止服务: Ctrl + C"
echo ""

# 启动后自动打开浏览器（桌面环境才尝试）
if command -v open >/dev/null 2>&1; then
  ( sleep 3 && open "http://127.0.0.1:${PORT}" ) &
elif command -v xdg-open >/dev/null 2>&1; then
  ( sleep 3 && xdg-open "http://127.0.0.1:${PORT}" ) &
fi

exec "$PY" server.py
