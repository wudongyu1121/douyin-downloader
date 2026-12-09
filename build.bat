@echo off
REM 抖音批量下载工具 - 打包脚本（生成单文件 exe）
REM 需要先安装依赖：pip install -r requirements.txt pyinstaller
chcp 65001 >nul
cd /d %~dp0

echo [1/3] 检查依赖...
pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo 未安装 pyinstaller，正在安装...
    pip install pyinstaller
)
pip show PySide6 >nul 2>&1
if errorlevel 1 (
    echo 未安装 PySide6，正在安装...
    pip install -r requirements.txt
)

echo [2/3] 清理旧构建（只删旧 exe，保留 dist 内的 cookie/webprofile）...
if exist build rmdir /s /q build
if exist dist\DouyinDownloader.exe del /q dist\DouyinDownloader.exe

echo [3/3] 开始打包...
pyinstaller --noconfirm --clean ^
    --name DouyinDownloader ^
    --windowed ^
    --onefile ^
    --icon assets\app.ico ^
    --add-data "assets\app.ico;assets" ^
    --add-data "assets\icons;assets\icons" ^
    main.py

if exist dist\DouyinDownloader.exe (
    echo.
    echo 打包完成: dist\DouyinDownloader.exe
) else (
    echo.
    echo 打包失败，请查看上方错误信息
)
pause
