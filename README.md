# 抖音视频下载器

基于 Python 的抖音视频/图片批量下载工具，带图形界面。支持视频、图集批量下载，自动解析最高画质。

## 功能

- **视频下载** — 支持单视频、批量视频下载
- **图集下载** — 支持图片合集下载（含背景音乐）
- **列表页解析** — 支持主页、点赞、收藏等列表页链接
- **最高画质** — 自动解析并下载最高可用画质
- **图形界面** — 基于 tkinter，操作简单直观

## 使用方式

### 方式一：直接运行 exe

下载 `抖音视频下载器.exe`，双击运行即可。

### 方式二：Python 运行

```bash
# 安装依赖
pip install -r requirements.txt

# 安装 Playwright 浏览器内核
playwright install chromium

# 启动
python douyin_downloader.py
```

## 使用说明

1. 打开抖音 APP，复制作品分享链接或作者主页链接
2. 粘贴到输入框
3. 设置下载数量（1-50）
4. 选择保存目录
5. 点击"开始下载"

## 打包为 exe

```bash
pip install pyinstaller -q
build.bat
```

打包后生成 `dist/抖音视频下载器.exe`。

## 依赖

- Python 3.8+
- requests
- playwright

## 免责声明

本工具仅供学习研究使用，请勿用于商业用途或侵犯他人权益。下载的内容请遵守相关法律法规。
