@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY_CMD="
where py >nul 2>nul && set "PY_CMD=py -3"
if not defined PY_CMD (
  where python >nul 2>nul && set "PY_CMD=python"
)
if not defined PY_CMD (
  echo 未找到 Python 3，请先安装 Python 3 并勾选 Add Python to PATH。
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo 首次启动：正在创建虚拟环境…
  %PY_CMD% -m venv .venv
  if errorlevel 1 (
    echo 创建虚拟环境失败。
    pause
    exit /b 1
  )
)

set "VPY=.venv\Scripts\python.exe"
"%VPY%" -c "import flask, requests, Crypto" >nul 2>nul
if errorlevel 1 (
  echo 首次启动：正在安装依赖（需要联网，仅此一次）…
  "%VPY%" -m pip install --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (
    echo 依赖安装失败，请检查网络后重试。
    pause
    exit /b 1
  )
)

if not defined AUTO_PORT set "AUTO_PORT=1"
if not defined OPEN_BROWSER set "OPEN_BROWSER=1"
echo 正在启动选课助手，浏览器会自动打开…
echo 关闭服务：在本窗口按 Ctrl+C，或直接关闭窗口。
echo.
"%VPY%" app.py
if errorlevel 1 (
  echo 程序异常退出。
  pause
)
endlocal
