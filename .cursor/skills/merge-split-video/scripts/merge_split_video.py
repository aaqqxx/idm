#!/usr/bin/env python3
"""Merge numbered video parts into one file with ffmpeg stream copy.

This is the same method used for the Feishu 20 MB split uploads:

1. Find part files in a folder, sorted by the number in the filename.
2. Write an ffmpeg concat list.
3. Remux with ``-c copy`` so video/audio are not re-encoded.
4. Probe the result with ffprobe.

Examples:

  python merge_split_video.py "D:\\Downloads\\fiber-opitics"
  python merge_split_video.py ./parts --output ./merged.mp4
  python merge_split_video.py ./parts --pattern "Fiber-Optics-1080p-part-*.mp4"
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path


VIDEO_SUFFIXES = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
PART_NAME_RE = re.compile(r"(?:part|seg|segment)[-_ ]?(\d+)", re.IGNORECASE)


def natural_key(name: str) -> list[object]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", name)]


def require_bin(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise SystemExit(
            f"missing `{name}`. Install ffmpeg and make sure `{name}` is on PATH."
        )
    return path


def is_part_file(path: Path) -> bool:
    if not path.is_file() or path.suffix.lower() not in VIDEO_SUFFIXES:
        return False
    name = path.name.lower()
    if name.endswith("-merged.mp4") or name.endswith("_merged.mp4"):
        return False
    return bool(PART_NAME_RE.search(path.name) or re.search(r"\d+", path.stem))


def collect_parts(folder: Path, pattern: str | None) -> list[Path]:
    if not folder.is_dir():
        raise SystemExit(f"folder not found: {folder}")
    if pattern:
        parts = [p for p in folder.glob(pattern) if p.is_file()]
    else:
        parts = [p for p in folder.iterdir() if is_part_file(p)]
        named = [p for p in parts if PART_NAME_RE.search(p.name)]
        if named:
            parts = named
    parts = sorted(parts, key=lambda p: natural_key(p.name))
    if len(parts) < 2:
        raise SystemExit(
            f"need at least 2 part files in {folder}; found {len(parts)}"
        )
    return parts


def concat_escape(path: Path) -> str:
    # ffmpeg concat demuxer wants forward slashes; escape single quotes.
    text = path.resolve().as_posix().replace("'", r"'\''")
    return f"file '{text}'"


def write_concat_list(parts: list[Path], concat_path: Path) -> None:
    concat_path.write_text(
        "".join(concat_escape(p) + "\n" for p in parts),
        encoding="utf-8",
    )


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, text=True, capture_output=True)


def ffprobe_json(path: Path) -> dict:
    ffprobe = require_bin("ffprobe")
    proc = run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration,size,bit_rate:stream=codec_type,codec_name,width,height",
            "-of",
            "json",
            str(path),
        ]
    )
    if proc.returncode != 0:
        raise SystemExit(f"ffprobe failed for {path}:\n{proc.stderr}")
    return json.loads(proc.stdout)


def duration_of(path: Path) -> float:
    data = ffprobe_json(path)
    return float(data.get("format", {}).get("duration") or 0.0)


def default_output(folder: Path, parts: list[Path]) -> Path:
    stem = PART_NAME_RE.sub("", parts[0].stem)
    stem = re.sub(r"[-_ ]+$", "", stem) or "merged"
    return folder / f"{stem}-merged{parts[0].suffix.lower()}"


def merge(parts: list[Path], output: Path, concat_path: Path) -> None:
    ffmpeg = require_bin("ffmpeg")
    write_concat_list(parts, concat_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    proc = run(
        [
            ffmpeg,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_path),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(output),
        ]
    )
    if proc.returncode != 0:
        raise SystemExit(f"ffmpeg concat failed:\n{proc.stderr}")


def verify(parts: list[Path], output: Path) -> dict:
    if not output.is_file() or output.stat().st_size <= 0:
        raise SystemExit(f"merged file missing or empty: {output}")
    expected = sum(duration_of(p) for p in parts)
    actual = duration_of(output)
    # Stream-copy concat can drift by a fraction of a second per join.
    tolerance = max(1.0, 0.05 * len(parts))
    if abs(actual - expected) > tolerance:
        raise SystemExit(
            f"duration mismatch: parts={expected:.3f}s merged={actual:.3f}s "
            f"(tolerance {tolerance:.3f}s)"
        )
    probe = ffprobe_json(output)
    video = next(
        (s for s in probe.get("streams", []) if s.get("codec_type") == "video"),
        {},
    )
    decode = run(
        [
            require_bin("ffmpeg"),
            "-v",
            "error",
            "-i",
            str(output),
            "-t",
            "2",
            "-f",
            "null",
            "-",
        ]
    )
    if decode.returncode != 0:
        raise SystemExit(f"merged file failed decode check:\n{decode.stderr}")
    return {
        "parts": len(parts),
        "output": str(output),
        "size_bytes": output.stat().st_size,
        "duration_sec": round(actual, 3),
        "parts_duration_sec": round(expected, 3),
        "width": video.get("width"),
        "height": video.get("height"),
        "video_codec": video.get("codec_name"),
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="folder that contains the part files")
    parser.add_argument("--output", type=Path, help="merged output path")
    parser.add_argument(
        "--pattern",
        help='glob for part files, e.g. "Fiber-Optics-1080p-part-*.mp4"',
    )
    parser.add_argument(
        "--keep-concat",
        action="store_true",
        help="keep the temporary concat list next to the output",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    folder = args.folder.expanduser().resolve()
    parts = collect_parts(folder, args.pattern)
    output = (args.output or default_output(folder, parts)).expanduser().resolve()
    concat_path = output.with_suffix(output.suffix + ".concat.txt")
    print("parts:")
    for part in parts:
        print(f"  {part.name}")
    merge(parts, output, concat_path)
    report = verify(parts, output)
    if not args.keep_concat:
        concat_path.unlink(missing_ok=True)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
