# -*- coding: utf-8 -*-
"""囧次元每日签到助手 —— 独立桌面窗口。

- 操作全部走 ADB，不需要把 MuMu 切到前台；
- 左栏显示程序自己的 ADB 实时预览；
- 任务成功后关闭 MuMu 全部实例、主程序及相关进程，并退出本程序。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path

import tkinter as tk
from tkinter import messagebox

from PIL import Image, ImageDraw, ImageFont, ImageTk

from jcy_core import Config, SignRunner, app_dir, AssistantError

BG = "#F2F5FB"
WHITE = "#FFFFFF"
BORDER = "#DDE5F1"
TEXT = "#152033"
MUTED = "#77849C"
PRIMARY = "#2E6BFF"
PRIMARY_DARK = "#2058E0"
PRIMARY_SOFT = "#EAF0FF"
SUCCESS = "#0E9F6E"
WARN = "#D97706"
ERROR = "#DC3545"
DARK = "#0B1424"
FONT = "Microsoft YaHei UI"


def _windows_dpi_aware() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _set_taskbar_identity() -> None:
    """让 Windows 任务栏按本程序自己的图标分组，而不是显示 Python 的图标。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Jcy.AutoSign.Assistant")
    except Exception:
        pass


def _pil_font(size: int, bold: bool = False):
    name = "msyhbd.ttc" if bold else "msyh.ttc"
    try:
        return ImageFont.truetype(str(Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / name), size)
    except Exception:
        try:
            return ImageFont.truetype("msyh.ttc", size)
        except Exception:
            return ImageFont.load_default()


def _rounded_rectangle(draw, box, radius, fill):
    draw.rounded_rectangle(box, radius=radius, fill=fill)


def make_icon(size: int = 64) -> Image.Image:
    image = Image.new("RGBA", (size * 4, size * 4), (0, 0, 0, 0))
    d = ImageDraw.Draw(image)
    _rounded_rectangle(d, (0, 0, size * 4 - 1, size * 4 - 1), 74, PRIMARY)
    # 一个白色对勾：象征每日签到完成
    w = 30
    d.line([(78, 164), (146, 220), (244, 104)], fill="#FFFFFF", width=w, joint="curve")
    return image.resize((size, size), Image.LANCZOS)


def load_app_icon(size: int) -> Image.Image:
    """优先使用随程序提供的原始图标，找不到时才回退到内置占位图标。"""
    candidates = [
        Path(__file__).resolve().parent / "assets" / "app_icon.png",
        app_dir() / "assets" / "app_icon.png",
    ]
    for path in candidates:
        try:
            if path.is_file():
                with Image.open(path) as im:
                    return im.convert("RGBA").resize((size, size), Image.LANCZOS)
        except Exception:
            continue
    return make_icon(size)


def make_placeholder(width: int, height: int) -> Image.Image:
    image = Image.new("RGB", (width, height))
    d = ImageDraw.Draw(image)
    top = (10, 20, 40)
    bottom = (20, 36, 67)
    for y in range(height):
        k = y / max(1, height - 1)
        c = tuple(int(top[i] + (bottom[i] - top[i]) * k) for i in range(3))
        d.line([(0, y), (width, y)], fill=c)
    # 很淡的装饰圆，模拟一块待命的屏幕
    for cx, cy, r, color in [
        (width * 0.88, height * 0.16, width * 0.38, "#132747"),
        (width * 0.08, height * 0.74, width * 0.34, "#10213D"),
        (width * 0.86, height * 0.88, width * 0.22, "#142746"),
    ]:
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color)
    cx, cy = width // 2, int(height * 0.33)
    rr = int(width * 0.145)
    d.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), fill="#1E407D")
    d.ellipse((cx - rr * 0.76, cy - rr * 0.76, cx + rr * 0.76, cy + rr * 0.76), fill="#2E6BFF")
    # 播放/预览三角形
    d.polygon([(cx - rr * 0.18, cy - rr * 0.30), (cx - rr * 0.18, cy + rr * 0.30), (cx + rr * 0.34, cy)], fill="#FFFFFF")
    f1 = _pil_font(int(width * 0.082), True)
    f2 = _pil_font(int(width * 0.043), False)
    text1 = "ADB 实时预览"
    text2 = "点击“开始自动签到”"
    text3 = "这里将显示 MuMu 的操作画面"
    for text, font, y, color in [
        (text1, f1, int(height * 0.49), "#EAF2FF"),
        (text2, f2, int(height * 0.56), "#AFC3E8"),
        (text3, f2, int(height * 0.61), "#8FA7D1"),
    ]:
        bbox = d.textbbox((0, 0), text, font=font)
        d.text(((width - (bbox[2] - bbox[0])) // 2, y), text, font=font, fill=color)
    f3 = _pil_font(int(width * 0.036), False)
    txt = "全部操作仅通过 ADB 完成 · 截图来自 MuMu"
    bbox = d.textbbox((0, 0), txt, font=f3)
    d.text(((width - (bbox[2] - bbox[0])) // 2, int(height * 0.93)), txt, font=f3, fill="#63799F")
    return image


def _btn_colors(button: tk.Button, bg, fg, hover, disabled_bg, disabled_fg):
    button.configure(
        bg=bg, fg=fg, activebackground=hover, activeforeground=fg,
        disabledforeground=disabled_fg, relief="flat", bd=0, highlightthickness=0,
        cursor="hand2", font=(FONT, 12, "bold"), padx=24, pady=10,
    )
    # tk.Button 的 disabled 背景不会自动变色，用 state 回调统一管理。



class SignApp:
    def __init__(self, root: tk.Tk, auto_start: bool = True, mode: str = "full"):
        self.root = root
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.cancel_event: threading.Event | None = None
        self.runner: SignRunner | None = None
        self.worker: threading.Thread | None = None
        self.running = False
        self._closing = False
        self._auto_exit_id = None
        self._auto_start_id = None
        self._placeholder = make_placeholder(360, 640)
        self._last_frame: Image.Image | None = None
        self._preview_photo = None
        self._preview_job = None
        self._progress = 0
        self._progress_pct = "0%"
        self._reported_success_hint = ""
        self._pending_exit = False

        self._setup_window(root)
        self._make_style_assets()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(70, self._poll_events)
        self.root.after(120, self._render_preview_initial)
        if auto_start and mode == "full":
            self._auto_start_id = self.root.after(900, self._auto_start)
        elif auto_start and mode == "check":
            self._auto_start_id = self.root.after(900, lambda: self.start_task("check"))

    # ------------------------------------------------------------------ window
    def _setup_window(self, root: tk.Tk) -> None:
        root.title("囧次元签到助手")
        root.configure(bg=BG)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w = min(1160, max(980, sw - 120))
        h = min(840, max(720, sh - 130))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - 10)
        root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        root.minsize(min(1060, w), min(780, h))
        self.root = root
        try:
            ico = Path(__file__).resolve().parent / "assets" / "app_icon.ico"
            if not ico.is_file():
                ico = app_dir() / "assets" / "app_icon.ico"
            if ico.is_file():
                # 直接使用用户提供的原始囧次元图标（不改图、不加字）。
                root.iconbitmap(default=str(ico))
        except Exception:
            pass
        try:
            self.icon = ImageTk.PhotoImage(load_app_icon(64))
            root.iconphoto(True, self.icon)
        except Exception:
            pass

    def _make_style_assets(self) -> None:
        self.logo_photo = ImageTk.PhotoImage(load_app_icon(46))
        self.small_logo = ImageTk.PhotoImage(load_app_icon(22))

    # -------------------------------------------------------------------- UI
    def _build_ui(self) -> None:
        outer = tk.Frame(self.root, bg=BG)
        outer.pack(fill="both", expand=True, padx=24, pady=18)

        # ---------------- header ----------------
        header = tk.Frame(outer, bg=BG, height=64)
        header.pack(fill="x")
        header.pack_propagate(False)
        tk.Label(header, image=self.logo_photo, bg=BG).pack(side="left", padx=(0, 12))
        title_box = tk.Frame(header, bg=BG)
        title_box.pack(side="left", fill="y", pady=7)
        tk.Label(title_box, text="囧次元每日签到助手", font=(FONT, 19, "bold"), fg=TEXT, bg=BG).pack(anchor="w")
        tk.Label(title_box, text="MuMu 模拟器  ·  ADB 自动任务", font=(FONT, 9), fg=MUTED, bg=BG).pack(anchor="w")
        right_header = tk.Frame(header, bg=BG)
        right_header.pack(side="right")
        tk.Label(right_header, text="●  仅本机 ADB", font=(FONT, 9), fg=SUCCESS, bg=BG).pack(side="right", padx=(10, 0))
        tk.Label(right_header, text="本地运行", font=(FONT, 9), fg=MUTED, bg=BG).pack(side="right")
        tk.Label(right_header, image=self.small_logo, bg=BG).pack(side="right", padx=(0, 7))

        # ---------------- body ----------------
        body = tk.Frame(outer, bg=BG)
        body.pack(fill="both", expand=True, pady=(12, 0))
        body.grid_columnconfigure(0, minsize=390, weight=0)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        preview_card = tk.Frame(body, bg=WHITE, highlightbackground=BORDER, highlightthickness=1)
        preview_card.grid(row=0, column=0, sticky="nsew", padx=(0, 18))
        preview_card.grid_columnconfigure(0, weight=1)
        preview_card.grid_rowconfigure(1, weight=1)
        phead = tk.Frame(preview_card, bg=WHITE)
        phead.grid(row=0, column=0, sticky="ew", padx=15, pady=(10, 8))
        tk.Label(phead, text="模拟器实时预览", font=(FONT, 11, "bold"), fg=TEXT, bg=WHITE).pack(side="left")
        self.preview_meta = tk.Label(phead, text="ADB · 1080×1920", font=(FONT, 8), fg=MUTED, bg="#F1F4FA", padx=8, pady=2)
        self.preview_meta.pack(side="right")
        self.preview_label = tk.Label(preview_card, bg=DARK, bd=0, highlightthickness=0)
        self.preview_label.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        self.preview_label.bind("<Configure>", self._on_preview_resize)

        right = tk.Frame(body, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")

        # ---------------- progress hero ----------------
        self.hero = tk.Frame(right, bg=PRIMARY, padx=20, pady=13)
        self.hero.pack(fill="x")
        hero_top = tk.Frame(self.hero, bg=PRIMARY)
        hero_top.pack(fill="x")
        tk.Label(hero_top, text="当前进度", font=(FONT, 9), fg="#D6E4FF", bg=PRIMARY).pack(side="left")
        self.percent_label = tk.Label(hero_top, text="0%", font=(FONT, 10, "bold"), fg="#FFFFFF", bg=PRIMARY)
        self.percent_label.pack(side="right")
        self.status_var = tk.StringVar(value="准备就绪")
        self.status_label = tk.Label(self.hero, textvariable=self.status_var, font=(FONT, 18, "bold"),
                                     fg="#FFFFFF", bg=PRIMARY, anchor="w")
        self.status_label.pack(fill="x", pady=(4, 8))
        self.progress_canvas = tk.Canvas(self.hero, height=7, bg="#5C8AF4", highlightthickness=0, bd=0)
        self.progress_canvas.pack(fill="x")
        self.progress_canvas.bind("<Configure>", lambda e: self._draw_progress())

        # ---------------- state card ----------------
        state_card = tk.Frame(right, bg=WHITE, highlightbackground=BORDER, highlightthickness=1)
        state_card.pack(fill="x", pady=(12, 0))
        state_inner = tk.Frame(state_card, bg=WHITE)
        state_inner.pack(fill="x", padx=20, pady=13)
        metrics = tk.Frame(state_inner, bg=WHITE)
        metrics.pack(fill="x")
        coin_box = tk.Frame(metrics, bg=WHITE)
        coin_box.pack(side="left")
        tk.Label(coin_box, text="我的金币", font=(FONT, 9), fg=MUTED, bg=WHITE).pack(anchor="w")
        self.coin_label = tk.Label(coin_box, text="—", font=(FONT, 25, "bold"), fg="#D68A0B", bg=WHITE)
        self.coin_label.pack(anchor="w")
        tk.Frame(metrics, bg=BORDER, width=1, height=52).pack(side="left", fill="y", padx=24, pady=3)
        today_box = tk.Frame(metrics, bg=WHITE)
        today_box.pack(side="left", fill="both", expand=True)
        tk.Label(today_box, text="今日签到", font=(FONT, 9), fg=MUTED, bg=WHITE).pack(anchor="w")
        self.today_label = tk.Label(today_box, text="待检测", font=(FONT, 18, "bold"), fg=TEXT, bg=WHITE)
        self.today_label.pack(anchor="w", pady=(2, 0))
        self.state_label = tk.Label(state_inner, text="等待读取任务页状态", font=(FONT, 9),
                                    fg=MUTED, bg=WHITE, anchor="w", justify="left")
        self.state_label.pack(fill="x", pady=(8, 0))

        # ---------------- controls ----------------
        control_card = tk.Frame(right, bg=WHITE, highlightbackground=BORDER, highlightthickness=1)
        control_card.pack(fill="x", pady=(12, 0))
        ctrl = tk.Frame(control_card, bg=WHITE)
        ctrl.pack(fill="x", padx=18, pady=12)
        self.start_btn = tk.Button(ctrl, text="开始自动签到", command=self._start_clicked)
        _btn_colors(self.start_btn, PRIMARY, "#FFFFFF", "#1F55D5", "#C7D3EA", "#F3F6FC")
        self.start_btn.pack(side="left")
        self.stop_btn = tk.Button(ctrl, text="停止", command=self.stop_task)
        _btn_colors(self.stop_btn, "#FDECEF", "#C92A3C", "#FAD8DE", "#EEF1F6", "#9AA6B8")
        self.stop_btn.configure(padx=19, font=(FONT, 11, "bold"))
        self.stop_btn.pack(side="left", padx=(10, 0))
        self._set_buttons(False)
        info = tk.Frame(ctrl, bg=WHITE)
        info.pack(side="right", pady=2)
        tk.Label(info, text="✓ 完成即退出 MuMu 全部进程和本程序", font=(FONT, 9), fg=SUCCESS, bg=WHITE).pack(anchor="e")
        cfg = Config.load()
        tk.Label(info, text="实例 %d  ·  %s" % (cfg.device_index, cfg.serial), font=(FONT, 8), fg=MUTED, bg=WHITE).pack(anchor="e")

        # ---------------- log ----------------
        log_card = tk.Frame(right, bg=WHITE, highlightbackground=BORDER, highlightthickness=1)
        log_card.pack(fill="both", expand=True, pady=(12, 0))
        log_head = tk.Frame(log_card, bg=WHITE)
        log_head.pack(fill="x", padx=15, pady=(9, 6))
        tk.Label(log_head, text="运行日志", font=(FONT, 10, "bold"), fg=TEXT, bg=WHITE).pack(side="left")
        tk.Label(log_head, text="实时流程", font=(FONT, 8), fg=MUTED, bg=WHITE).pack(side="right")
        log_body = tk.Frame(log_card, bg=DARK, highlightthickness=0)
        log_body.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        self.log_text = tk.Text(log_body, bg=DARK, fg="#CCD7EA", insertbackground="#FFFFFF", relief="flat",
                                borderwidth=0, highlightthickness=0, wrap="word", font=("Consolas", 9),
                                padx=10, pady=8, spacing1=2, spacing3=2, state="disabled", height=9)
        scroll = tk.Scrollbar(log_body, command=self.log_text.yview, bg=DARK, troughcolor=DARK, bd=0, width=8)
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.tag_configure("info", foreground="#C9D5E8")
        self.log_text.tag_configure("debug", foreground="#6F84A3")
        self.log_text.tag_configure("warn", foreground="#FBBB52")
        self.log_text.tag_configure("error", foreground="#FA8383")
        self.log_text.tag_configure("success", foreground="#5ED7A3")
        self._append_log("助手已打开。点击“开始自动签到”即可执行全自动任务。", "info")
        self._append_log("提示：MuMu 会被置于后台，所有画面通过左侧 ADB 预览查看。", "debug")

    # ------------------------------------------------------------------ preview
    def _render_preview_initial(self) -> None:
        self._on_preview_resize()

    def _on_preview_resize(self, event=None) -> None:
        if self._preview_job is not None:
            try:
                self.root.after_cancel(self._preview_job)
            except Exception:
                pass
        self._preview_job = self.root.after(90, self._render_preview)

    def _render_preview(self) -> None:
        self._preview_job = None
        if self._closing:
            return
        w = self.preview_label.winfo_width()
        h = self.preview_label.winfo_height()
        if w < 30 or h < 30:
            return
        src = self._last_frame if self._last_frame is not None else self._placeholder
        sw, sh = src.size
        scale = min(w / max(1, sw), h / max(1, sh))
        tw, th = max(1, int(sw * scale)), max(1, int(sh * scale))
        if self._last_frame is None:
            # 占位图按预览区尺寸重绘，文字更清晰。
            placeholder = make_placeholder(tw, th)
            shown = placeholder
        else:
            shown = src.resize((tw, th), Image.LANCZOS)
        try:
            photo = ImageTk.PhotoImage(shown)
            self._preview_photo = photo
            self.preview_label.configure(image=photo, text="")
        except Exception:
            pass

    def _show_preview_image(self, image) -> None:
        if image is None:
            return
        try:
            self._last_frame = image.convert("RGB").copy()
        except Exception:
            return
        # 截图直接来自 ADB，不依赖桌面上的 MuMu 窗口是否可见。
        self._render_preview()

    def _show_screenshot_path(self, path: str) -> None:
        try:
            with Image.open(path) as im:
                self._last_frame = im.convert("RGB").copy()
            self._render_preview()
        except Exception:
            pass

    # ------------------------------------------------------------------ status
    def _draw_progress(self) -> None:
        try:
            w = max(1, self.progress_canvas.winfo_width())
            self.progress_canvas.delete("all")
            self.progress_canvas.create_rectangle(0, 0, w, 8, fill="#5C8AF4", outline="")
            fill_w = int(w * max(0, min(100, self._progress)) / 100.0)
            if fill_w > 0:
                self.progress_canvas.create_rectangle(0, 0, fill_w, 8, fill="#FFFFFF", outline="")
        except Exception:
            pass

    def _set_status(self, text: str) -> None:
        self.status_var.set(text)
        if any(key in text for key in ("准备自动关闭", "正在关闭 MuMu", "已关闭 MuMu")):
            try:
                self.stop_btn.configure(state="disabled", bg="#EEF1F6", fg="#9AA6B8", cursor="arrow")
            except Exception:
                pass
        val = 0
        rules = [
            ("已关闭 MuMu", 100), ("今日签到完成", 100), ("检测完成", 100),
            ("正在关闭 MuMu", 98), ("准备自动关闭", 96),
            ("验证到账", 93), ("确认翻倍奖励到账", 88),
            ("观看翻倍广告", 68), ("广告追踪", 66), ("加载本地广告识别模型", 60),
            ("进行每日翻倍", 55), ("普通签到成功", 46), ("检查普通签到", 36),
            ("打开任务中心", 22), ("等待 MuMu", 12), ("启动 MuMu", 8),
            ("连接 MuMu ADB", 4), ("准备启动", 2),
        ]
        for key, number in rules:
            if key in text:
                val = number
                break
        if val:
            self._progress = max(self._progress, val)
            self.percent_label.configure(text="%d%%" % self._progress)
            self._draw_progress()

    def _apply_state_event(self, title: str, value: str) -> None:
        if title == "金币":
            v = value.strip()
            if v.startswith("金币"):
                v = v[2:].strip()
            self.coin_label.configure(text=v or "—")
        elif title == "今日":
            self.today_label.configure(text=value)
            if "已完成" in value:
                self.today_label.configure(fg=SUCCESS)
            elif "待翻倍" in value:
                self.today_label.configure(fg=WARN)
            elif "未签到" in value:
                self.today_label.configure(fg=ERROR)
            else:
                self.today_label.configure(fg=TEXT)
        elif title == "状态":
            self.state_label.configure(text=value)

    def _append_log(self, text: str, level: str = "info") -> None:
        if not text:
            return
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", text.rstrip() + "\n", level)
            # 限制日志控件内存，只保留最后 600 行。
            count = int(self.log_text.index("end-1c").split(".")[0])
            if count > 700:
                self.log_text.delete("1.0", "%d.0" % (count - 600))
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass

    # ------------------------------------------------------------------ actions
    def _set_buttons(self, running: bool) -> None:
        self.running = running
        if running:
            self.start_btn.configure(state="disabled", bg="#C7D3EA", fg="#F3F6FC", cursor="arrow")
            self.stop_btn.configure(state="normal", bg="#FDECEF", fg="#C92A3C", cursor="hand2")
        else:
            self.start_btn.configure(state="normal", bg=PRIMARY, fg="#FFFFFF", cursor="hand2")
            self.stop_btn.configure(state="disabled", bg="#EEF1F6", fg="#9AA6B8", cursor="arrow")

    def _start_clicked(self) -> None:
        self.start_task("full")

    def _auto_start(self) -> None:
        self._auto_start_id = None
        if not self.running and not self._closing:
            self.start_task("full")

    def start_task(self, mode: str = "full") -> None:
        if self.running or self._closing or self._pending_exit:
            return
        if self._auto_start_id is not None:
            try:
                self.root.after_cancel(self._auto_start_id)
            except Exception:
                pass
            self._auto_start_id = None
        if self._auto_exit_id is not None:
            try:
                self.root.after_cancel(self._auto_exit_id)
            except Exception:
                pass
            self._auto_exit_id = None
        self._progress = 0
        self.percent_label.configure(text="0%")
        self._set_status("准备启动")
        self._draw_progress()
        self.coin_label.configure(text="—")
        self.today_label.configure(text="检测中…", fg=TEXT)
        self.state_label.configure(text="正在连接模拟器，请稍候…")
        try:
            cfg = Config.load()
            cfg.auto_shutdown = True  # 本桌面软件按需求在成功后自动收尾
            self.cancel_event = threading.Event()
            self.runner = SignRunner(cfg, on_event=self._queue_event, cancel_event=self.cancel_event)
            self._set_buttons(True)
            self._append_log("开始任务…", "info")
            self.worker = threading.Thread(target=self._work, args=(mode,), name="jcy-sign-worker", daemon=True)
            self.worker.start()
        except Exception as exc:
            self._set_buttons(False)
            self._set_status("初始化失败")
            self._append_log("初始化失败：%s" % exc, "error")
            try:
                messagebox.showerror("囧次元签到助手", "程序初始化失败：\n%s" % exc, parent=self.root)
            except Exception:
                pass

    def _queue_event(self, kind: str, payload: dict) -> None:
        self.events.put((kind, payload))

    def _work(self, mode: str) -> None:
        report = None
        try:
            report = self.runner.run(mode) if self.runner is not None else None
        except BaseException as exc:
            report = {"ok": False, "mode": mode, "message": "后台任务异常：%s: %s" % (type(exc).__name__, exc),
                      "will_exit": False, "coin_after": None, "normal_done": False, "double_done": False}
        self.events.put(("done", report or {"ok": False, "message": "任务意外结束", "will_exit": False, "mode": mode}))

    def stop_task(self) -> None:
        if not self.running or self.cancel_event is None:
            return
        self.cancel_event.set()
        self._set_status("正在停止…")
        try:
            self.stop_btn.configure(state="disabled", bg="#EEF1F6", fg="#9AA6B8", cursor="arrow")
        except Exception:
            pass
        self._append_log("已请求停止，正在等待当前小步骤结束…", "warn")

    # ------------------------------------------------------------------ events
    def _poll_events(self) -> None:
        if self._closing:
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self._append_log(payload.get("text", ""), payload.get("level", "info"))
                elif kind == "status":
                    self._set_status(payload.get("text", ""))
                elif kind == "state":
                    self._apply_state_event(payload.get("title", ""), payload.get("value", ""))
                elif kind == "preview":
                    self._show_preview_image(payload.get("image"))
                elif kind == "screenshot":
                    self._show_screenshot_path(payload.get("path", ""))
                elif kind == "done":
                    self._on_done(payload)
        except queue.Empty:
            pass
        except Exception:
            traceback.print_exc()
        if not self._closing:
            self.root.after(65, self._poll_events)

    def _on_done(self, report: dict) -> None:
        self.running = False
        self._set_buttons(False)
        if report.get("ok"):
            self._progress = 100
            self.percent_label.configure(text="100%")
            self._draw_progress()
            if report.get("mode") == "check":
                self._set_status("检测完成")
                self._append_log("检测完成：" + report.get("message", ""), "success")
                return
            self._append_log("签到任务完成：" + report.get("message", ""), "success")
            if report.get("will_exit"):
                self._pending_exit = True
                self._set_status("今日签到完成，程序即将退出")
                try:
                    self.start_btn.configure(state="disabled", bg="#C7D3EA", fg="#F3F6FC", cursor="arrow")
                    self.stop_btn.configure(state="disabled", bg="#EEF1F6", fg="#9AA6B8", cursor="arrow")
                except Exception:
                    pass
                # 留一小段时间让用户看到绿色结果；随后关闭独立窗口，进程自然退出。
                self._auto_exit_id = self.root.after(1700, self._close_now)
            else:
                reason = report.get("shutdown_message") or "未执行自动关闭"
                self._set_status("签到完成 · MuMu 未关闭")
                self._append_log("提示：签到成功，但未自动关闭 MuMu：%s" % reason, "warn")
                self.start_btn.configure(state="normal", bg=PRIMARY, fg="#FFFFFF", cursor="hand2")
        else:
            msg = report.get("message") or "任务未完成"
            self._set_status("已停止" if "已手动停止" in msg else "任务未完成，请查看日志")
            self._append_log("任务结束：" + msg, "warn" if "已手动停止" in msg else "error")
            self.start_btn.configure(state="normal", bg=PRIMARY, fg="#FFFFFF", cursor="hand2")

    def _close_now(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self.root.quit()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def _on_close(self) -> None:
        if self._closing:
            return
        if self.running:
            if not messagebox.askyesno("囧次元签到助手", "任务还在进行中，停止任务并退出吗？", parent=self.root):
                return
            if self.cancel_event is not None:
                self.cancel_event.set()
            self._closing = True
            self.root.after(250, self._force_close)
            return
        self._close_now()

    def _force_close(self) -> None:
        try:
            self.root.quit()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass


def _ocr_selftest(image_path: str, result_path: str) -> int:
    """开发验收用：验证打包后的本地 OCR 仍能识别倒计时和返回入口。"""
    from jcy_vision import AdOcr, countdown_from_hits, find_return_to_ad, return_box, top_box

    with Image.open(image_path) as source:
        image = source.convert("RGB")
    ocr = AdOcr()
    countdown = countdown_from_hits(ocr.read(image, top_box(image.width, image.height)))
    returned = find_return_to_ad(ocr.read(image, return_box(image.width, image.height)))
    result = {
        "countdown_active": bool(countdown.active),
        "countdown_seconds": countdown.seconds,
        "countdown_text": countdown.text,
        "return_entry_found": bool(returned),
        "return_text": returned.text if returned is not None else "",
    }
    Path(result_path).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if result["countdown_active"] and result["return_entry_found"] else 2


def main(argv=None) -> int:
    _windows_dpi_aware()
    _set_taskbar_identity()
    parser = argparse.ArgumentParser(description="囧次元每日签到助手（MuMu ADB 桌面版）")
    parser.add_argument("--manual", action="store_true", help="打开窗口后不自动开始，等待点击按钮")
    parser.add_argument("--check", action="store_true", help="只读检测模式（不签到、不关闭模拟器）")
    parser.add_argument("--ocr-selftest", nargs=2, metavar=("IMAGE", "RESULT"),
                        help="开发验收：对截图做本地 OCR 并把结果写入 JSON 文件后退出")
    args = parser.parse_args(argv)
    if args.ocr_selftest:
        return _ocr_selftest(args.ocr_selftest[0], args.ocr_selftest[1])
    root = tk.Tk()
    auto = not args.manual
    app = SignApp(root, auto_start=auto, mode="check" if args.check else "full")
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
