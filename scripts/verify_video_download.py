#!/usr/bin/env python3
"""Download a video page, verify it, and share a fast download link.

This encodes the Cloud Agent verification flow that worked in practice:

1. yt-dlp with Netscape cookies (or --cookies-from-browser on a desktop),
   Deno for YouTube's JS challenge, and ffmpeg merge into one mp4.
2. ffprobe + sha256 so the file can be checked after transfer.
3. Upload to gofile.io by default — overseas Cloud Agent VMs are too slow
   to 阿里云盘 Beijing OSS (~0.05 MB/s). Use --share aliyun only from a
   China-side network, or skip share with --share none.

Examples:

  # Desktop (reads Chrome cookies)
  python3 scripts/verify_video_download.py \\
      --url 'https://www.youtube.com/watch?v=aCq54_0C4c8' \\
      --cookies-from-browser chrome --height 2160

  # Cloud Agent / headless (Netscape cookies.txt)
  python3 scripts/verify_video_download.py \\
      --url 'https://www.youtube.com/watch?v=aCq54_0C4c8' \\
      --cookies /tmp/cookies.txt --height 2160

  # Already-downloaded file: only probe + share
  python3 scripts/verify_video_download.py \\
      --file './video.4k.mp4' --share gofile
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


DEFAULT_OUT_DIR = Path("verify-output")


def which(name: str) -> str | None:
    return shutil.which(name)


def require(cmd: str, hint: str) -> str:
    path = which(cmd)
    if not path:
        raise SystemExit(f"missing `{cmd}`: {hint}")
    return path


def format_selector(height: int) -> str:
    """Match internal/download.FormatSelector.

    Height filters apply only to video. Applying [height<=N] to audio makes
    the first merge candidate fail and can strand yt-dlp on a low progressive
    mux (e.g. 360p) even when higher separate tracks exist. Prefer English
    audio when present, otherwise any bestaudio.
    """
    audio = "ba[language^=en]/ba"
    if height > 0:
        h = f"[height<={height}]"
        return f"bv*{h}+{audio}/b{h}/bv*+{audio}/b/best"
    return f"bv*+{audio}/b/best"


def resolve_yt_dlp(binary: str = "") -> list[str]:
    if binary:
        if not which(binary) and not Path(binary).exists():
            raise SystemExit(f"yt-dlp binary not found: {binary}")
        return [binary]
    if which("yt-dlp"):
        return ["yt-dlp"]
    if which("python3"):
        return ["python3", "-m", "yt_dlp"]
    if which("python"):
        return ["python", "-m", "yt_dlp"]
    raise SystemExit("yt-dlp not found; run: pip install -U yt-dlp")


def download_video(
    url: str,
    out_dir: Path,
    *,
    height: int,
    cookies: str,
    cookies_from_browser: str,
    proxy: str,
    yt_dlp_binary: str,
) -> Path:
    require("ffmpeg", "needed to merge separate YouTube video+audio tracks")
    yt = resolve_yt_dlp(yt_dlp_binary)
    out_dir.mkdir(parents=True, exist_ok=True)
    outtmpl = str(out_dir / "%(title)s.%(height)sp.%(ext)s")

    args = yt + [
        "--no-playlist",
        "--newline",
        "-f", format_selector(height),
        "--merge-output-format", "mp4",
        "-o", outtmpl,
        "--print", "after_move:%(filepath)s",
    ]
    if cookies:
        args += ["--cookies", cookies]
    elif cookies_from_browser:
        args += ["--cookies-from-browser", cookies_from_browser]
    if proxy:
        args += ["--proxy", proxy]
    if which("deno"):
        args += ["--js-runtimes", "deno", "--remote-components", "ejs:github"]
    args.append(url)

    print("+", " ".join(args), flush=True)
    proc = subprocess.run(args, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr or proc.stdout or "yt-dlp failed\n")
        raise SystemExit(proc.returncode)

    # Prefer the after_move filepath line; fall back to newest mp4 in out_dir.
    path = ""
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line and Path(line).is_file():
            path = line
    if not path:
        mp4s = sorted(out_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not mp4s:
            raise SystemExit("yt-dlp finished but no mp4 was found")
        path = str(mp4s[0])
    return Path(path)


def sha256_file(path: Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def ffprobe(path: Path) -> dict[str, Any]:
    require("ffprobe", "install ffmpeg (includes ffprobe)")
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration,size,bit_rate",
        "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate",
        "-of", "json",
        str(path),
    ]
    proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return json.loads(proc.stdout)


def summarize_probe(probe: dict[str, Any]) -> dict[str, Any]:
    video = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), {})
    audio = next((s for s in probe.get("streams", []) if s.get("codec_type") == "audio"), {})
    fmt = probe.get("format", {})
    return {
        "video_codec": video.get("codec_name"),
        "width": video.get("width"),
        "height": video.get("height"),
        "avg_frame_rate": video.get("avg_frame_rate"),
        "audio_codec": audio.get("codec_name"),
        "duration_sec": float(fmt["duration"]) if fmt.get("duration") else None,
        "size": int(fmt["size"]) if fmt.get("size") else None,
        "bit_rate": int(fmt["bit_rate"]) if fmt.get("bit_rate") else None,
    }


def upload_gofile(path: Path) -> dict[str, Any]:
    """Anonymous gofile upload. Fast from overseas Cloud Agent VMs."""
    with urllib.request.urlopen("https://api.gofile.io/servers", timeout=30) as resp:
        servers = json.load(resp)
    server = servers["data"]["servers"][0]["name"]
    boundary = f"----idmverify{int(time.time())}"
    file_bytes = path.read_bytes()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + file_bytes + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"https://{server}.gofile.io/uploadFile",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=600) as resp:
        payload = json.load(resp)
    elapsed = time.time() - t0
    if payload.get("status") != "ok":
        raise SystemExit(f"gofile upload failed: {payload}")
    data = payload["data"]
    size = path.stat().st_size
    return {
        "provider": "gofile",
        "download_page": data.get("downloadPage"),
        "file_id": data.get("id"),
        "code": data.get("code"),
        "md5": data.get("md5"),
        "size": data.get("size") or size,
        "elapsed_sec": round(elapsed, 2),
        "mbps": round(size / max(elapsed, 0.001) / 1024 / 1024, 3),
    }


def upload_aliyun(path: Path, refresh_token: str, folder: str = "idm-uploads") -> dict[str, Any]:
    """Upload via aligo. Slow from US Cloud Agent VMs; prefer gofile there."""
    try:
        from aligo import Aligo
    except ImportError as exc:
        raise SystemExit("aligo is required for --share aliyun; run: pip install aligo") from exc

    conf = Path.home() / ".aligo"
    conf.mkdir(parents=True, exist_ok=True)
    ali = Aligo(refresh_token=refresh_token)
    dest = ali.get_folder_by_path(folder)
    if dest is None:
        created = ali.create_folder(name=folder)
        parent_id = getattr(created, "file_id", None)
        if hasattr(parent_id, "file_id"):
            parent_id = parent_id.file_id
    else:
        parent_id = dest.file_id

    t0 = time.time()
    result = ali.upload_file(file_path=str(path), parent_file_id=parent_id, name=path.name)
    elapsed = time.time() - t0
    size = path.stat().st_size
    return {
        "provider": "aliyunpan",
        "folder": folder,
        "file_id": getattr(result, "file_id", None),
        "name": getattr(result, "name", path.name),
        "size": getattr(result, "size", size),
        "elapsed_sec": round(elapsed, 2),
        "mbps": round(size / max(elapsed, 0.001) / 1024 / 1024, 3),
        "note": "Overseas VMs are often <0.2 MB/s to Beijing; use --share gofile there.",
    }


def write_report(report: dict[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "verify-report.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--url", help="Video page URL (YouTube, Bilibili, …)")
    src.add_argument("--file", help="Skip download; verify + share an existing file")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Download / report directory")
    p.add_argument("--height", type=int, default=0, help="Prefer height (2160 for 4K). 0 = best")
    p.add_argument("--cookies", default="", help="Netscape cookies.txt path")
    p.add_argument("--cookies-from-browser", default="", help="chrome / firefox / edge / …")
    p.add_argument("--proxy", default="", help="HTTP/SOCKS proxy for yt-dlp")
    p.add_argument("--yt-dlp-binary", default="", help="Override yt-dlp path")
    p.add_argument(
        "--share",
        choices=("gofile", "aliyun", "none"),
        default="gofile",
        help="Where to publish the file for human download (default: gofile)",
    )
    p.add_argument("--aliyun-folder", default="idm-uploads", help="Aliyun Drive folder name")
    p.add_argument(
        "--refresh-token-env",
        default="ALIYUNDRIVE_REFRESH_TOKEN",
        help="Env var holding the Aliyun Drive refresh_token",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir = args.out_dir

    if args.file:
        media = Path(args.file).expanduser().resolve()
        if not media.is_file():
            raise SystemExit(f"file not found: {media}")
    else:
        if not args.cookies and not args.cookies_from_browser:
            print(
                "warning: no cookies set; YouTube often requires login cookies",
                file=sys.stderr,
            )
        media = download_video(
            args.url,
            out_dir,
            height=args.height,
            cookies=args.cookies,
            cookies_from_browser=args.cookies_from_browser,
            proxy=args.proxy,
            yt_dlp_binary=args.yt_dlp_binary,
        )

    probe = ffprobe(media)
    summary = summarize_probe(probe)
    digest = sha256_file(media)
    report: dict[str, Any] = {
        "file": str(media),
        "name": media.name,
        "sha256": digest,
        "probe": summary,
        "share": None,
    }

    if args.share == "gofile":
        print(f"uploading {media.name} to gofile…", flush=True)
        report["share"] = upload_gofile(media)
    elif args.share == "aliyun":
        token = os.environ.get(args.refresh_token_env, "").strip()
        if not token:
            raise SystemExit(f"set {args.refresh_token_env} for --share aliyun")
        print(f"uploading {media.name} to Aliyun Drive/{args.aliyun_folder}…", flush=True)
        report["share"] = upload_aliyun(media, token, folder=args.aliyun_folder)

    report_path = write_report(report, out_dir)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"\nreport written to {report_path}", flush=True)
    share = report.get("share") or {}
    if share.get("download_page"):
        print(f"download: {share['download_page']}", flush=True)
    elif share.get("provider") == "aliyunpan":
        print(f"aliyun path: /{share.get('folder')}/{share.get('name')}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except urllib.error.URLError as exc:
        raise SystemExit(f"network error: {exc}") from exc
