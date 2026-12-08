@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [错误] 未检测到 Python，请先从 https://www.python.org/downloads/ 安装 Python 3.10+ 并勾选 "Add Python to PATH"
    pause
    exit /b 1
)

if not exist ".venv" (
    echo [首次运行] 正在创建独立虚拟环境 .venv ...
    python -m venv .venv
)

call .venv\Scripts\activate.bat
python -c "import starlette, uvicorn, httpx, multipart, PIL" >nul 2>nul
if %errorlevel% neq 0 (
    echo [首次运行] 正在安装依赖包，请稍候...
    pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
)

echo.
echo ==========================================================
echo  小红书隐晦文案与防封图片工作台启动中...
echo  请在浏览器打开: http://127.0.0.1:8765
echo ==========================================================
start "" "http://127.0.0.1:8765"
python app.py
pause
