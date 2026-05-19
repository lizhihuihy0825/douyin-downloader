@echo off
echo ========================================
echo   抖音视频下载器 - 打包脚本
echo ========================================
echo.

echo [1/3] 安装 PyInstaller...
pip install pyinstaller -q
if errorlevel 1 (
    echo PyInstaller 安装失败！
    pause
    exit /b 1
)

echo [2/3] 开始打包...
pyinstaller --onefile --windowed ^
    --name "抖音视频下载器" ^
    --collect-all playwright ^
    --hidden-import playwright ^
    --hidden-import playwright.sync_api ^
    --hidden-import playwright._impl ^
    douyin_downloader.py

if errorlevel 1 (
    echo 打包失败！
    pause
    exit /b 1
)

echo [3/3] 打包完成！
echo.
echo 生成的文件: dist\抖音视频下载器.exe
echo.
pause
