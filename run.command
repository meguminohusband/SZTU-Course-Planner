#!/bin/bash
# 选课助手一键启动脚本（macOS 双击运行）
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

fail() {
  echo ""
  echo "❌ $1"
  echo "按回车键关闭窗口…"
  read -r _
  exit 1
}

if ! command -v python3 >/dev/null 2>&1; then
  fail "未找到 Python 3，请先安装 Python 3 后重试。"
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "首次启动：正在创建虚拟环境…"
  python3 -m venv .venv || fail "创建虚拟环境失败，请检查 Python 3 安装是否完整。"
fi

PY=".venv/bin/python"
if ! "$PY" -c "import flask, requests, Crypto" >/dev/null 2>&1; then
  echo "首次启动：正在安装依赖（需要联网，仅此一次）…"
  "$PY" -m pip install --disable-pip-version-check -r requirements.txt || fail "依赖安装失败，请检查网络后重试。"
fi

export AUTO_PORT="${AUTO_PORT:-1}"
export OPEN_BROWSER="${OPEN_BROWSER:-1}"
echo "正在启动选课助手，浏览器会自动打开…"
echo "关闭服务：在本窗口按 Ctrl+C，或直接关闭窗口。"
echo ""
"$PY" app.py
STATUS=$?
if [ $STATUS -ne 0 ]; then
  fail "程序异常退出（退出码 $STATUS）。"
fi
