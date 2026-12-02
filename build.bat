@echo off
chcp 65001 >nul
setlocal

echo ========================================
echo   抖音视频下载器 - 打包脚本
echo ========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo 找不到 python，请先安装 Python 并加入 PATH
    pause
    exit /b 1
)

echo [1/3] 安装依赖与 PyInstaller...
python -m pip install -r requirements.txt -q
python -m pip install --upgrade pyinstaller -q
if errorlevel 1 (
    echo 依赖安装失败！
    pause
    exit /b 1
)

echo [2/3] 开始打包...
python -m PyInstaller --onefile --windowed --clean --noconfirm ^
    --name "抖音视频下载器" ^
    --collect-all playwright ^
    --hidden-import playwright ^
    --hidden-import playwright.sync_api ^
    --hidden-import playwright._impl ^
    --hidden-import PIL._tkinter_finder ^
    douyin_downloader.py

if errorlevel 1 (
    echo 打包失败！
    pause
    exit /b 1
)

echo [3/3] 打包完成！
echo.
echo 生成的文件: dist\抖音视频下载器.exe
echo 注意：exe 已在 .gitignore 中，发布请走 GitHub Releases。
echo.
pause
endlocal
