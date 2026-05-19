import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import threading
import re
import os
import json
import requests
from urllib.parse import unquote


class DouyinDownloader:
    def __init__(self, root):
        self.root = root
        self.root.title("抖音视频批量下载器")
        self.root.geometry("680x520")
        self.root.resizable(False, False)

        self.is_downloading = False
        self._build_ui()

    def _build_ui(self):
        main = ttk.Frame(self.root, padding=16)
        main.pack(fill=tk.BOTH, expand=True)

        # URL input
        ttk.Label(main, text="博主主页链接:").grid(row=0, column=0, sticky=tk.W, pady=(0, 4))
        self.url_var = tk.StringVar(value="https://www.douyin.com/user/")
        url_frame = ttk.Frame(main)
        url_frame.grid(row=1, column=0, columnspan=3, sticky=tk.EW, pady=(0, 10))
        self.url_entry = ttk.Entry(url_frame, textvariable=self.url_var, width=70)
        self.url_entry.pack(fill=tk.X)

        # Folder selection
        ttk.Label(main, text="保存到:").grid(row=2, column=0, sticky=tk.W, pady=(0, 4))
        folder_frame = ttk.Frame(main)
        folder_frame.grid(row=3, column=0, columnspan=3, sticky=tk.EW, pady=(0, 10))
        self.folder_var = tk.StringVar()
        self.folder_entry = ttk.Entry(folder_frame, textvariable=self.folder_var, width=55)
        self.folder_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(folder_frame, text="浏览", command=self._browse_folder).pack(side=tk.LEFT, padx=(8, 0))

        # Download count
        count_frame = ttk.Frame(main)
        count_frame.grid(row=4, column=0, sticky=tk.W, pady=(0, 10))
        ttk.Label(count_frame, text="下载数量:").pack(side=tk.LEFT)
        self.count_var = tk.IntVar(value=10)
        count_spin = ttk.Spinbox(count_frame, from_=1, to=50, textvariable=self.count_var, width=5)
        count_spin.pack(side=tk.LEFT, padx=(8, 0))

        # Download button
        self.btn_download = ttk.Button(main, text="开始下载", command=self._start_download)
        self.btn_download.grid(row=4, column=1, pady=(0, 10))

        # Progress bar
        self.progress = ttk.Progressbar(main, mode="determinate", length=640)
        self.progress.grid(row=5, column=0, columnspan=3, sticky=tk.EW, pady=(0, 6))
        self.progress_label = ttk.Label(main, text="就绪")
        self.progress_label.grid(row=6, column=0, columnspan=3, sticky=tk.W, pady=(0, 6))

        # Log area
        ttk.Label(main, text="日志:").grid(row=7, column=0, sticky=tk.W, pady=(0, 4))
        log_frame = ttk.Frame(main)
        log_frame.grid(row=8, column=0, columnspan=3, sticky=tk.NSEW)
        main.rowconfigure(8, weight=1)

        self.log_text = tk.Text(log_frame, height=12, width=80, state=tk.DISABLED,
                                bg="#1e1e1e", fg="#cccccc", font=("Consolas", 9),
                                insertbackground="#cccccc", selectbackground="#264f78")
        scrollbar = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # Configure grid weights
        main.columnconfigure(0, weight=1)

    def _browse_folder(self):
        folder = filedialog.askdirectory(title="选择保存文件夹")
        if folder:
            self.folder_var.set(folder)

    def _log(self, msg):
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, msg + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _update_progress(self, value, text=""):
        self.progress["value"] = value
        if text:
            self.progress_label.config(text=text)

    def _start_download(self):
        if self.is_downloading:
            return

        url = self.url_var.get().strip()
        folder = self.folder_var.get().strip()
        count = self.count_var.get()

        if not url or "douyin.com/user/" not in url:
            messagebox.showerror("错误", "请输入有效的抖音博主主页链接")
            return
        if not folder:
            messagebox.showerror("错误", "请选择保存文件夹")
            return

        os.makedirs(folder, exist_ok=True)

        self.is_downloading = True
        self.btn_download.config(state=tk.DISABLED)
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)
        self.progress["value"] = 0

        thread = threading.Thread(target=self._download_worker, args=(url, folder, count), daemon=True)
        thread.start()

    def _is_slideshow(self, video):
        if video.get("aweme_type") == 68:
            return True
        vid = video.get("video", {})
        pa = vid.get("play_addr", {})
        urls = pa.get("url_list", [])
        if urls and ".mp3" in urls[0]:
            return True
        if video.get("images"):
            return True
        return False

    def _download_worker(self, url, folder, count):
        try:
            self.root.after(0, self._log, "正在获取内容列表...")
            self.root.after(0, self._update_progress, 0, "正在获取内容列表...")

            videos = self._fetch_video_list(url, count)

            if not videos:
                self.root.after(0, self._log, "未获取到内容，请检查链接是否正确")
                self.root.after(0, self._update_progress, 0, "获取失败")
                return

            self.root.after(0, self._log, f"获取到 {len(videos)} 个内容，开始下载...")
            self.root.after(0, self._update_progress, 0, f"共 {len(videos)} 个")

            success = 0
            for i, video in enumerate(videos):
                idx = i + 1
                desc = video.get("desc", "")[:40]
                is_slide = self._is_slideshow(video)
                tag = "[图集]" if is_slide else "[视频]"
                self.root.after(0, self._log, f"[{idx}/{len(videos)}] {tag} {desc}...")
                self.root.after(0, self._update_progress,
                                (i / len(videos)) * 100,
                                f"[{idx}/{len(videos)}] {desc}")

                try:
                    if is_slide:
                        result = self._download_slideshow(video, folder, idx)
                    else:
                        result = self._download_video(video, folder, idx)
                    self.root.after(0, self._log, f"  完成: {result}")
                    success += 1
                except Exception as e:
                    self.root.after(0, self._log, f"  失败: {e}")

            self.root.after(0, self._update_progress, 100, f"完成: {success}/{len(videos)}")
            self.root.after(0, self._log, f"\n全部完成: {success}/{len(videos)}")
            self.root.after(0, lambda: messagebox.showinfo("完成", f"下载完成: {success}/{len(videos)}"))

        except Exception as e:
            self.root.after(0, self._log, f"错误: {e}")
            self.root.after(0, self._update_progress, 0, "发生错误")
            self.root.after(0, lambda: messagebox.showerror("错误", str(e)))
        finally:
            self.root.after(0, self._finish_download)

    def _fetch_video_list(self, url, count):
        from playwright.sync_api import sync_playwright

        video_data = []

        def handle_response(response):
            req_url = response.url
            if "aweme" in req_url and ("post" in req_url or "list" in req_url):
                try:
                    body = response.json()
                    if "aweme_list" in body:
                        video_data.extend(body["aweme_list"])
                except:
                    pass

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, channel="chrome")
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
            page = context.new_page()
            page.on("response", handle_response)

            page.goto(url, timeout=60000, wait_until="domcontentloaded")

            for i in range(20):
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(2000)
                if len(video_data) >= count:
                    break

            browser.close()

        # Deduplicate by aweme_id
        seen = set()
        unique = []
        for v in video_data:
            aid = v.get("aweme_id", "")
            if aid and aid not in seen:
                seen.add(aid)
                unique.append(v)

        return unique[:count]

    def _safe_name(self, desc, aweme_id, max_len=50):
        safe = re.sub(r'[\\/:*?"<>|\n\r]', "_", desc)[:max_len].strip("_")
        return safe if safe else aweme_id

    def _http_get(self, url, stream=False):
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://www.douyin.com/",
        }
        resp = requests.get(url, headers=headers, timeout=60, stream=stream)
        resp.raise_for_status()
        return resp

    def _download_file(self, url, filepath):
        resp = self._http_get(url, stream=True)
        with open(filepath, "wb") as f:
            for chunk in resp.iter_content(chunk_size=8192):
                f.write(chunk)

    def _pick_best_video_url(self, video):
        vid = video.get("video", {})

        # Try bit_rate for highest quality H.264
        bit_rate = vid.get("bit_rate", [])
        if bit_rate:
            h264_rates = [br for br in bit_rate
                          if "264" in br.get("gear_name", "")
                          or "h264" in br.get("gear_name", "")]
            if h264_rates:
                h264_rates.sort(key=lambda x: x.get("quality_type", 0), reverse=True)
                urls = h264_rates[0].get("play_addr", {}).get("url_list", [])
                if urls:
                    return urls[0]

            # Fallback: highest quality from bit_rate
            bit_rate.sort(key=lambda x: x.get("quality_type", 0), reverse=True)
            for br in bit_rate:
                urls = br.get("play_addr", {}).get("url_list", [])
                if urls and ".mp4" in urls[0]:
                    return urls[0]

        # Fallback to play_addr
        pa = vid.get("play_addr", {})
        urls = pa.get("url_list", [])
        if urls and ".mp3" not in urls[0]:
            return urls[0]

        # Try play_addr_h264
        for key in ["play_addr_h264", "play_addr_264"]:
            pa = vid.get(key, {})
            urls = pa.get("url_list", [])
            if urls:
                return urls[0]

        return None

    def _download_video(self, video, folder, idx):
        aweme_id = video.get("aweme_id", "unknown")
        desc = video.get("desc", "")

        play_url = self._pick_best_video_url(video)
        if not play_url:
            raise Exception("无视频下载地址")

        safe_desc = self._safe_name(desc, aweme_id)
        filename = f"{idx:02d}_{aweme_id}_{safe_desc}.mp4"
        filepath = os.path.join(folder, filename)

        self._download_file(play_url, filepath)
        size_mb = os.path.getsize(filepath) / 1024 / 1024
        return f"{size_mb:.1f} MB"

    def _download_slideshow(self, video, folder, idx):
        aweme_id = video.get("aweme_id", "unknown")
        desc = video.get("desc", "")
        images = video.get("images", [])
        vid = video.get("video", {})

        safe_desc = self._safe_name(desc, aweme_id)
        subfolder_name = f"{idx:02d}_{aweme_id}_{safe_desc}_图集"
        subfolder = os.path.join(folder, subfolder_name)
        os.makedirs(subfolder, exist_ok=True)

        downloaded = 0

        # Download images
        for i, img in enumerate(images):
            urls = img.get("url_list", [])
            if not urls:
                continue
            # Prefer jpeg, then webp, then first available
            img_url = urls[0]
            for u in urls:
                if ".jpeg" in u or ".jpg" in u:
                    img_url = u
                    break
                if ".webp" in u:
                    img_url = u

            ext = ".jpeg"
            if ".webp" in img_url:
                ext = ".webp"
            elif ".png" in img_url:
                ext = ".png"
            elif ".gif" in img_url:
                ext = ".gif"

            img_path = os.path.join(subfolder, f"{i+1:02d}{ext}")
            try:
                self._download_file(img_url, img_path)
                downloaded += 1
            except Exception:
                pass

        # Download background music
        pa = vid.get("play_addr", {})
        urls = pa.get("url_list", [])
        music_url = None
        if urls and ".mp3" in urls[0]:
            music_url = urls[0]
        else:
            # Try download_addr or other fields
            for key in ["download_addr", "play_addr"]:
                pa2 = vid.get(key, {})
                for u in pa2.get("url_list", []):
                    if ".mp3" in u:
                        music_url = u
                        break
                if music_url:
                    break

        if music_url:
            music_path = os.path.join(subfolder, "bgm.mp3")
            try:
                self._download_file(music_url, music_path)
            except Exception:
                pass

        return f"{downloaded} 张图片" + (" + 背景音乐" if music_url else "")

    def _finish_download(self):
        self.is_downloading = False
        self.btn_download.config(state=tk.NORMAL)


def main():
    root = tk.Tk()
    app = DouyinDownloader(root)
    root.mainloop()


if __name__ == "__main__":
    main()
