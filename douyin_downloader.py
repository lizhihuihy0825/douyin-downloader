"""抖音视频 / 图集批量下载器（tkinter 图形界面）。

相对最初版本的主要改动：
  * 并发下载（线程数可调，默认 3），不再一条一条排队
  * 跳过已下载 + 先写 .part 再原子改名，中断不会留下半截文件
  * 网络失败自动重试（3 次，指数退避），结束时汇总失败清单
  * 「停止」按钮真正能中断下载，不会卡在窗口关闭上
  * 浏览器一定关闭；系统 Chrome 不可用时自动回退 Playwright 自带 Chromium
  * 保存并复用登录态，用于点赞、收藏等需要登录的列表页
  * 支持直接粘贴分享文案（自动从文字里抽出链接）和单条视频链接
  * 记住上次的保存目录、数量、线程数
"""

from __future__ import annotations

import io
import json
import os
import re
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

import requests
from PIL import Image, ImageOps, ImageTk

APP_NAME = "DouyinDownloader"
USER_HOME_URL = "https://www.douyin.com/user/"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
BASE_HEADERS = {"User-Agent": UA, "Referer": "https://www.douyin.com/"}
# 让自动化浏览器少露破绽：去掉最明显的 webdriver 标记
LAUNCH_ARGS = ["--disable-blink-features=AutomationControlled"]

# 档位名 → 实际画面高度。抖音的档位名不统一：normal_1080_0 是 1080p，
# adapt_lowest_4_1 才是 4K（名字里只有一个 "4"）。
GEAR_RESOLUTION = {
    "4": 2160,
    "2160": 2160,
    "2k": 1440,
    "1440": 1440,
    "1080": 1080,
    "720": 720,
    "540": 540,
    "480": 480,
    "360": 360,
}

# 配置文件与登录态都放在 %APPDATA%\DouyinDownloader 下，避免污染工作目录
CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home()) / APP_NAME
CONFIG_FILE = CONFIG_DIR / "config.json"
STATE_FILE = CONFIG_DIR / "state.json"  # Playwright storage_state（含 Cookie）

INVALID_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
SHARE_URL = re.compile(r"https?://[^\s\"'<>，。！？、]+", re.IGNORECASE)
# Windows 上无法作为文件名的保留字
RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
# 判定「已登录」的 Cookie 名（抖音登录后会下发其中之一）
LOGIN_COOKIES = ("sessionid", "sessionid_ss", "sid_guard", "uid_tt")

MAX_RETRY = 3
CHUNK_SIZE = 64 * 1024

# 界面配色：浅灰底 + 白卡片 + 抖音红做点缀，日志区单独用深色
THEME = {
    "bg": "#F2F3F5",
    "card": "#FFFFFF",
    "header": "#16171A",
    "text": "#1F2329",
    "muted": "#646A73",
    "border": "#E5E6EB",
    "accent": "#FE2C55",
    "log_bg": "#1B1C1F",
    "log_border": "#2A2C31",
}

# 预览缩略图的尺寸（3:4 竖版，抖音封面大多是 9:16，按宽度铺满后裁到同一高度）
THUMB_WIDTH = 168
THUMB_HEIGHT = 224


def _guess_log_tag(msg: str) -> str:
    """按内容给日志行上色，免得调用处到处传 tag。"""
    if "错误" in msg or "失败" in msg or "异常" in msg:
        return "err"
    if "已停止" in msg or "没有拿到" in msg or "未获取" in msg or "跳过" in msg:
        return "warn"
    if "完成" in msg or "成功" in msg or "获取到" in msg:
        return "ok"
    return "info"


class DownloadCancelled(Exception):
    """用户点了停止。"""


# --------------------------------------------------------------------------- #
# 纯函数：便于单独测试
# --------------------------------------------------------------------------- #
def extract_first_url(text: str) -> str:
    """从用户粘贴的内容里取出第一个 http(s) 链接。

    抖音分享出来的是「标题 + 口令 + 链接」的整段文案，直接丢给浏览器会 404，
    所以先抽链接。
    """
    match = SHARE_URL.search(text or "")
    return match.group(0).rstrip(".,;，。；、") if match else (text or "").strip()


def sanitize_filename(text: str, fallback: str, max_bytes: int = 120) -> str:
    """把作品描述变成安全的文件名。

    处理 Windows 非法字符、结尾的点与空格、保留设备名，并按 UTF-8 字节截断
    （按字符截断在中文上会撑破 255 字节上限）。
    """
    name = INVALID_CHARS.sub("_", (text or "").replace("\r", " ").replace("\n", " "))
    name = re.sub(r"\s+", " ", name).strip()
    name = name.strip(" .")
    if not name:
        name = str(fallback or "untitled")

    encoded = name.encode("utf-8")
    if len(encoded) > max_bytes:
        name = encoded[:max_bytes].decode("utf-8", "ignore").strip(" .")
    if not name:
        name = str(fallback or "untitled")

    if name.upper().split(".")[0] in RESERVED_NAMES:
        name = f"_{name}"
    return name


def human_size(num_bytes: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num_bytes < 1024 or unit == "GB":
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f} GB"


def guess_image_ext(url: str) -> str:
    lowered = url.lower().split("?")[0]
    for ext in (".jpeg", ".jpg", ".png", ".gif", ".webp", ".heic"):
        if lowered.endswith(ext):
            return ext
    if ".webp" in lowered:
        return ".webp"
    return ".jpeg"


def load_config() -> dict[str, Any]:
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(data: dict[str, Any]) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with CONFIG_FILE.open("w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass  # 配置存不下来不该影响下载


# --------------------------------------------------------------------------- #
# 界面
# --------------------------------------------------------------------------- #
class DouyinDownloader:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("抖音视频批量下载器")
        self.root.geometry("940x740")
        self.root.minsize(860, 620)

        self.is_downloading = False
        self.cancel_event = threading.Event()
        self._total = 0
        self._done = 0
        self._lock = threading.Lock()
        self._failures: list[str] = []
        self._preview_ctx: dict[str, str] = {}

        self._cfg = load_config()
        self._build_ui()

    # -- UI ---------------------------------------------------------------- #
    def _build_ui(self) -> None:
        self._apply_theme()

        header = tk.Frame(self.root, bg=THEME["header"], height=74)
        header.pack(fill=tk.X)
        header.pack_propagate(False)
        tk.Label(
            header,
            text="抖音视频下载器",
            bg=THEME["header"],
            fg="#FFFFFF",
            font=("Microsoft YaHei UI", 16, "bold"),
        ).place(x=20, y=12)
        tk.Label(
            header,
            text="批量下载 · 图集带背景音乐 · 登录态复用 · 1080p / 4K 可选",
            bg=THEME["header"],
            fg="#8B8E94",
            font=("Microsoft YaHei UI", 9),
        ).place(x=22, y=44)

        body = tk.Frame(self.root, bg=THEME["bg"])
        body.pack(fill=tk.BOTH, expand=True, padx=16, pady=(14, 12))

        # ---------------- 卡片一：链接与选项 ---------------- #
        card = self._card(body)
        card.pack(fill=tk.X)

        row_url = tk.Frame(card, bg=THEME["card"])
        row_url.pack(fill=tk.X, padx=16, pady=(14, 6))
        ttk.Label(row_url, text="作品链接", width=8).pack(side=tk.LEFT)
        self.url_var = tk.StringVar(value=USER_HOME_URL)
        url_entry = ttk.Entry(row_url, textvariable=self.url_var)
        url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=3)
        ttk.Button(
            row_url, text="粘贴", style="Secondary.TButton", width=6, command=self._paste_clipboard
        ).pack(side=tk.LEFT, padx=(8, 0))

        ttk.Label(
            card,
            text="支持博主主页、单条视频链接，也可以直接粘贴一整段分享文案（自动提取链接）",
            style="Muted.TLabel",
        ).pack(fill=tk.X, padx=16, pady=(0, 12))

        row_dir = tk.Frame(card, bg=THEME["card"])
        row_dir.pack(fill=tk.X, padx=16, pady=(0, 12))
        ttk.Label(row_dir, text="保存到", width=8).pack(side=tk.LEFT)
        self.folder_var = tk.StringVar(value=self._cfg.get("folder", ""))
        ttk.Entry(row_dir, textvariable=self.folder_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, ipady=3
        )
        ttk.Button(
            row_dir, text="浏览", style="Secondary.TButton", width=6, command=self._browse_folder
        ).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(
            row_dir, text="打开", style="Secondary.TButton", width=6, command=self._open_folder
        ).pack(side=tk.LEFT, padx=(6, 0))

        sep = tk.Frame(card, bg=THEME["border"], height=1)
        sep.pack(fill=tk.X, padx=16)

        row_opt = tk.Frame(card, bg=THEME["card"])
        row_opt.pack(fill=tk.X, padx=16, pady=(12, 12))
        ttk.Label(row_opt, text="数量", width=5).pack(side=tk.LEFT)
        self.count_var = tk.IntVar(value=int(self._cfg.get("count", 10)))
        ttk.Spinbox(row_opt, from_=1, to=200, textvariable=self.count_var, width=5).pack(
            side=tk.LEFT, padx=(0, 18), ipady=2
        )
        ttk.Label(row_opt, text="并发", width=5).pack(side=tk.LEFT)
        self.thread_var = tk.IntVar(value=int(self._cfg.get("threads", 3)))
        ttk.Spinbox(row_opt, from_=1, to=8, textvariable=self.thread_var, width=4).pack(
            side=tk.LEFT, padx=(0, 18), ipady=2
        )
        self.skip_var = tk.BooleanVar(value=bool(self._cfg.get("skip_existing", True)))
        ttk.Checkbutton(row_opt, text="跳过已下载", variable=self.skip_var).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        # 4K 档位是 HEVC，Windows 自带播放器解不了；默认给 H.264。
        self.compat_var = tk.BooleanVar(value=bool(self._cfg.get("prefer_h264", True)))
        ttk.Checkbutton(row_opt, text="兼容优先 (H.264)", variable=self.compat_var).pack(
            side=tk.LEFT
        )

        row_btn = tk.Frame(card, bg=THEME["card"])
        row_btn.pack(fill=tk.X, padx=16, pady=(0, 14))
        self.btn_login = ttk.Button(
            row_btn, text="登录", style="Secondary.TButton", width=8, command=self._start_login
        )
        self.btn_login.pack(side=tk.LEFT)
        self.btn_preview = ttk.Button(
            row_btn, text="预览 / 挑选", style="Secondary.TButton", command=self._start_preview
        )
        self.btn_preview.pack(side=tk.LEFT, padx=(8, 0))
        self.btn_download = ttk.Button(
            row_btn, text="开始下载", style="Primary.TButton", command=self._start_download
        )
        self.btn_download.pack(side=tk.LEFT, padx=(8, 0))
        self.btn_stop = ttk.Button(
            row_btn, text="停止", style="Danger.TButton", width=8, state=tk.DISABLED, command=self._stop
        )
        self.btn_stop.pack(side=tk.LEFT, padx=(8, 0))

        # ---------------- 卡片二：进度与日志 ---------------- #
        card2 = self._card(body)
        card2.pack(fill=tk.BOTH, expand=True, pady=(12, 0))

        row_prog = tk.Frame(card2, bg=THEME["card"])
        row_prog.pack(fill=tk.X, padx=16, pady=(14, 8))
        self.status_var = tk.StringVar(value="就绪")
        self.status_label = tk.Label(
            row_prog,
            textvariable=self.status_var,
            bg=THEME["card"],
            fg=THEME["muted"],
            font=("Microsoft YaHei UI", 10),
        )
        self.status_label.pack(side=tk.LEFT)
        self.progress = ttk.Progressbar(
            row_prog, mode="determinate", maximum=100, style="Thin.Horizontal.TProgressbar"
        )
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(14, 0))

        log_wrap = tk.Frame(card2, bg=THEME["log_border"], highlightthickness=1,
                            highlightbackground=THEME["border"])
        log_wrap.pack(fill=tk.BOTH, expand=True, padx=16, pady=(0, 14))
        self.log_text = tk.Text(
            log_wrap,
            height=12,
            state=tk.DISABLED,
            bg=THEME["log_bg"],
            fg="#C9D1D9",
            font=("Consolas", 9),
            relief=tk.FLAT,
            insertbackground="#C9D1D9",
            selectbackground="#264F78",
            padx=10,
            pady=8,
            spacing1=1,
            spacing3=1,
        )
        self.log_text.tag_configure("ok", foreground="#4ADE80")
        self.log_text.tag_configure("err", foreground="#FF7B72")
        self.log_text.tag_configure("warn", foreground="#F2C94C")
        self.log_text.tag_configure("info", foreground="#C9D1D9")
        self.log_text.tag_configure("time", foreground="#6E7681")
        scrollbar = ttk.Scrollbar(log_wrap, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

    def _apply_theme(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")  # clam 才能自由改颜色
        except tk.TclError:
            pass

        self.root.configure(bg=THEME["bg"])
        color_map = {
            "card": THEME["card"],
            "bg": THEME["bg"],
            "text": THEME["text"],
            "muted": THEME["muted"],
            "border": THEME["border"],
            "accent": THEME["accent"],
        }
        style.configure(
            ".", font=("Microsoft YaHei UI", 10), background=color_map["card"],
            foreground=color_map["text"], focuscolor=color_map["accent"],
        )
        style.configure("TFrame", background=color_map["card"])
        style.configure("TLabel", background=color_map["card"], foreground=color_map["text"])
        style.configure(
            "Muted.TLabel",
            background=color_map["card"],
            foreground=color_map["muted"],
            font=("Microsoft YaHei UI", 9),
        )
        style.configure(
            "TEntry",
            fieldbackground="#FFFFFF",
            foreground=color_map["text"],
            bordercolor=color_map["border"],
            lightcolor=color_map["border"],
            darkcolor=color_map["border"],
            insertcolor=color_map["text"],
            padding=4,
        )
        style.map(
            "TEntry", bordercolor=[("focus", color_map["accent"])],
            lightcolor=[("focus", color_map["accent"])],
            darkcolor=[("focus", color_map["accent"])],
        )
        style.configure(
            "TSpinbox",
            fieldbackground="#FFFFFF",
            foreground=color_map["text"],
            bordercolor=color_map["border"],
            arrowcolor=color_map["muted"],
            padding=3,
        )
        style.configure(
            "TCheckbutton",
            background=color_map["card"],
            foreground=color_map["text"],
            indicatorcolor="#FFFFFF",
        )
        style.map(
            "TCheckbutton",
            background=[("active", color_map["card"])],
            indicatorcolor=[("selected", color_map["accent"])],
        )
        style.configure(
            "Primary.TButton",
            background=color_map["accent"],
            foreground="#FFFFFF",
            borderwidth=0,
            focusthickness=0,
            padding=(20, 8),
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        style.map(
            "Primary.TButton",
            background=[("disabled", "#F5B7C4"), ("active", "#FF4D6D")],
            foreground=[("disabled", "#FFFFFF")],
            relief=[("pressed", "flat")],
        )
        style.configure(
            "Secondary.TButton",
            background="#F2F3F5",
            foreground=color_map["text"],
            borderwidth=0,
            padding=(12, 7),
        )
        style.map(
            "Secondary.TButton",
            background=[("active", "#E5E6EB"), ("disabled", "#F7F8FA")],
            foreground=[("disabled", "#A9AEB8")],
        )
        style.configure(
            "Danger.TButton",
            background="#FFF1F0",
            foreground="#E5484D",
            borderwidth=0,
            padding=(12, 7),
        )
        style.map(
            "Danger.TButton",
            background=[("active", "#FFE0DE"), ("disabled", "#FAFAFB")],
            foreground=[("disabled", "#C9CDD4")],
        )
        style.configure(
            "Thin.Horizontal.TProgressbar",
            troughcolor="#EDEEF0",
            background=color_map["accent"],
            bordercolor="#EDEEF0",
            lightcolor=color_map["accent"],
            darkcolor=color_map["accent"],
            borderwidth=0,
            thickness=6,
        )
        style.configure("TScrollbar", background="#D9DCE1", troughcolor="#F7F8FA", borderwidth=0)

    def _card(self, parent: tk.Misc) -> tk.Frame:
        return tk.Frame(
            parent,
            bg=THEME["card"],
            highlightbackground=THEME["border"],
            highlightthickness=1,
            bd=0,
        )

    def _paste_clipboard(self) -> None:
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            return
        url = extract_first_url(text)
        if url:
            self.url_var.set(url)
        else:
            self.url_var.set(text.strip())

    # -- 线程与 UI 的桥接 --------------------------------------------------- #
    def _ui(self, func, *args) -> None:
        """从工作线程安全地改界面。Tk 只允许主线程操作控件。"""
        try:
            self.root.after(0, lambda: func(*args))
        except (tk.TclError, RuntimeError):
            pass  # 窗口已经关掉了

    def _log(self, msg: str, tag: str | None = None) -> None:
        # 工作线程直接操作控件会让 Tk 崩掉，所以非主线程一律转投主线程
        if threading.current_thread() is not threading.main_thread():
            self._ui(self._log, msg, tag)
            return
        if tag is None:
            tag = _guess_log_tag(msg)
        stamp = time.strftime("%H:%M:%S")
        try:
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, f"{stamp}  ", "time")
            self.log_text.insert(tk.END, f"{msg}\n", tag)
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)
        except tk.TclError:
            pass  # 窗口已经销毁

    def _set_status(self, text: str, value: float | None = None, kind: str = "normal") -> None:
        if threading.current_thread() is not threading.main_thread():
            self._ui(self._set_status, text, value, kind)
            return
        try:
            self.status_var.set(text)
            self.status_label.configure(
                fg={"ok": "#18A058", "err": "#E5484D", "warn": "#D48806"}.get(
                    kind, THEME["muted"]
                )
            )
            if value is not None:
                self.progress["value"] = value
        except tk.TclError:
            pass

    def _browse_folder(self) -> None:
        folder = filedialog.askdirectory(title="选择保存文件夹")
        if folder:
            self.folder_var.set(folder)

    def _open_folder(self) -> None:
        folder = self.folder_var.get().strip()
        if folder and os.path.isdir(folder):
            os.startfile(folder)  # noqa: S606 - Windows 图形程序的标准做法
        else:
            messagebox.showinfo("提示", "保存目录还不存在")

    # -- 开始 / 停止 -------------------------------------------------------- #
    # -- 表单校验 / 状态切换 ------------------------------------------------- #
    def _read_form(self) -> tuple[str, str, int, int] | None:
        """读出并校验表单，返回 (url, folder, count, threads)；不合法就弹窗并返回 None。"""
        url = extract_first_url(self.url_var.get())
        folder = self.folder_var.get().strip()
        try:
            count = max(1, min(200, int(self.count_var.get())))
            threads = max(1, min(8, int(self.thread_var.get())))
        except (tk.TclError, ValueError):
            messagebox.showerror("错误", "下载数量和并发数必须是整数")
            return None

        if "douyin.com" not in url:
            messagebox.showerror("错误", "请输入抖音链接（博主主页、单条视频或分享文案）")
            return None
        if not folder:
            messagebox.showerror("错误", "请选择保存文件夹")
            return None

        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("错误", f"无法创建保存目录：{exc}")
            return None

        save_config(
            {
                "folder": folder,
                "count": count,
                "threads": threads,
                "skip_existing": self.skip_var.get(),
                "prefer_h264": self.compat_var.get(),
            }
        )
        return url, folder, count, threads

    def _begin_run(self, status: str) -> None:
        """进入工作态：锁按钮、清日志、重置计数。"""
        self.is_downloading = True
        self.cancel_event = threading.Event()
        self._total = 0
        self._done = 0
        self._failures = []
        for button in (self.btn_download, self.btn_login, self.btn_preview):
            button.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL)
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)
        self._set_status(status, 0)

    def _start_download(self) -> None:
        if self.is_downloading:
            return
        form = self._read_form()
        if not form:
            return
        url, folder, count, threads = form
        self._begin_run("正在获取内容列表...")
        threading.Thread(
            target=self._download_worker,
            args=(url, folder, count, threads, self.skip_var.get(), self.compat_var.get()),
            daemon=True,
        ).start()

    def _start_preview(self) -> None:
        """先抓列表、把封面铺出来让人挑，挑完再下。"""
        if self.is_downloading:
            return
        form = self._read_form()
        if not form:
            return
        url, folder, count, _threads = form
        self._preview_ctx = {"folder": folder}
        self._begin_run("正在获取内容列表（预览）...")
        threading.Thread(target=self._preview_worker, args=(url, count), daemon=True).start()

    def _preview_worker(self, url: str, count: int) -> None:
        try:
            self._log("正在打开页面获取内容列表...")
            if STATE_FILE.exists():
                self._log("检测到登录态，将复用 Cookie。")
            items = self._fetch_items(url, count)
            if not items:
                self._log("未获取到内容：链接可能需要登录，或该主页没有公开作品。", "warn")
                self._ui(self._set_status, "获取失败", 0, "err")
                return
            self._log(f"获取到 {len(items)} 个内容，正在加载封面...", "ok")
            self._ui(self._set_status, f"预览 {len(items)} 个", None)
            self._ui(self._show_preview, items)
        except DownloadCancelled:
            self._log("已停止。", "warn")
        except Exception as exc:  # noqa: BLE001
            self._log(f"错误：{exc}", "err")
            self._ui(messagebox.showerror, "错误", str(exc))
        finally:
            self._ui(self._finish)

    def _stop(self) -> None:
        self.cancel_event.set()
        self.btn_stop.config(state=tk.DISABLED)
        self._log("已请求停止，正在结束当前任务...", "warn")

    def _finish(self) -> None:
        self.is_downloading = False
        for button in (self.btn_download, self.btn_login, self.btn_preview):
            button.config(state=tk.NORMAL)
        self.btn_stop.config(state=tk.DISABLED)

    # -- 预览窗口 ----------------------------------------------------------- #
    @staticmethod
    def _cover_url(item: dict[str, Any]) -> str | None:
        """取封面地址：优先 video.cover，图集退到第一张图。"""
        video = item.get("video") or {}
        for key in ("cover", "origin_cover", "dynamic_cover"):
            urls = (video.get(key) or {}).get("url_list") or []
            if urls:
                return urls[0]
        for image in item.get("images") or []:
            urls = image.get("url_list") or []
            if urls:
                return urls[0]
        return None

    @staticmethod
    def _fetch_thumb(url: str) -> Image.Image | None:
        try:
            resp = requests.get(url, headers=BASE_HEADERS, timeout=20)
            resp.raise_for_status()
            image = Image.open(io.BytesIO(resp.content)).convert("RGB")
        except Exception:  # noqa: BLE001 - 封面挂了不影响预览
            return None
        return ImageOps.fit(image, (THUMB_WIDTH, THUMB_HEIGHT), Image.LANCZOS)

    @staticmethod
    def _duration_text(item: dict[str, Any]) -> str:
        raw = (item.get("video") or {}).get("duration") or 0
        try:
            seconds = float(raw) / 1000
        except (TypeError, ValueError):
            return ""
        if seconds <= 0:
            return ""
        if seconds < 60:
            return f"{int(seconds)} 秒"
        return f"{int(seconds // 60)}分{int(seconds % 60)}秒"

    def _show_preview(self, items: list[dict[str, Any]]) -> None:
        """把抓到的作品铺成封面墙，勾选要下载的部分。"""
        if not items:
            return

        entries = list(enumerate(items, start=1))
        dialog = tk.Toplevel(self.root)
        dialog.title(f"预览 · 共 {len(items)} 个作品")
        dialog.geometry("1000x720")
        dialog.minsize(840, 560)
        dialog.configure(bg=THEME["bg"])
        dialog.transient(self.root)

        head = tk.Frame(dialog, bg=THEME["card"])
        head.pack(fill=tk.X)
        tk.Label(
            head,
            text="挑选要下载的作品",
            bg=THEME["card"],
            fg=THEME["text"],
            font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(side=tk.LEFT, padx=(18, 10), pady=14)
        tk.Label(
            head,
            text="取消勾选即可跳过；下载顺序按序号",
            bg=THEME["card"],
            fg=THEME["muted"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.LEFT)

        vars_ = [tk.BooleanVar(value=True) for _ in items]
        count_var = tk.StringVar(value=f"已选 {len(items)} / {len(items)}")

        foot = tk.Frame(dialog, bg=THEME["card"])
        foot.pack(side=tk.BOTTOM, fill=tk.X)

        btn_go = ttk.Button(foot, text="下载选中", style="Primary.TButton")
        btn_go.pack(side=tk.RIGHT, padx=(8, 16), pady=12)

        def update_count() -> None:
            chosen = sum(1 for var in vars_ if var.get())
            count_var.set(f"已选 {chosen} / {len(items)}")
            btn_go.configure(text=f"下载选中（{chosen}）", state=tk.NORMAL if chosen else tk.DISABLED)

        def set_all(flag: bool) -> None:
            for var in vars_:
                var.set(flag)
            update_count()

        def on_close() -> None:
            try:
                self.root.unbind_all("<MouseWheel>")
            except tk.TclError:
                pass
            try:
                dialog.destroy()
            except tk.TclError:
                pass

        ttk.Button(foot, text="取消", style="Secondary.TButton", command=on_close).pack(
            side=tk.RIGHT, pady=12
        )
        ttk.Button(foot, text="全选", style="Secondary.TButton", command=lambda: set_all(True)).pack(
            side=tk.LEFT, padx=(16, 0), pady=12
        )
        ttk.Button(foot, text="清空", style="Secondary.TButton", command=lambda: set_all(False)).pack(
            side=tk.LEFT, padx=(8, 0), pady=12
        )
        tk.Label(
            foot,
            textvariable=count_var,
            bg=THEME["card"],
            fg=THEME["muted"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.LEFT, padx=(14, 0))

        wrap = tk.Frame(dialog, bg=THEME["bg"])
        wrap.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)
        canvas = tk.Canvas(wrap, bg=THEME["bg"], highlightthickness=0, bd=0)
        scroll = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        inner = tk.Frame(canvas, bg=THEME["bg"])
        canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))

        def on_wheel(event) -> None:
            canvas.yview_scroll(int(-event.delta / 120), "units")

        self.root.bind_all("<MouseWheel>", on_wheel)

        images: dict[int, Any] = {}
        labels: dict[int, tk.Label] = {}
        dialog.thumb_images = images  # 保住 PhotoImage 的引用，否则图会被回收

        columns = 4
        cell_width = THUMB_WIDTH + 24
        cell_height = THUMB_HEIGHT + 94
        for col in range(columns):
            inner.columnconfigure(col, weight=1, uniform="cards")

        for pos, (idx, item) in enumerate(entries):
            cell = tk.Frame(
                inner,
                bg=THEME["card"],
                highlightbackground=THEME["border"],
                highlightthickness=1,
                width=cell_width,
                height=cell_height,
            )
            cell.grid(row=pos // columns, column=pos % columns, padx=6, pady=6, sticky="n")
            cell.grid_propagate(False)

            box = tk.Frame(cell, bg="#EFF1F4", width=THUMB_WIDTH, height=THUMB_HEIGHT)
            box.place(x=(cell_width - THUMB_WIDTH) // 2, y=8)
            box.pack_propagate(False)
            label = tk.Label(
                box, text="封面加载中…", bg="#EFF1F4", fg=THEME["muted"],
                font=("Microsoft YaHei UI", 9),
            )
            label.place(relx=0.5, rely=0.5, anchor="center")
            labels[idx] = label

            desc = str(item.get("desc") or "").strip() or str(item.get("aweme_id") or "")
            short = desc[:18] + ("…" if len(desc) > 18 else "")
            tk.Label(
                cell,
                text=f"{idx:02d}  {short}",
                anchor="nw",
                justify=tk.LEFT,
                wraplength=cell_width - 18,
                bg=THEME["card"],
                fg=THEME["text"],
                font=("Microsoft YaHei UI", 9),
            ).place(x=9, y=THUMB_HEIGHT + 12, width=cell_width - 18, height=40)

            ttk.Checkbutton(
                cell,
                text="下载",
                variable=vars_[idx - 1],
                command=update_count,
            ).place(x=6, y=cell_height - 28)

            kind = "图集" if self._is_slideshow(item) else "视频"
            duration = self._duration_text(item)
            tk.Label(
                cell,
                text=f"{kind} · {duration}" if duration else kind,
                bg=THEME["card"],
                fg=THEME["muted"],
                font=("Microsoft YaHei UI", 8),
            ).place(relx=1.0, x=-9, y=cell_height - 22, anchor="ne")

        def apply_thumb(idx: int, pil_image: Image.Image) -> None:
            try:
                photo = ImageTk.PhotoImage(pil_image)
            except Exception:  # noqa: BLE001
                return
            images[idx] = photo
            label = labels.get(idx)
            try:
                if label is not None and label.winfo_exists():
                    label.configure(image=photo, text="")
            except tk.TclError:
                pass

        def load_one(idx: int, item: dict[str, Any]) -> None:
            url = self._cover_url(item)
            if not url:
                return
            pil_image = self._fetch_thumb(url)
            if pil_image is not None:
                self._ui(apply_thumb, idx, pil_image)

        pool = ThreadPoolExecutor(max_workers=5)
        for idx, item in entries:
            pool.submit(load_one, idx, item)
        pool.shutdown(wait=False)

        def do_download() -> None:
            chosen = [(idx, item) for (idx, item), var in zip(entries, vars_) if var.get()]
            if not chosen:
                messagebox.showinfo("提示", "一个都没选")
                return
            folder = self._preview_ctx.get("folder") or self.folder_var.get().strip()
            try:
                threads = max(1, min(8, int(self.thread_var.get())))
            except (tk.TclError, ValueError):
                threads = 3
            on_close()
            self._begin_run(f"准备下载 {len(chosen)} 个...")
            threading.Thread(
                target=self._run_selected,
                args=(chosen, folder, threads, self.skip_var.get(), self.compat_var.get()),
                daemon=True,
            ).start()

        btn_go.configure(command=do_download)
        btn_go.configure(text=f"下载选中（{len(items)}）")

    def _run_selected(
        self,
        entries: list[tuple[int, dict[str, Any]]],
        folder: str,
        threads: int,
        skip: bool,
        prefer_h264: bool,
    ) -> None:
        try:
            self._run_download(entries, folder, threads, skip, prefer_h264)
        except DownloadCancelled:
            self._log("已停止。", "warn")
        except Exception as exc:  # noqa: BLE001
            self._log(f"错误：{exc}", "err")
            self._ui(messagebox.showerror, "错误", str(exc))
        finally:
            self._ui(self._finish)

    # -- 下载主流程 --------------------------------------------------------- #
    def _download_worker(
        self, url: str, folder: str, count: int, threads: int, skip: bool, prefer_h264: bool
    ) -> None:
        try:
            self._log("正在打开页面获取内容列表...")
            if STATE_FILE.exists():
                self._log("检测到登录态，将复用 Cookie。")
            items = self._fetch_items(url, count)

            if self.cancel_event.is_set():
                self._log("已停止。", "warn")
                return

            if not items:
                self._log("未获取到内容：链接可能需要登录，或该主页没有公开作品。", "warn")
                self._ui(self._set_status, "获取失败", 0, "err")
                return

            self._run_download(
                list(enumerate(items, start=1)), folder, threads, skip, prefer_h264
            )
        except DownloadCancelled:
            self._log("已停止。", "warn")
        except Exception as exc:  # noqa: BLE001 - 兜底，界面不能因为一个异常就死掉
            self._log(f"错误：{exc}", "err")
            self._ui(self._set_status, "发生错误", 0, "err")
            self._ui(messagebox.showerror, "错误", str(exc))
        finally:
            self._ui(self._finish)

    def _run_download(
        self,
        entries: list[tuple[int, dict[str, Any]]],
        folder: str,
        threads: int,
        skip: bool,
        prefer_h264: bool,
    ) -> None:
        """真正下载一批 (序号, 作品)。预览里挑出来的也是走这里。"""
        self._total = len(entries)
        self._log(f"准备下载 {self._total} 个内容，并发 {threads}。", "ok")
        self._ui(self._set_status, f"共 {self._total} 个", 0)

        with ThreadPoolExecutor(max_workers=threads) as pool:
            futures = {
                pool.submit(self._download_one, idx, item, folder, skip, prefer_h264): idx
                for idx, item in entries
            }
            for future in as_completed(futures):
                idx = futures[future]
                ok, message = future.result()
                if ok:
                    self._log(f"[{idx}] 完成：{message}", "ok")
                elif message == "cancelled":
                    continue
                else:
                    self._log(f"[{idx}] 失败：{message}", "err")
                    with self._lock:
                        self._failures.append(f"[{idx}] {message}")

        if self.cancel_event.is_set():
            self._log(f"已停止，完成 {self._done}/{self._total}。", "warn")
            self._ui(self._set_status, "已停止", None, "warn")
            return

        self._ui(self._set_status, f"完成 {self._done}/{self._total}", 100, "ok")
        self._log(f"全部结束：成功 {self._done}，失败 {len(self._failures)}。", "ok")

        if self._failures:
            preview = "\n".join(self._failures[:8])
            more = "" if len(self._failures) <= 8 else f"\n... 另有 {len(self._failures) - 8} 条"
            self._ui(
                messagebox.showwarning,
                "部分失败",
                f"成功 {self._done}/{self._total}，失败 {len(self._failures)}：\n\n{preview}{more}",
            )
        else:
            self._ui(
                messagebox.showinfo,
                "完成",
                f"全部下载完成：{self._done}/{self._total}",
            )

    # -- 抓列表 ------------------------------------------------------------- #
    def _fetch_items(self, url: str, count: int) -> list[dict[str, Any]]:
        """先试无头，拿不到数据再换有头窗口重试。

        实测（2026-12）：抖音对无头浏览器会下发人机验证页，headless 下连
        domcontentloaded 都可能超时；有头窗口带真实指纹，能直接拿到数据。
        有头跑通后顺手把 Cookie 存下来，下次无头往往就能过。
        """
        last_error: Exception | None = None
        for headless in (True, False):
            mode = "无头模式" if headless else "有头窗口"
            self._log(f"尝试用{mode}打开页面...")
            try:
                items = self._collect(url, count, headless)
            except DownloadCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - 换一种模式再试
                last_error = exc
                self._log(f"{mode}失败：{exc}")
                continue
            if items:
                return items
            self._log(f"{mode}没有拿到作品数据。")

        if last_error is not None:
            raise RuntimeError(f"获取内容列表失败：{last_error}")
        return []

    def _collect(self, url: str, count: int, headless: bool) -> list[dict[str, Any]]:
        """打开页面，从 XHR 响应里收集作品数据并滚动翻页。

        作品列表是接口分页返回的，所以监听响应比解析 DOM 稳得多。
        """
        from playwright.sync_api import sync_playwright

        collected: list[dict[str, Any]] = []

        def handle_response(response) -> None:
            if "douyin.com" not in response.url:
                return
            try:
                body = response.json()
            except Exception:
                return
            if not isinstance(body, dict):
                return
            listing = body.get("aweme_list")
            if isinstance(listing, list):
                collected.extend(item for item in listing if isinstance(item, dict))
            detail = body.get("aweme_detail")
            if isinstance(detail, dict):
                collected.append(detail)

        with sync_playwright() as playwright:
            try:
                browser = self._launch(playwright, headless)
            except Exception as exc:
                raise RuntimeError(
                    "无法启动浏览器。请先安装 Chrome，或执行 `playwright install chromium`。"
                ) from exc

            try:
                context = browser.new_context(**self._context_args())
                page = context.new_page()
                page.on("response", handle_response)
                page.goto(
                    url,
                    timeout=30_000 if headless else 90_000,
                    wait_until="domcontentloaded",
                )
                if self._is_verification(page):
                    raise RuntimeError("遇到人机验证页")
                page.wait_for_timeout(2_000)  # 等前端把首屏接口发出去

                # 抖音首屏很慢（实测 domcontentloaded 就要 30 秒上下），接口数据
                # 更晚才回来，所以「连续 N 轮没新数据」的门槛不能设太小，
                # 否则会在数据回来之前就把浏览器关掉，表现成「拿不到内容」。
                idle_rounds = 0
                deadline = time.monotonic() + (45 if headless else 120)
                while time.monotonic() < deadline:
                    if self.cancel_event.is_set():
                        raise DownloadCancelled
                    if len(self._dedupe(collected)) >= count:
                        break
                    before = len(collected)
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(2_000)
                    if len(collected) == before:
                        idle_rounds += 1
                        if idle_rounds >= 12:  # 24 秒没有新数据才认定到底
                            break
                    else:
                        idle_rounds = 0

                # 有头跑通说明这套 Cookie 是「干净」的，存下来供下次无头复用
                if not headless and self._dedupe(collected):
                    self._save_state(context)
            finally:
                browser.close()  # 原来异常路径下会漏掉，浏览器进程残留

        return self._dedupe(collected)[:count]

    @staticmethod
    def _launch(playwright, headless: bool):
        """优先用系统 Chrome（指纹更真实）；没有就回退 Playwright 自带 Chromium。"""
        try:
            return playwright.chromium.launch(
                headless=headless, channel="chrome", args=LAUNCH_ARGS
            )
        except Exception:
            return playwright.chromium.launch(headless=headless, args=LAUNCH_ARGS)

    @staticmethod
    def _context_args() -> dict[str, Any]:
        args: dict[str, Any] = {
            "user_agent": UA,
            "locale": "zh-CN",
            "timezone_id": "Asia/Shanghai",
            "viewport": {"width": 1280, "height": 800},
        }
        if STATE_FILE.exists():
            args["storage_state"] = str(STATE_FILE)
        return args

    @staticmethod
    def _is_verification(page) -> bool:
        try:
            title = page.title()
        except Exception:
            return False
        return "验证" in title or "verify" in title.lower()

    @staticmethod
    def _save_state(context) -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            context.storage_state(path=str(STATE_FILE))
        except OSError:
            pass

    @staticmethod
    def _dedupe(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        unique: list[dict[str, Any]] = []
        for item in items:
            aid = str(item.get("aweme_id") or "")
            if aid and aid not in seen:
                seen.add(aid)
                unique.append(item)
        return unique

    # -- 单个作品 ----------------------------------------------------------- #
    def _download_one(
        self,
        idx: int,
        item: dict[str, Any],
        folder: str,
        skip: bool,
        prefer_h264: bool = True,
    ) -> tuple[bool, str]:
        if self.cancel_event.is_set():
            return False, "cancelled"
        try:
            if self._is_slideshow(item):
                message = self._download_slideshow(item, folder, idx, skip)
            else:
                message = self._download_video(item, folder, idx, skip, prefer_h264)
            return True, message
        except DownloadCancelled:
            return False, "cancelled"
        except Exception as exc:  # noqa: BLE001 - 单个作品失败不该影响整批
            return False, str(exc)
        finally:
            with self._lock:
                self._done += 1
                done, total = self._done, self._total or 1
            self._ui(self._set_status, f"进度 {done}/{total}", done / total * 100)

    @staticmethod
    def _is_slideshow(item: dict[str, Any]) -> bool:
        """图集（含动图）判定。"""
        if item.get("aweme_type") == 68:
            return True
        if item.get("images"):
            return True
        urls = item.get("video", {}).get("play_addr", {}).get("url_list", []) or []
        return bool(urls) and ".mp3" in str(urls[0])

    def _download_video(
        self,
        item: dict[str, Any],
        folder: str,
        idx: int,
        skip: bool,
        prefer_h264: bool = True,
    ) -> str:
        aweme_id = str(item.get("aweme_id") or f"unknown_{idx}")
        desc = item.get("desc", "")
        play_url = self._pick_best_video_url(item, prefer_h264)
        if not play_url:
            raise RuntimeError("找不到视频下载地址")

        name = sanitize_filename(desc, aweme_id)
        filepath = os.path.join(folder, f"{idx:03d}_{aweme_id}_{name}.mp4")

        if skip and self._already_done(filepath):
            return "已存在，跳过"
        size = self._download_file(play_url, filepath)
        return human_size(size)

    def _download_slideshow(self, item: dict[str, Any], folder: str, idx: int, skip: bool) -> str:
        aweme_id = str(item.get("aweme_id") or f"unknown_{idx}")
        desc = item.get("desc", "")
        images = item.get("images") or []
        subfolder = os.path.join(
            folder, f"{idx:03d}_{aweme_id}_{sanitize_filename(desc, aweme_id)}_图集"
        )
        os.makedirs(subfolder, exist_ok=True)

        downloaded = 0
        skipped = 0
        failed: list[str] = []

        for i, image in enumerate(images, start=1):
            urls = [u for u in (image.get("url_list") or []) if isinstance(u, str)]
            if not urls:
                continue
            # 优先 jpeg（体积小、兼容好），否则退 webp / 第一项
            img_url = next((u for u in urls if ".jpeg" in u or ".jpg" in u), urls[0])
            if not any(k in img_url for k in (".jpeg", ".jpg", ".png", ".gif", ".webp")):
                img_url = next((u for u in urls if ".webp" in u), img_url)

            path = os.path.join(subfolder, f"{i:02d}{guess_image_ext(img_url)}")
            if skip and self._already_done(path):
                skipped += 1
                continue
            try:
                self._download_file(img_url, path)
                downloaded += 1
            except DownloadCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{i}: {exc}")

        music_url = self._pick_music_url(item)
        if music_url and not (skip and self._already_done(os.path.join(subfolder, "bgm.mp3"))):
            try:
                self._download_file(music_url, os.path.join(subfolder, "bgm.mp3"))
            except DownloadCancelled:
                raise
            except Exception:
                pass  # 背景音乐拿不到不算失败

        parts = [f"{downloaded} 张图片"]
        if skipped:
            parts.append(f"跳过 {skipped}")
        if music_url:
            parts.append("含背景音乐")
        if failed:
            parts.append(f"失败 {len(failed)} 张（{failed[0]}）")
        return "，".join(parts)

    @staticmethod
    def _pick_music_url(item: dict[str, Any]) -> str | None:
        video = item.get("video", {}) or {}
        for key in ("play_addr", "download_addr"):
            for url in (video.get(key, {}) or {}).get("url_list", []) or []:
                if isinstance(url, str) and ".mp3" in url:
                    return url
        music = (item.get("music") or {}).get("play_url") or {}
        urls = [u for u in (music.get("url_list") or []) if isinstance(u, str)]
        return urls[0] if urls else None

    @staticmethod
    def _gear_resolution(gear_name: str) -> int:
        """从档位名里读分辨率，例如 normal_1080_0 → 1080、adapt_lowest_4_1 → 2160。

        注意：不能用 quality_type 排序。实测同一作品的档位是
        normal_1080_0(quality_type=1)、normal_720_0(10)、normal_540_0(20)、
        adapt_lowest_4_1(72) —— quality_type 越大反而越糊，按它降序取到的是
        576x1024 的最差档，而 4K 档的 quality_type 是 72。
        """
        best = 0
        for token in re.split(r"[^0-9a-z]+", str(gear_name).lower()):
            resolution = GEAR_RESOLUTION.get(token)
            if resolution and resolution > best:
                best = resolution
        return best

    @staticmethod
    def _pick_best_video_url(item: dict[str, Any], prefer_h264: bool = True) -> str | None:
        """挑清晰度最高的地址：先按档位分辨率，再按码率。

        prefer_h264=True 时只在 H.264 档位里挑（is_bytevc1=0）——抖音的 4K
        档位都是 HEVC（is_bytevc1=1），Windows 自带播放器和很多手机相册
        解不了，表现为「文件下载了但播不动」。取消勾选就允许 4K/HEVC。
        """
        video = item.get("video", {}) or {}

        def collect(only_h264: bool) -> list[tuple[int, int, str]]:
            picked: list[tuple[int, int, str]] = []
            for entry in video.get("bit_rate") or []:
                if only_h264 and int(entry.get("is_bytevc1") or 0) == 1:
                    continue  # 1 = HEVC/bytevc1，跳过
                urls = (entry.get("play_addr") or {}).get("url_list") or []
                if not urls:
                    continue
                picked.append(
                    (
                        DouyinDownloader._gear_resolution(entry.get("gear_name", "")),
                        int(entry.get("bit_rate") or 0),
                        urls[0],
                    )
                )
            return picked

        candidates = collect(prefer_h264) if prefer_h264 else []
        if not candidates:
            candidates = collect(False)
        if candidates:
            candidates.sort(key=lambda candidate: (candidate[0], candidate[1]), reverse=True)
            return candidates[0][2]

        # 没有档位信息时退回平台默认流（4K 在 play_addr_265 里）
        keys = ("play_addr_h264", "play_addr", "play_addr_265")
        if not prefer_h264:
            keys = ("play_addr_265", "play_addr", "play_addr_h264")
        for key in keys:
            for url in (video.get(key, {}) or {}).get("url_list", []) or []:
                if isinstance(url, str) and ".mp3" not in url:
                    return url
        return None

    # -- 文件通道 ----------------------------------------------------------- #
    @staticmethod
    def _already_done(path: str) -> bool:
        """文件存在且非空，就认为下过了。"""
        try:
            return os.path.getsize(path) > 0
        except OSError:
            return False

    def _download_file(self, url: str, filepath: str) -> int:
        """下载到 .part 再原子改名：中断不会留下一个看起来完整的坏文件。"""
        tmp_path = filepath + ".part"
        last_error: Exception | None = None

        for attempt in range(1, MAX_RETRY + 1):
            try:
                with requests.get(
                    url, headers=BASE_HEADERS, timeout=60, stream=True
                ) as response:
                    response.raise_for_status()
                    total = 0
                    with open(tmp_path, "wb") as fh:
                        for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                            if self.cancel_event.is_set():
                                raise DownloadCancelled
                            if chunk:
                                fh.write(chunk)
                                total += len(chunk)
                    if total == 0:
                        raise RuntimeError("下载内容为空")
                os.replace(tmp_path, filepath)
                return total
            except DownloadCancelled:
                self._cleanup(tmp_path)
                raise
            except Exception as exc:  # noqa: BLE001 - 网络错误重试
                last_error = exc
                self._cleanup(tmp_path)
                if attempt < MAX_RETRY:
                    time.sleep(1.5 * attempt)  # 线性退避，别把接口打爆
        raise RuntimeError(f"重试 {MAX_RETRY} 次仍失败：{last_error}")

    @staticmethod
    def _cleanup(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    # -- 登录 --------------------------------------------------------------- #
    def _start_login(self) -> None:
        if self.is_downloading:
            messagebox.showinfo("提示", "请先等当前下载结束")
            return
        self.btn_login.config(state=tk.DISABLED)
        threading.Thread(target=self._login_worker, daemon=True).start()

    def _login_worker(self) -> None:
        """打开有头浏览器让用户扫码登录，检测到登录 Cookie 后保存登录态。"""
        from playwright.sync_api import sync_playwright

        self._log("正在打开浏览器，请扫码登录；登录成功后面板会提示并可关闭窗口。")
        try:
            with sync_playwright() as playwright:
                browser = self._launch(playwright, headless=False)
                try:
                    context = browser.new_context(**self._context_args())
                    page = context.new_page()
                    page.goto("https://www.douyin.com/", timeout=60_000, wait_until="domcontentloaded")

                    deadline = time.time() + 300  # 最多等 5 分钟
                    logged_in = False
                    while time.time() < deadline and browser.is_connected():
                        try:
                            page.wait_for_timeout(2_000)
                        except Exception:
                            break  # 用户把窗口关了
                        names = {cookie.get("name") for cookie in context.cookies()}
                        if names & set(LOGIN_COOKIES):
                            logged_in = True
                            break

                    if logged_in:
                        self._save_state(context)
                        self._log(f"登录态已保存：{STATE_FILE}")
                    else:
                        self._log("未检测到登录（超时或窗口已关闭），登录态没有更新。")
                finally:
                    browser.close()
        except Exception as exc:  # noqa: BLE001
            self._log(f"登录失败：{exc}")
        finally:
            self._ui(lambda: self.btn_login.config(state=tk.NORMAL))


def main() -> None:
    root = tk.Tk()
    DouyinDownloader(root)
    root.mainloop()


if __name__ == "__main__":
    main()
