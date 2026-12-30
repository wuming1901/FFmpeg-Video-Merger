# -*- coding: utf-8 -*-
"""
视频按小时切分（无 GUI，FFmpeg 流复制）

功能：
- 把一个大视频每隔指定时间切一段，默认每 60 分钟一段；
- 使用 FFmpeg 流复制（-c copy），不重新编码，速度很快；
- 输出文件名：原文件名_part001.mp4、原文件名_part002.mp4 ...
- 默认输出到输入视频所在文件夹；
- 控制台实时显示 FFmpeg 日志。

用法：
    python 视频按小时切分.py "D:\\video.mp4"
    python 视频按小时切分.py "D:\\video.mp4" -o "D:\\out" --minutes 60
    python 视频按小时切分.py "D:\\video.mp4" --overwrite --no-pause

不填输入路径时，会进入交互模式，把视频拖进窗口再按回车即可。

说明：
- 流复制切点会落在关键帧上，所以分段时长可能和整 1 小时略有偏差；
- 如果需要精确到秒的切点，需要重新编码，不能使用 -c copy。
"""

from __future__ import annotations

import argparse
import math
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

FFMPEG_NAME = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
TEMP_PREFIX = ".split_probe_"


def clean_path(text: str) -> str:
    """去掉首尾空白/成对引号，并展开环境变量。"""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return os.path.expandvars(os.path.expanduser(text))


def find_ffmpeg(script_dir: Path) -> Optional[Path]:
    """按优先级查找 FFmpeg。"""
    candidates: List[Path] = []

    env_path = os.environ.get("FFMPEG_PATH", "").strip()
    if env_path:
        candidate = Path(clean_path(env_path))
        if candidate.is_dir():
            candidate = candidate / FFMPEG_NAME
        candidates.append(candidate)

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


def format_command(cmd: Sequence[str]) -> str:
    return subprocess.list2cmdline(list(cmd))


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def probe_duration(ffmpeg: Path, input_path: Path) -> float:
    """通过 ffmpeg -i 的输出解析视频总时长。"""
    cmd = [str(ffmpeg), "-hide_banner", "-i", str(input_path)]
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr)
    if not match:
        raise RuntimeError(
            "无法读取视频时长。请确认文件是有效的视频，并且 FFmpeg 能正常识别。"
        )
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def check_directory_writable(folder: Path) -> None:
    """实际创建并删除一个探针文件，提前发现只读/权限问题。"""
    probe = folder / f"{TEMP_PREFIX}{uuid.uuid4().hex[:10]}.tmp"
    try:
        with probe.open("xb") as handle:
            handle.write(b"test")
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass


def existing_segments(out_dir: Path, base: str, suffix: str) -> List[Path]:
    pattern = re.compile(
        rf"^{re.escape(base)}_part\d{{3,}}{re.escape(suffix)}$",
        re.IGNORECASE,
    )
    result: List[Path] = []
    try:
        for entry in out_dir.iterdir():
            if entry.is_file() and pattern.match(entry.name):
                result.append(entry)
    except OSError:
        return []
    return sorted(result)


def normalize_output_suffix(value: Optional[str], input_path: Path) -> str:
    if value:
        suffix = value.strip()
        if not suffix.startswith("."):
            suffix = "." + suffix
        return suffix
    suffix = input_path.suffix
    return suffix if suffix else ".mp4"


def split_one(
    ffmpeg: Path,
    input_path: Path,
    out_dir: Path,
    segment_minutes: float,
    output_suffix: str,
    overwrite: bool,
) -> List[Path]:
    duration = probe_duration(ffmpeg, input_path)
    if duration <= 0:
        raise RuntimeError("视频时长为 0，无法切分。")

    segment_seconds = segment_minutes * 60.0
    total_segments = max(1, math.ceil(duration / segment_seconds))
    base = input_path.stem

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"无法创建输出文件夹：{out_dir}\n{exc}") from exc

    try:
        check_directory_writable(out_dir)
    except OSError as exc:
        hint = ""
        if out_dir.parent == out_dir:
            hint = "\n当前选择的是磁盘根目录，建议改选子文件夹，例如 D:\\FFOutput。"
        raise RuntimeError(
            f"输出文件夹不可写：{out_dir}\n{exc}{hint}\n"
            "请换一个可写的文件夹，或在普通（非受限）终端中运行。"
        ) from exc

    old_files = existing_segments(out_dir, base, output_suffix)
    if old_files and not overwrite:
        if not sys.stdin.isatty():
            raise RuntimeError(
                f"输出文件夹中已存在 {len(old_files)} 个同名分段；"
                "请加 --overwrite 覆盖，或换一个输出文件夹。"
            )
        print(f"输出文件夹中已存在 {len(old_files)} 个同名分段，例如：")
        for file in old_files[:5]:
            print(f"  {file.name}")
        if len(old_files) > 5:
            print("  ...")
        answer = input("是否覆盖？[y/N] ").strip().lower()
        if answer not in ("y", "yes", "是"):
            print("已跳过。")
            return []

    print("=" * 70)
    print(f"输入视频：{input_path}")
    print(f"视频时长：{format_duration(duration)}")
    print(f"分段长度：{segment_minutes:g} 分钟（{format_duration(segment_seconds)}）")
    print(f"预计分段：{total_segments} 个")
    print(f"输出目录：{out_dir}")
    print(f"输出格式：{base}_part001{output_suffix} 等")
    print("=" * 70)

    outputs: List[Path] = []
    for index in range(total_segments):
        start = index * segment_seconds
        remaining = duration - start
        if remaining <= 0:
            break
        length = min(segment_seconds, remaining)
        output_path = out_dir / f"{base}_part{index + 1:03d}{output_suffix}"

        cmd = [
            str(ffmpeg),
            "-hide_banner",
            "-nostdin",
            "-y",
            "-ss", f"{start:.3f}",
            "-i", str(input_path),
            "-t", f"{length:.3f}",
            "-map", "0:v?",
            "-map", "0:a?",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            str(output_path),
        ]

        print()
        print(f"[{index + 1}/{total_segments}] 开始切分："
              f"{format_duration(start)} - {format_duration(start + length)}")
        print(f"输出：{output_path}")
        print(f"命令：{format_command(cmd)}")
        print("-" * 70)

        return_code = subprocess.run(cmd).returncode
        if return_code != 0:
            try:
                output_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise RuntimeError(
                f"第 {index + 1} 段切分失败，FFmpeg 退出码：{return_code}"
            )
        outputs.append(output_path)

    print()
    print("=" * 70)
    print(f"切分完成，共生成 {len(outputs)} 个文件：")
    for file in outputs:
        print(f"  {file}")
    print("=" * 70)
    return outputs


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "把视频每隔指定时间切一段，默认每 60 分钟一段。"
            "使用 FFmpeg 流复制，不重新编码。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python 视频按小时切分.py \"D:\\video.mp4\"\n"
            "  python 视频按小时切分.py \"D:\\video.mp4\" -o \"D:\\out\" --minutes 60\n"
            "  python 视频按小时切分.py \"D:\\video.mp4\" --overwrite --no-pause\n"
        ),
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        help="输入视频文件路径；不填则进入交互模式，可把视频拖进窗口",
    )
    parser.add_argument(
        "-o", "--output-dir",
        help="输出文件夹；默认与输入视频相同",
    )
    parser.add_argument(
        "-m", "--minutes",
        type=float,
        default=60.0,
        help="每段多少分钟，默认 60（即 1 小时）",
    )
    parser.add_argument(
        "--output-ext",
        help="输出扩展名，例如 .mp4 或 .mkv；默认沿用输入视频扩展名",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="覆盖已存在的同名分段",
    )
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="结束后不等待回车（适合脚本/批处理调用）",
    )
    return parser


def collect_inputs(raw_inputs: Iterable[str]) -> List[Path]:
    inputs: List[Path] = []
    for raw in raw_inputs:
        path = Path(clean_path(raw))
        if not path.exists():
            raise RuntimeError(f"找不到输入视频：{path}")
        if not path.is_file():
            raise RuntimeError(f"输入路径不是文件：{path}")
        inputs.append(path.resolve())
    return inputs


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not math.isfinite(args.minutes) or args.minutes <= 0:
        print("错误：--minutes 必须是大于 0 的数字。")
        return 2

    ffmpeg = find_ffmpeg(Path(__file__).resolve().parent)
    if ffmpeg is None or not ffmpeg.is_file():
        print("错误：找不到 ffmpeg.exe。")
        print("请把 ffmpeg.exe 放到本脚本同一目录，或设置环境变量 FFMPEG_PATH。")
        return 2

    raw_inputs = list(args.inputs)
    if not raw_inputs:
        print("=" * 70)
        print("视频按小时切分（无 GUI）")
        print("=" * 70)
        print("请把视频文件拖到本窗口，或输入完整路径，然后按回车。")
        try:
            raw = input("视频路径: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        if not raw.strip():
            print("没有输入视频路径。")
            return 1
        raw_inputs = [raw]

    try:
        inputs = collect_inputs(raw_inputs)
    except RuntimeError as exc:
        print(f"错误：{exc}")
        return 2

    output_dir: Optional[Path] = None
    if args.output_dir:
        output_dir = Path(clean_path(args.output_dir))
        if output_dir.exists() and not output_dir.is_dir():
            print(f"错误：输出路径不是文件夹：{output_dir}")
            return 2
        try:
            output_dir = output_dir.resolve()
        except OSError as exc:
            print(f"错误：输出路径无效：{exc}")
            return 2

    failures = 0
    all_outputs: List[Path] = []

    for input_path in inputs:
        try:
            suffix = normalize_output_suffix(args.output_ext, input_path)
            out_dir = output_dir if output_dir is not None else input_path.parent
            outputs = split_one(
                ffmpeg=ffmpeg,
                input_path=input_path,
                out_dir=out_dir,
                segment_minutes=args.minutes,
                output_suffix=suffix,
                overwrite=args.overwrite,
            )
            all_outputs.extend(outputs)
        except RuntimeError as exc:
            failures += 1
            print()
            print(f"失败：{exc}")
        except KeyboardInterrupt:
            print()
            print("用户中断。")
            return 130
        except Exception as exc:
            failures += 1
            print()
            print(f"发生未预期的错误：{exc}")

    print()
    if inputs:
        print(f"处理完成：成功生成 {len(all_outputs)} 个分段，失败 {failures} 个输入。")

    if not args.no_pause and sys.stdin.isatty():
        try:
            input("按回车退出...")
        except (EOFError, KeyboardInterrupt):
            print()

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
