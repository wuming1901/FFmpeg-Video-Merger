# -*- coding: utf-8 -*-
"""
FFmpeg 视频合并工具（Tkinter GUI）

功能：
1. 选择一个输入文件夹，自动识别其中的视频文件；
2. 按文件名自然排序（例如 001、002、010 或 1、2、10）；
3. 合并前最多预览 100 个文件：前 80 个 + 最后 20 个；
4. 输出文件名、输出文件夹均可修改，默认使用输入文件夹名 + 第一个视频的扩展名；
5. 调用 FFmpeg concat demuxer 合并；默认视频和音频都流复制（-c copy），不重新编码；
6. 可选“重编码音频”：只重编码音频参数不一致的文件；统一后最终合并直接流复制音频，不再二次编码；视频始终流复制；
7. 在界面中实时显示 FFmpeg 日志；
8. 重复选择同一文件夹时，会自动排除与默认输出同名的旧合并结果。

启动：直接双击本文件（.pyw，不显示黑色命令行窗口）。
注意：本文件不要写 #! 开头的 shebang，否则 pyw.exe 可能改用带控制台的
python.exe 来运行，从而重新出现黑框。
依赖：Python 3 自带的 tkinter；同目录下的 ffmpeg.exe（或 PATH 中的 ffmpeg）。
"""

from __future__ import annotations

import glob
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import uuid
from collections import Counter
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText


APP_TITLE = "FFmpeg 视频合并工具"
PREVIEW_HEAD = 80
PREVIEW_TAIL = 20
PREVIEW_MAX = PREVIEW_HEAD + PREVIEW_TAIL
PREVIEW_VISIBLE_ROWS = 14
FFMPEG_NAME = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 常见视频扩展名（小写）。
VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mkv", ".mov", ".avi", ".flv", ".wmv", ".webm",
    ".ts", ".m2ts", ".mts", ".mpg", ".mpeg", ".mpe", ".vob", ".3gp",
    ".3g2", ".ogv", ".rm", ".rmvb", ".asf", ".divx", ".f4v", ".mxf",
}

# Windows 文件名中不允许的字符（也避免用户输入路径分隔符）。
INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_WINDOWS_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

# 本工具生成的临时输出文件前缀；重新扫描文件夹时忽略它们。
TEMP_PREFIX = ".vmerge_"


class MergeCancelled(Exception):
    """用户取消了合并。"""


def enable_windows_dpi_awareness() -> None:
    """让 Tkinter 在高 DPI 的 Windows 上保持清晰。"""
    if os.name != "nt":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def clean_user_path(text: str) -> str:
    """清理用户粘贴的路径：去首尾空白、成对引号，并展开环境变量。"""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return os.path.expandvars(os.path.expanduser(text))


def natural_key(text: str) -> Tuple[Tuple[Tuple[int, object], ...], str]:
    """
    自然排序键。

    例如：
        clip1 < clip2 < clip10
        ep001 < ep002 < ep010
    没有数字的文件名按不区分大小写的普通字符串排序。
    """
    chunks = re.split(r"(\d+)", text.casefold())
    key: List[Tuple[int, object]] = []
    for chunk in chunks:
        if not chunk:
            continue
        if chunk.isdigit():
            key.append((0, int(chunk)))
        else:
            key.append((1, chunk))
    return tuple(key), text.casefold()


def sort_video_files(files: Iterable[Path]) -> List[Path]:
    return sorted(files, key=lambda p: natural_key(p.name))


def scan_video_files(folder: Path) -> List[Path]:
    """扫描文件夹顶层，返回按文件名自然排序的视频文件。"""
    files: List[Path] = []
    for entry in folder.iterdir():
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        if entry.name.startswith(TEMP_PREFIX):
            continue
        if entry.suffix.lower() in VIDEO_EXTENSIONS:
            files.append(entry)
    return sort_video_files(files)


def default_output_extension(files: Iterable[Path]) -> str:
    """默认使用第一个视频的扩展名，尽量保证流复制时容器兼容。"""
    for file in files:
        suffix = file.suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            return suffix
    return ".mp4"


def ffconcat_quote(path: Path) -> str:
    """为 FFmpeg concat 列表生成安全的单引号路径。"""
    text = str(path).replace("\\", "/")
    # concat 解析器中，单引号内部不能再转义；用 '\'' 的方式拼接。
    text = text.replace("'", "'\\''")
    return f"'{text}'"


def format_command(cmd: List[str]) -> str:
    """仅用于界面日志展示命令。"""
    return subprocess.list2cmdline(cmd)


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def paths_equal(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def check_directory_writable(folder: Path) -> None:
    """在输出目录实际创建并删除一个探针文件，提前发现权限/只读问题。"""
    probe = folder / f"{TEMP_PREFIX}write_test_{uuid.uuid4().hex[:10]}.tmp"
    try:
        with probe.open("xb") as handle:
            handle.write(b"test")
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass


def find_ffmpeg(script_dir: Path) -> Optional[Path]:
    """按优先级查找 FFmpeg。"""
    candidates: List[Path] = []

    env_path = os.environ.get("FFMPEG_PATH", "").strip()
    if env_path:
        env_candidate = Path(clean_user_path(env_path))
        if env_candidate.is_dir():
            env_candidate = env_candidate / FFMPEG_NAME
        candidates.append(env_candidate)

    candidates.extend([
        script_dir / FFMPEG_NAME,
        script_dir / "ffmpeg" / FFMPEG_NAME,
        Path.cwd() / FFMPEG_NAME,
        Path.cwd() / "ffmpeg" / FFMPEG_NAME,
    ])

    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue

    found = shutil.which("ffmpeg")
    if found:
        return Path(found).resolve()
    return None


def ffmpeg_has_encoder(ffmpeg: Path, name: str) -> bool:
    try:
        proc = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-encoders"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError:
        return False
    output = proc.stdout or ""
    return bool(re.search(rf"^\s*A\S*\s+{re.escape(name)}\b", output, re.MULTILINE))


def ffmpeg_has_filter(ffmpeg: Path, name: str) -> bool:
    try:
        proc = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-filters"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError:
        return False
    output = proc.stdout or ""
    return bool(re.search(rf"^\s*\S*\s+{re.escape(name)}\b", output, re.MULTILINE))


def choose_audio_encoder(ffmpeg: Optional[Path]) -> Optional[str]:
    """选择可用的音频编码器：优先 AAC，其次 AC3/EAC3。"""
    if ffmpeg is None or not ffmpeg.is_file():
        return None
    for name in ("aac", "ac3", "eac3"):
        if ffmpeg_has_encoder(ffmpeg, name):
            return name
    return None


def find_full_ffmpeg(script_dir: Path, current: Optional[Path]) -> Optional[Path]:
    """查找带 AAC 编码器和重采样滤镜的完整版 FFmpeg。"""
    candidates: List[Path] = []

    env_path = os.environ.get("FFMPEG_FULL_PATH", "").strip()
    if env_path:
        candidate = Path(clean_user_path(env_path))
        if candidate.is_dir():
            candidate = candidate / FFMPEG_NAME
        candidates.append(candidate)

    candidates.extend([
        script_dir / "ffmpeg_full.exe",
        script_dir / "ffmpeg_full" / FFMPEG_NAME,
    ])

    patterns = [
        r"D:\Program Files\红果短剧*\resources\bin\ffmpeg.exe",
        r"C:\Program Files\红果短剧*\resources\bin\ffmpeg.exe",
        r"C:\Program Files\FormatFactory\ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
    ]
    for pattern in patterns:
        candidates.extend(Path(item) for item in glob.glob(pattern))

    found = shutil.which("ffmpeg")
    if found:
        candidates.append(Path(found))
    if current is not None:
        candidates.append(current)

    seen = set()
    for candidate in candidates:
        key = os.path.normcase(os.path.abspath(str(candidate)))
        if key in seen:
            continue
        seen.add(key)
        try:
            if not candidate.is_file():
                continue
        except OSError:
            continue
        if ffmpeg_has_encoder(candidate, "aac") and ffmpeg_has_filter(candidate, "aresample"):
            return candidate.resolve()
    return None


def find_ffprobe(ffmpeg_path: Optional[Path]) -> Optional[Path]:
    if ffmpeg_path is not None:
        probe_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
        candidate = ffmpeg_path.with_name(probe_name)
        if candidate.is_file():
            return candidate.resolve()
    found = shutil.which("ffprobe")
    if found:
        return Path(found).resolve()
    return None


def probe_audio_signature(
    ffprobe: Optional[Path], input_path: Path
) -> Optional[Tuple[str, str, int, int]]:
    """返回 (codec, profile, sample_rate, channels)；没有音频流返回 None。"""
    if ffprobe is None:
        raise RuntimeError("找不到 ffprobe，无法检查音频参数。")
    cmd = [
        str(ffprobe),
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,profile,sample_rate,channels",
        "-of", "json",
        str(input_path),
    ]
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"无法检查音频参数：{input_path}\n{proc.stderr.strip()}")
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe 输出无法解析：{input_path}") from exc
    streams = data.get("streams") or []
    if not streams:
        return None
    stream = streams[0]
    return (
        str(stream.get("codec_name") or "").lower(),
        str(stream.get("profile") or "").lower(),
        int(stream.get("sample_rate") or 0),
        int(stream.get("channels") or 0),
    )


def choose_audio_target(
    signatures: Iterable[Optional[Tuple[str, str, int, int]]]
) -> Optional[Tuple[str, str, int, int]]:
    """以多数文件的采样率/声道为目标，编码统一为 AAC LC。"""
    valid = [sig for sig in signatures if sig is not None]
    if not valid:
        return None
    majority = Counter(valid).most_common(1)[0][0]
    return ("aac", "lc", majority[2] or 44100, majority[3] or 2)


def open_folder(folder: Path) -> None:
    """在系统文件管理器中打开文件夹。"""
    if os.name == "nt":
        os.startfile(str(folder))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


class VideoMergeApp:
    def __init__(self, root: tk.Tk, ffmpeg_path: Optional[Path]) -> None:
        self.root = root
        self.ffmpeg_path = ffmpeg_path
        self.ffmpeg_full_path = find_full_ffmpeg(
            Path(__file__).resolve().parent, ffmpeg_path
        )
        self.ffprobe_path = find_ffprobe(self.ffmpeg_full_path or ffmpeg_path)
        self.audio_encoder = choose_audio_encoder(
            self.ffmpeg_full_path or ffmpeg_path
        )

        self.files: List[Path] = []
        self.input_dir: Optional[Path] = None
        self.last_output_dir: Optional[Path] = None

        self.running = False
        self.close_when_done = False
        self.process: Optional[subprocess.Popen] = None
        self.cancel_event = threading.Event()
        self.queue: "queue.Queue[Tuple[str, object]]" = queue.Queue()
        self.poll_after_id: Optional[str] = None

        self.input_var = tk.StringVar()
        self.scan_info_var = tk.StringVar(value="请选择包含视频的文件夹")
        self.output_name_var = tk.StringVar()
        self.output_dir_var = tk.StringVar()
        self.output_path_var = tk.StringVar(value="输出文件：尚未设置")
        self.reencode_audio_var = tk.BooleanVar(value=False)
        if self.audio_encoder:
            audio_source = "（完整版）" if self.ffmpeg_full_path and self.audio_encoder == "aac" else ""
            audio_hint = f"当前音频编码：{self.audio_encoder.upper()}{audio_source}"
        else:
            audio_hint = "当前 FFmpeg 无可用 AAC/AC3 编码器"
        self.audio_hint_var = tk.StringVar(value=audio_hint)
        self.status_var = tk.StringVar(value="就绪")
        self.ffmpeg_var = tk.StringVar(
            value=f"FFmpeg：{ffmpeg_path}" if ffmpeg_path else "FFmpeg：未找到 ffmpeg.exe"
        )

        self._setup_fonts()
        self._build_ui()
        self._bind_events()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_queue)

        if ffmpeg_path is None:
            self.root.after(250, self._warn_missing_ffmpeg)

    # ------------------------------------------------------------------ UI
    def _setup_fonts(self) -> None:
        if os.name == "nt":
            family = "Microsoft YaHei UI"
        else:
            family = tkfont.nametofont("TkDefaultFont").actual("family")

        for name in (
            "TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
            "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont",
        ):
            try:
                tkfont.nametofont(name).configure(family=family, size=10)
            except tk.TclError:
                pass

        style = ttk.Style(self.root)
        if os.name == "nt":
            try:
                style.theme_use("vista")
            except tk.TclError:
                pass

        style.configure("Title.TLabel", font=(family, 15, "bold"))
        style.configure("Hint.TLabel", foreground="#64748b")
        style.configure("Footer.TLabel", foreground="#64748b", font=(family, 9))
        style.configure("Treeview", rowheight=20)
        style.configure("Treeview.Heading", font=(family, 9, "bold"))
        style.configure("Accent.TButton", font=(family, 10, "bold"))

    def _build_ui(self) -> None:
        self.root.title(APP_TITLE)
        self.root.geometry("940x980")
        self.root.minsize(780, 700)

        main = ttk.Frame(self.root, padding=12)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(5, weight=1)

        # 标题
        header = ttk.Frame(main)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(header, text="FFmpeg 视频合并工具", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            header,
            text="选择文件夹 → 预览排序 → 设置输出 → 流复制合并（不重新编码）",
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(2, 0))

        # 1. 输入文件夹
        input_frame = ttk.LabelFrame(main, text="1. 输入文件夹", padding=(10, 8))
        input_frame.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        input_frame.columnconfigure(1, weight=1)

        ttk.Label(input_frame, text="文件夹：").grid(row=0, column=0, sticky="w")
        self.input_entry = ttk.Entry(input_frame, textvariable=self.input_var)
        self.input_entry.grid(row=0, column=1, sticky="ew", padx=(6, 8))
        ttk.Button(input_frame, text="选择文件夹…", command=self.choose_input_folder).grid(
            row=0, column=2, sticky="ew"
        )
        ttk.Button(input_frame, text="刷新", command=self.refresh_sources).grid(
            row=0, column=3, sticky="ew", padx=(6, 0)
        )
        ttk.Label(
            input_frame,
            textvariable=self.scan_info_var,
            style="Hint.TLabel",
        ).grid(row=1, column=0, columnspan=4, sticky="w", pady=(8, 0))

        # 2. 预览
        preview_frame = ttk.LabelFrame(
            main, text="2. 合并顺序预览（按文件名自然排序，最多 100 个：前 80 + 后 20）",
            padding=(10, 8),
        )
        preview_frame.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        preview_frame.columnconfigure(0, weight=1)

        self.preview_tree = ttk.Treeview(
            preview_frame,
            columns=("order", "name", "size"),
            show="headings",
            height=PREVIEW_VISIBLE_ROWS,
            selectmode="none",
        )
        self.preview_tree.heading("order", text="顺序")
        self.preview_tree.heading("name", text="文件名")
        self.preview_tree.heading("size", text="大小")
        self.preview_tree.column("order", width=60, anchor="center", stretch=False)
        self.preview_tree.column("name", width=560, anchor="w")
        self.preview_tree.column("size", width=110, anchor="e", stretch=False)
        self.preview_tree.grid(row=0, column=0, sticky="ew")

        preview_scroll = ttk.Scrollbar(
            preview_frame, orient="vertical", command=self.preview_tree.yview
        )
        preview_scroll.grid(row=0, column=1, sticky="ns", padx=(6, 0))
        self.preview_tree.configure(yscrollcommand=preview_scroll.set)
        self.preview_tree.tag_configure("separator", foreground="#94a3b8")

        # 3. 输出设置
        output_frame = ttk.LabelFrame(main, text="3. 输出设置", padding=(10, 8))
        output_frame.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        output_frame.columnconfigure(1, weight=1)

        ttk.Label(output_frame, text="文件名：").grid(row=0, column=0, sticky="w")
        self.output_name_entry = ttk.Entry(output_frame, textvariable=self.output_name_var)
        self.output_name_entry.grid(row=0, column=1, sticky="ew", padx=(6, 8))
        ttk.Label(
            output_frame,
            text="未填写扩展名时自动补全",
            style="Hint.TLabel",
        ).grid(row=0, column=2, sticky="w")

        ttk.Label(output_frame, text="输出文件夹：").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.output_dir_entry = ttk.Entry(output_frame, textvariable=self.output_dir_var)
        self.output_dir_entry.grid(row=1, column=1, sticky="ew", padx=(6, 8), pady=(6, 0))
        ttk.Button(output_frame, text="选择文件夹…", command=self.choose_output_folder).grid(
            row=1, column=2, sticky="ew", pady=(6, 0)
        )

        self.audio_check = ttk.Checkbutton(
            output_frame,
            text="重编码音频（自动统一音频参数；修复播放中途中断；视频仍流复制）",
            variable=self.reencode_audio_var,
        )
        self.audio_check.grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(8, 0)
        )
        if self.audio_encoder is None:
            self.audio_check.configure(state="disabled")
        ttk.Label(
            output_frame,
            textvariable=self.audio_hint_var,
            style="Hint.TLabel",
        ).grid(row=2, column=2, sticky="e", pady=(8, 0))

        ttk.Label(
            output_frame,
            textvariable=self.output_path_var,
            style="Hint.TLabel",
            wraplength=850,
            justify="left",
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))

        # 4. 操作区
        action_frame = ttk.Frame(main)
        action_frame.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        action_frame.columnconfigure(0, weight=1)

        self.status_label = ttk.Label(action_frame, textvariable=self.status_var)
        self.status_label.grid(row=0, column=0, sticky="w")

        self.progress = ttk.Progressbar(action_frame, mode="indeterminate", length=200)
        self.progress.grid(row=0, column=1, sticky="e", padx=(8, 8))

        self.open_button = ttk.Button(
            action_frame, text="打开输出文件夹", command=self.open_output_folder, state="disabled"
        )
        self.open_button.grid(row=0, column=2, padx=(0, 6))

        self.cancel_button = ttk.Button(
            action_frame, text="取消", command=self.cancel_merge, state="disabled"
        )
        self.cancel_button.grid(row=0, column=3, padx=(0, 6))

        self.merge_button = ttk.Button(
            action_frame, text="开始合并", command=self.start_merge, style="Accent.TButton"
        )
        self.merge_button.grid(row=0, column=4)

        # 5. 日志
        log_frame = ttk.LabelFrame(main, text="4. FFmpeg 日志", padding=(8, 6))
        log_frame.grid(row=5, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(1, weight=1)

        log_toolbar = ttk.Frame(log_frame)
        log_toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        log_toolbar.columnconfigure(0, weight=1)
        ttk.Label(
            log_toolbar,
            text="实时输出 FFmpeg 的标准错误/进度信息",
            style="Hint.TLabel",
        ).grid(row=0, column=0, sticky="w")
        ttk.Button(log_toolbar, text="清空日志", command=self.clear_log).grid(
            row=0, column=1, sticky="e"
        )

        self.log_text = ScrolledText(
            log_frame,
            height=8,
            wrap="word",
            state="disabled",
            font=("Consolas", 9) if os.name == "nt" else ("Courier New", 9),
            background="#1f2937",
            foreground="#e5e7eb",
            insertbackground="#e5e7eb",
            selectbackground="#374151",
            relief="flat",
            borderwidth=0,
            padx=8,
            pady=6,
        )
        self.log_text.grid(row=1, column=0, sticky="nsew")
        self.log_text.tag_configure("error", foreground="#fca5a5")
        self.log_text.tag_configure("ok", foreground="#86efac")
        self.log_text.tag_configure("cmd", foreground="#93c5fd")

        footer = ttk.Frame(main)
        footer.grid(row=6, column=0, sticky="ew", pady=(8, 0))
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=self.ffmpeg_var, style="Footer.TLabel").grid(
            row=0, column=0, sticky="w"
        )

        self._append_log(f"FFmpeg：{self.ffmpeg_path or '未找到'}")
        if self.ffmpeg_full_path:
            self._append_log(f"完整版 FFmpeg（重编码音频用）：{self.ffmpeg_full_path}")
        else:
            self._append_log(
                "未找到完整版 FFmpeg：重编码音频将使用精简版 AC3，且无法统一不同的音频采样率/声道。"
            )
        self._append_log("请选择输入文件夹；排序规则：按文件名自然排序（1, 2, 10 / 001, 002, 010）。")
        self._append_log("预览最多显示 100 个文件（前 80 个 + 最后 20 个），合并时会处理全部文件。")
        self._append_log("流复制不会重新编码；请确保输入视频的编码、分辨率、音频参数一致。")
        self._append_log("如果合并后播放中途中断，可勾选“重编码音频”后再合并一次。")

    def _bind_events(self) -> None:
        self.input_entry.bind("<Return>", lambda _event: self.refresh_sources())
        self.output_name_var.trace_add("write", lambda *_args: self._update_output_path_label())
        self.output_dir_var.trace_add("write", lambda *_args: self._update_output_path_label())

    # ------------------------------------------------------------- scanning
    def choose_input_folder(self) -> None:
        initial = self.input_dir if self.input_dir and self.input_dir.is_dir() else Path.home()
        folder = filedialog.askdirectory(
            parent=self.root,
            title="选择包含视频的文件夹",
            initialdir=str(initial),
            mustexist=True,
        )
        if folder:
            self._load_folder(folder, reset_output=True)

    def refresh_sources(self) -> None:
        raw = clean_user_path(self.input_var.get())
        if not raw:
            messagebox.showwarning("提示", "请先选择或填写输入文件夹。", parent=self.root)
            return
        self._load_folder(raw, reset_output=False)

    def _load_folder(self, folder: str, reset_output: bool) -> bool:
        path = Path(clean_user_path(folder))
        if not path.exists():
            messagebox.showerror("文件夹不存在", f"找不到文件夹：\n{path}", parent=self.root)
            return False
        if not path.is_dir():
            messagebox.showerror("路径错误", f"请选择一个文件夹，而不是文件：\n{path}", parent=self.root)
            return False

        try:
            path = path.resolve()
            files = scan_video_files(path)
        except OSError as exc:
            messagebox.showerror("读取失败", f"无法读取该文件夹：\n{exc}", parent=self.root)
            return False

        changed = self.input_dir is None or not paths_equal(self.input_dir, path)
        self.input_dir = path
        self.input_var.set(str(path))
        self.files = files

        if reset_output or changed or not self.output_dir_var.get().strip() or not self.output_name_var.get().strip():
            self._set_default_output()

        # 默认输出文件通常就在输入文件夹里。再次打开同一个文件夹时，
        # 不要把这个“上一次的合并结果”当成新的输入视频。
        self.files = self._drop_default_output_file(self.files)
        self._refresh_preview()

        if self.files:
            self._append_log(f"已加载 {len(self.files)} 个视频：{path}")
        else:
            self._append_log(f"未找到视频文件：{path}")
        return True

    def _refresh_preview(self) -> None:
        for item in self.preview_tree.get_children():
            self.preview_tree.delete(item)

        def add_row(index: int, file: Path) -> None:
            try:
                size = human_size(file.stat().st_size)
            except OSError:
                size = "—"
            self.preview_tree.insert("", "end", values=(index, file.name, size))

        total = len(self.files)
        if total <= PREVIEW_MAX:
            for index, file in enumerate(self.files, start=1):
                add_row(index, file)
        else:
            # 文件较多时，只显示前 80 个和最后 20 个。
            for index, file in enumerate(self.files[:PREVIEW_HEAD], start=1):
                add_row(index, file)

            omitted = total - PREVIEW_HEAD - PREVIEW_TAIL
            self.preview_tree.insert(
                "",
                "end",
                values=("…", f"中间省略 {omitted} 个文件", "—"),
                tags=("separator",),
            )

            tail_start = total - PREVIEW_TAIL + 1
            for index, file in enumerate(self.files[-PREVIEW_TAIL:], start=tail_start):
                add_row(index, file)

        if total == 0:
            self.scan_info_var.set("未找到视频文件（支持 mp4 / mkv / mov / avi 等）")
        elif total <= PREVIEW_MAX:
            self.scan_info_var.set(
                f"找到 {total} 个视频 · 按文件名自然排序 · 已显示全部 {total} 个"
            )
        else:
            omitted = total - PREVIEW_MAX
            self.scan_info_var.set(
                f"找到 {total} 个视频 · 按文件名自然排序 · "
                f"预览前 {PREVIEW_HEAD} 个 + 最后 {PREVIEW_TAIL} 个，中间省略 {omitted} 个"
            )

    def _default_output_name(self, files: Iterable[Path]) -> str:
        if self.input_dir is None:
            return "merged.mp4"
        folder_name = self.input_dir.name or "merged"
        return f"{folder_name}{default_output_extension(files)}"

    def _drop_default_output_file(self, files: List[Path]) -> List[Path]:
        """从输入列表中排除与默认输出同名的文件，避免重复合并旧结果。"""
        if self.input_dir is None:
            return files
        default_path = (self.input_dir / self._default_output_name(files)).resolve()
        kept: List[Path] = []
        for file in files:
            if paths_equal(file, default_path):
                self._append_log(f"已排除与默认输出同名的文件：{file.name}")
            else:
                kept.append(file)
        return kept

    def _set_default_output(self) -> None:
        if self.input_dir is None:
            return
        self.output_dir_var.set(str(self.input_dir))
        self.output_name_var.set(self._default_output_name(self.files))
        self._update_output_path_label()

    def _update_output_path_label(self) -> None:
        name = self.output_name_var.get().strip()
        folder = self.output_dir_var.get().strip()

        if not name and not folder:
            self.output_path_var.set("输出文件：尚未设置")
        elif not name:
            self.output_path_var.set(f"输出文件：{folder} / （未填写文件名）")
        elif not folder:
            self.output_path_var.set(f"输出文件：（未选择输出文件夹）/ {name}")
        else:
            try:
                path = Path(clean_user_path(folder)) / name
                self.output_path_var.set(f"输出文件：{path}")
            except Exception:
                self.output_path_var.set(f"输出文件：{folder} / {name}")

    def choose_output_folder(self) -> None:
        current = clean_user_path(self.output_dir_var.get())
        initial = Path(current) if current and Path(current).is_dir() else (
            self.input_dir if self.input_dir and self.input_dir.is_dir() else Path.home()
        )
        folder = filedialog.askdirectory(
            parent=self.root,
            title="选择输出文件夹",
            initialdir=str(initial),
            mustexist=False,
        )
        if folder:
            self.output_dir_var.set(folder)

    # ------------------------------------------------------------- logging
    def _append_log(self, text: str, tag: Optional[str] = None) -> None:
        self.log_text.configure(state="normal")
        if tag:
            self.log_text.insert("end", text + "\n", (tag,))
        else:
            self.log_text.insert("end", text + "\n")

        # 防止长时间运行后日志无限增长。
        try:
            line_count = int(self.log_text.index("end-1c").split(".")[0])
            if line_count > 5000:
                self.log_text.delete("1.0", f"{line_count - 4000}.0")
        except (ValueError, tk.TclError):
            pass

        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _warn_missing_ffmpeg(self) -> None:
        messagebox.showwarning(
            "未找到 FFmpeg",
            "没有找到 ffmpeg.exe。\n\n"
            "请将 ffmpeg.exe 放到本脚本同一目录，或加入 PATH，"
            "也可以设置环境变量 FFMPEG_PATH 指向 ffmpeg.exe。",
            parent=self.root,
        )

    # -------------------------------------------------------------- merging
    def _validate_output(self, files: List[Path]) -> Tuple[Path, Path]:
        """校验输出设置，返回 (输出目录, 最终输出文件路径)。"""
        raw_name = self.output_name_var.get().strip()
        if len(raw_name) >= 2 and raw_name[0] == raw_name[-1] and raw_name[0] in "\"'":
            raw_name = raw_name[1:-1].strip()
        if not raw_name:
            raise ValueError("请填写输出文件名。")
        if raw_name.endswith((" ", ".")):
            raise ValueError("输出文件名不能以空格或句点结尾。")
        if INVALID_FILENAME_RE.search(raw_name):
            raise ValueError('输出文件名不能包含下列字符：< > : " / \\ | ? *')

        extension = Path(raw_name).suffix
        if not extension:
            raw_name += default_output_extension(files)
            extension = Path(raw_name).suffix

        if extension.lower() not in VIDEO_EXTENSIONS:
            raise ValueError(
                f"不支持的输出扩展名：{extension}\n请使用视频扩展名，例如 .mp4、.mkv、.mov。"
            )

        stem = Path(raw_name).name.split(".", 1)[0]
        if stem.upper() in RESERVED_WINDOWS_NAMES:
            raise ValueError(f"“{raw_name}”是 Windows 保留文件名，请换一个名称。")

        raw_dir = clean_user_path(self.output_dir_var.get())
        if not raw_dir:
            raise ValueError("请填写或选择输出文件夹。")

        out_dir = Path(raw_dir).resolve()
        if out_dir.exists() and not out_dir.is_dir():
            raise ValueError(f"输出路径不是文件夹：\n{out_dir}")

        output_path = (out_dir / raw_name).resolve()

        for source in files:
            if paths_equal(source, output_path):
                raise ValueError(
                    "输出文件不能与输入视频同名。\n"
                    f"冲突文件：{source}\n请更改输出文件名或输出文件夹。"
                )

        if output_path.exists() and output_path.is_dir():
            raise ValueError(f"输出路径是一个已存在的文件夹：\n{output_path}")

        return out_dir, output_path

    def start_merge(self) -> None:
        if self.running:
            return
        if self.ffmpeg_path is None or not self.ffmpeg_path.is_file():
            messagebox.showerror(
                "未找到 FFmpeg",
                "请将 ffmpeg.exe 放到脚本同一目录，或设置 FFMPEG_PATH。",
                parent=self.root,
            )
            return

        reencode_audio = bool(self.reencode_audio_var.get())
        if reencode_audio and not self.audio_encoder:
            messagebox.showerror(
                "无法重编码音频",
                "当前 FFmpeg 没有可用的 AAC/AC3 音频编码器，无法执行重编码音频。\n"
                "请换用完整版 FFmpeg，或取消勾选“重编码音频”。",
                parent=self.root,
            )
            return

        # 输入框里的路径可能刚被粘贴/修改，但还没有按回车或点“刷新”。
        raw_input = clean_user_path(self.input_var.get())
        if not raw_input:
            messagebox.showerror("提示", "请先选择或填写输入文件夹。", parent=self.root)
            return
        if self.input_dir is None or not paths_equal(Path(raw_input), self.input_dir):
            if not self._load_folder(raw_input, reset_output=False):
                return

        # 合并前重新扫描，确保把文件夹里新出现的视频也包含进来。
        if self.input_dir is None or not self.input_dir.is_dir():
            messagebox.showerror("提示", "请先选择有效的输入文件夹。", parent=self.root)
            return
        try:
            files = scan_video_files(self.input_dir)
        except OSError as exc:
            messagebox.showerror("读取失败", f"无法读取输入文件夹：\n{exc}", parent=self.root)
            return

        files = self._drop_default_output_file(files)

        if not files:
            messagebox.showwarning("没有视频", "输入文件夹中没有找到支持的视频文件。", parent=self.root)
            return

        self.files = files
        self._refresh_preview()

        try:
            out_dir, output_path = self._validate_output(files)
        except (ValueError, OSError) as exc:
            messagebox.showerror("输出设置错误", str(exc), parent=self.root)
            return

        if output_path.exists():
            if not messagebox.askyesno(
                "覆盖确认",
                f"输出文件已存在：\n{output_path}\n\n是否覆盖？",
                parent=self.root,
            ):
                return

        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            check_directory_writable(out_dir)
        except OSError as exc:
            hint = ""
            if out_dir.parent == out_dir:
                hint = "\n\n当前选择的是磁盘根目录，建议改选子文件夹，例如 D:\\FFOutput。"
            messagebox.showerror(
                "输出文件夹不可写",
                "无法在输出文件夹中创建文件：\n"
                f"{out_dir}\n\n{exc}{hint}\n\n"
                "请换一个可写的文件夹。如果程序是在沙箱/受限环境中启动的，"
                "请改用普通方式启动，或选择该环境允许写入的文件夹。",
                parent=self.root,
            )
            return

        self.running = True
        self.close_when_done = False
        self.cancel_event.clear()
        self.last_output_dir = out_dir
        self.merge_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.open_button.configure(state="disabled")
        self.progress.start(12)
        self.status_var.set(f"正在合并 {len(files)} 个视频…")

        self._append_log("")
        self._append_log("=" * 72)
        self._append_log(f"开始合并：{len(files)} 个视频")
        self._append_log(f"最终输出：{output_path}")
        if reencode_audio:
            if self.ffmpeg_full_path:
                self._append_log(
                    "音频处理：自动统一音频参数（只重编码不一致的文件；视频仍然流复制）"
                )
            else:
                self._append_log(
                    f"音频处理：重编码为 {self.audio_encoder.upper()}（视频仍然流复制）"
                )
                self._append_log(
                    "提示：如果播放器不支持 MP4 中的 AC3，可把输出扩展名改成 .mkv。"
                )
        else:
            self._append_log("音频处理：流复制（不重新编码）")

        worker = threading.Thread(
            target=self._merge_worker,
            args=(list(files), output_path, reencode_audio, self.audio_encoder),
            daemon=True,
        )
        worker.start()

    def _make_temp_output(self, output_path: Path) -> Path:
        """在输出目录内生成临时输出名，成功后再原子重命名为最终文件。"""
        for _ in range(20):
            temp_path = output_path.with_name(
                f"{TEMP_PREFIX}{uuid.uuid4().hex[:10]}.part{output_path.suffix.lower()}"
            )
            if not temp_path.exists():
                return temp_path
        raise RuntimeError("无法生成临时输出文件名。")

    def _run_ffmpeg_process(self, cmd: List[str]) -> Tuple[int, List[str], bool]:
        """运行 FFmpeg 并把日志实时送入界面，返回 (退出码, 最后几行, 是否取消)。"""
        self.queue.put(("log", f"命令：{format_command(cmd)}", "cmd"))
        self.queue.put(("log", "FFmpeg 开始输出：", None))

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=CREATE_NO_WINDOW,
        )
        self.process = proc

        if self.cancel_event.is_set():
            try:
                proc.terminate()
            except OSError:
                pass

        last_lines: List[str] = []
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                if line:
                    self.queue.put(("log", line, None))
                    last_lines.append(line)
                    if len(last_lines) > 8:
                        del last_lines[:-8]
                if self.cancel_event.is_set() and proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass

        return_code = proc.wait()
        self.process = None
        return return_code, last_lines, self.cancel_event.is_set()

    @staticmethod
    def _ffmpeg_error_detail(last_lines: List[str]) -> str:
        for line in reversed(last_lines):
            lower = line.lower()
            if any(word in lower for word in ("permission denied", "error", "failed", "invalid")):
                return line.strip()
        return last_lines[-1].strip() if last_lines else ""

    def _merge_worker(
        self,
        files: List[Path],
        output_path: Path,
        reencode_audio: bool,
        audio_encoder: Optional[str],
    ) -> None:
        concat_path: Optional[Path] = None
        temp_output: Optional[Path] = None
        norm_dir: Optional[Path] = None
        keep_temp = False
        cancelled = False
        success = False
        error_message = ""
        normalized_audio = False

        try:
            concat_files = list(files)
            target_audio: Optional[Tuple[str, str, int, int]] = None
            final_ffmpeg = self.ffmpeg_path

            if reencode_audio and self.ffmpeg_full_path:
                final_ffmpeg = self.ffmpeg_full_path

                if self.ffprobe_path:
                    self.queue.put(("status", "正在检查音频参数…"))
                    signatures: List[Optional[Tuple[str, str, int, int]]] = []
                    for index, file in enumerate(files, start=1):
                        if self.cancel_event.is_set():
                            raise MergeCancelled()
                        signatures.append(probe_audio_signature(self.ffprobe_path, file))
                        if index == 1 or index % 25 == 0 or index == len(files):
                            self.queue.put(("log", f"检查音频参数：{index}/{len(files)}"))

                    if any(sig is None for sig in signatures):
                        raise RuntimeError("检测到部分文件没有音频流，无法统一音频参数。")
                    target_audio = choose_audio_target(signatures)
                    if target_audio is None:
                        raise RuntimeError("没有可用的音频流。")

                    mismatches = [
                        i for i, sig in enumerate(signatures) if sig != target_audio
                    ]
                    if mismatches:
                        self.queue.put((
                            "log",
                            f"检测到 {len(mismatches)} 个文件音频参数不一致，"
                            f"正在统一为 AAC {target_audio[2]}Hz / {target_audio[3]} 声道…",
                        ))
                        self.queue.put(("status", "正在统一音频参数…"))
                        norm_dir = output_path.parent / f"{TEMP_PREFIX}norm_{uuid.uuid4().hex[:10]}"
                        norm_dir.mkdir(parents=True, exist_ok=True)
                        bitrate = "384k" if target_audio[3] > 2 else "192k"

                        for count, index in enumerate(mismatches, start=1):
                            if self.cancel_event.is_set():
                                raise MergeCancelled()
                            src = files[index]
                            dst = norm_dir / f"{index + 1:05d}{src.suffix.lower() or '.mkv'}"
                            self.queue.put((
                                "log",
                                f"统一音频参数 {count}/{len(mismatches)}：{src.name}",
                            ))
                            cmd_norm = [
                                str(self.ffmpeg_full_path),
                                "-hide_banner",
                                "-nostdin",
                                "-y",
                                "-loglevel", "error",
                                "-i", str(src),
                                "-map", "0:v?",
                                "-map", "0:a?",
                                "-c:v", "copy",
                                "-c:a", "aac",
                                "-profile:a", "aac_low",
                                "-ar", str(target_audio[2]),
                                "-ac", str(target_audio[3]),
                                "-b:a", bitrate,
                                "-map_metadata", "0",
                                str(dst),
                            ]
                            rc, lines, was_cancelled = self._run_ffmpeg_process(cmd_norm)
                            if was_cancelled:
                                raise MergeCancelled()
                            if rc != 0:
                                detail = self._ffmpeg_error_detail(lines)
                                raise RuntimeError(
                                    f"统一音频参数失败：{src.name}\n{detail}"
                                )
                            concat_files[index] = dst
                        normalized_audio = True
                        self.queue.put(("log", "音频参数统一完成。"))
                else:
                    self.queue.put((
                        "log",
                        "找不到 ffprobe，正在把所有音频统一为 AAC 44.1kHz 立体声…",
                    ))
                    self.queue.put(("status", "正在统一音频参数…"))
                    target_audio = ("aac", "lc", 44100, 2)
                    norm_dir = output_path.parent / f"{TEMP_PREFIX}norm_{uuid.uuid4().hex[:10]}"
                    norm_dir.mkdir(parents=True, exist_ok=True)

                    for index, src in enumerate(files, start=1):
                        if self.cancel_event.is_set():
                            raise MergeCancelled()
                        dst = norm_dir / f"{index:05d}{src.suffix.lower() or '.mkv'}"
                        self.queue.put((
                            "log",
                            f"统一音频参数 {index}/{len(files)}：{src.name}",
                        ))
                        cmd_norm = [
                            str(self.ffmpeg_full_path),
                            "-hide_banner",
                            "-nostdin",
                            "-y",
                            "-loglevel", "error",
                            "-i", str(src),
                            "-map", "0:v?",
                            "-map", "0:a?",
                            "-c:v", "copy",
                            "-c:a", "aac",
                            "-profile:a", "aac_low",
                            "-ar", "44100",
                            "-ac", "2",
                            "-b:a", "192k",
                            "-map_metadata", "0",
                            str(dst),
                        ]
                        rc, lines, was_cancelled = self._run_ffmpeg_process(cmd_norm)
                        if was_cancelled:
                            raise MergeCancelled()
                        if rc != 0:
                            detail = self._ffmpeg_error_detail(lines)
                            raise RuntimeError(
                                f"统一音频参数失败：{src.name}\n{detail}"
                            )
                        concat_files[index - 1] = dst
                    normalized_audio = True
                    self.queue.put(("log", "音频参数统一完成。"))

            # 生成 concat 列表。UTF-8 无 BOM，路径使用正斜杠。
            concat_path = output_path.with_name(
                f"{TEMP_PREFIX}{uuid.uuid4().hex[:10]}.concat.txt"
            )
            with concat_path.open("w", encoding="utf-8", newline="\n") as handle:
                for file in concat_files:
                    handle.write(f"file {ffconcat_quote(file)}\n")

            temp_output = self._make_temp_output(output_path)

            cmd = [
                str(final_ffmpeg),
                "-hide_banner",
                "-nostdin",
                "-y",
                "-f", "concat",
                "-safe", "0",
                "-i", str(concat_path),
                "-map", "0:v?",
                "-map", "0:a?",
            ]
            if reencode_audio:
                if self.ffmpeg_full_path and target_audio:
                    if normalized_audio:
                        self.queue.put((
                            "log",
                            "音频参数已统一，最终合并直接流复制音频，不再二次编码。",
                        ))
                        cmd.extend([
                            "-c:v", "copy",
                            "-c:a", "copy",
                        ])
                    else:
                        bitrate = "384k" if target_audio[3] > 2 else "192k"
                        cmd.extend([
                            "-c:v", "copy",
                            "-c:a", "aac",
                            "-profile:a", "aac_low",
                            "-ar", str(target_audio[2]),
                            "-ac", str(target_audio[3]),
                            "-b:a", bitrate,
                        ])
                else:
                    if not audio_encoder:
                        raise RuntimeError("没有可用的音频编码器（AAC/AC3）。")
                    cmd.extend([
                        "-c:v", "copy",
                        "-c:a", audio_encoder,
                        "-b:a", "192k",
                    ])
            else:
                cmd.extend(["-c", "copy"])
            cmd.append(str(temp_output))

            self.queue.put(("status", "正在合并…"))
            return_code, last_lines, cancelled = self._run_ffmpeg_process(cmd)

            if cancelled:
                error_message = "用户取消了合并。"
            elif return_code != 0:
                detail = self._ffmpeg_error_detail(last_lines)
                error_message = f"FFmpeg 退出码：{return_code}"
                if detail:
                    error_message += f"\n{detail}"
                if "permission denied" in detail.lower():
                    error_message += "\n\n请检查输出文件夹是否可写，或改选一个子文件夹。"
            else:
                if not temp_output.exists() or temp_output.stat().st_size == 0:
                    error_message = "FFmpeg 返回成功，但没有生成有效的输出文件。"
                else:
                    try:
                        os.replace(str(temp_output), str(output_path))
                    except OSError as exc:
                        keep_temp = True
                        error_message = (
                            "视频已合并，但无法覆盖最终输出文件（可能被播放器占用）。\n"
                            f"{exc}\n临时文件保留在：\n{temp_output}"
                        )
                    else:
                        success = True
                        size_text = human_size(output_path.stat().st_size)
                        self.queue.put(("log", f"合并完成：{output_path}（{size_text}）", "ok"))

        except MergeCancelled:
            cancelled = True
            error_message = "用户取消了合并。"
        except FileNotFoundError as exc:
            error_message = f"找不到 FFmpeg 或输入文件：\n{exc}"
        except OSError as exc:
            error_message = f"文件操作失败：\n{exc}"
        except Exception as exc:  # 保证工作线程不会静默退出
            error_message = f"发生未预期的错误：\n{exc}"
        finally:
            if concat_path is not None:
                try:
                    concat_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if temp_output is not None and not keep_temp:
                try:
                    temp_output.unlink(missing_ok=True)
                except OSError:
                    pass
            if norm_dir is not None:
                shutil.rmtree(norm_dir, ignore_errors=True)
            self.process = None

            if not success and not cancelled and error_message:
                self.queue.put(("log", error_message, "error"))
            if cancelled:
                self.queue.put(("log", "合并已取消，临时文件已清理。", None))

            self.queue.put((
                "done",
                {
                    "success": success,
                    "cancelled": cancelled,
                    "output": output_path,
                    "error": error_message,
                },
            ))

    def cancel_merge(self) -> None:
        if not self.running:
            return
        self.cancel_event.set()
        self.cancel_button.configure(state="disabled")
        self.status_var.set("正在取消…")
        proc = self.process
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    text = item[1]
                    tag = item[2] if len(item) > 2 else None
                    self._append_log(str(text), tag)
                elif kind == "status":
                    self.status_var.set(str(item[1]))
                elif kind == "done":
                    self._merge_finished(item[1])  # type: ignore[arg-type]
        except queue.Empty:
            pass

        try:
            if self.root.winfo_exists():
                self.poll_after_id = self.root.after(100, self._poll_queue)
        except tk.TclError:
            pass

    def _merge_finished(self, result: Dict[str, object]) -> None:
        self.running = False
        self.progress.stop()
        self.merge_button.configure(state="normal")
        self.cancel_button.configure(state="disabled")

        success = bool(result.get("success"))
        cancelled = bool(result.get("cancelled"))
        output_path = result.get("output")
        error_message = str(result.get("error") or "")

        if self.close_when_done:
            try:
                self.root.destroy()
            except tk.TclError:
                pass
            return

        if cancelled:
            self.status_var.set("已取消")
            messagebox.showinfo("已取消", "合并已取消，未完成的临时文件已清理。", parent=self.root)
        elif success:
            self.status_var.set("合并完成")
            self.open_button.configure(state="normal")
            messagebox.showinfo(
                "合并完成",
                f"视频已合并完成：\n\n{output_path}",
                parent=self.root,
            )
        else:
            self.status_var.set("合并失败")
            messagebox.showerror(
                "合并失败",
                error_message or "FFmpeg 执行失败，请查看下方日志。",
                parent=self.root,
            )

    def open_output_folder(self) -> None:
        folder = self.last_output_dir
        if folder is None:
            raw = clean_user_path(self.output_dir_var.get())
            folder = Path(raw) if raw else None
        if folder is None or not folder.is_dir():
            messagebox.showwarning("提示", "输出文件夹不存在。", parent=self.root)
            return
        try:
            open_folder(folder)
        except Exception as exc:
            messagebox.showerror("打开失败", f"无法打开文件夹：\n{exc}", parent=self.root)

    # ---------------------------------------------------------------- close
    def _on_close(self) -> None:
        if not self.running:
            self.root.destroy()
            return
        if not messagebox.askyesno(
            "退出",
            "合并仍在进行中，确定取消并退出吗？",
            parent=self.root,
        ):
            return
        self.close_when_done = True
        self.cancel_merge()
        # 给 FFmpeg 一点时间退出；如果仍卡住则强制结束。
        self.root.after(2500, self._force_kill_process)

    def _force_kill_process(self) -> None:
        proc = self.process
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass


def main() -> None:
    enable_windows_dpi_awareness()
    script_dir = Path(__file__).resolve().parent
    ffmpeg_path = find_ffmpeg(script_dir)

    root = tk.Tk()
    VideoMergeApp(root, ffmpeg_path)
    root.mainloop()


if __name__ == "__main__":
    main()
