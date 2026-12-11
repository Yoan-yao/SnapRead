@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo [1/2] 正在创建独立虚拟环境 .venv ...
python -m venv .venv
if errorlevel 1 (
    echo 错误：未检测到 Python 3.10+，请先从 https://www.python.org/ 安装 Python 并勾选 Add to PATH。
    pause
    exit /b 1
)

echo [2/2] 正在安装依赖包（全部隔离在 .venv 内）...
".venv\Scripts\python.exe" -m pip install --no-cache-dir -r requirements.txt
if errorlevel 1 (
    echo 依赖安装失败，请检查网络连接后重试。
    pause
    exit /b 1
)

echo.
echo 安装完成！请双击 start.bat 启动 SnapRead。
pause
