"""Download video pages (YouTube and ~1800 other sites) via yt-dlp.

The other engines in this package handle a single known URL: an HTTP file, an
FTP path, or an HLS/DASH manifest. A video *page* is different -- the actual
media lives behind a page (or several pages of scripting) and is usually split
into separate video and audio tracks that must be muxed afterwards. Re-deriving
YouTube's signing, throttling and format negotiation from scratch is a moving
target, so this engine delegates that to yt-dlp, the de-facto tool for it, and
uses ffmpeg to merge the tracks into one playable file.

yt-dlp and ffmpeg are optional: the engine raises a clear, actionable error if
either is missing, and the rest of the app keeps working without them.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from typing import Callable, Optional

from .downloader import Cancelled, DownloadError, DownloadOptions, Progress


def yt_dlp_available() -> bool:
    try:
        import yt_dlp  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


#: Preferred format: a merged mp4 up to the configured height, falling back to
#: the best single muxed file if separate tracks/merging are unavailable.
def _format_selector(prefer_height: int) -> str:
    # Height filters apply only to video. Tagging audio with [height<=N]
    # makes the first merge candidate fail and can strand yt-dlp on a low
    # progressive mux even when higher separate tracks exist. Prefer English
    # audio when present, otherwise any bestaudio.
    audio = "ba[language^=en]/ba"
    if prefer_height:
        h = f"[height<={prefer_height}]"
        return f"bv*{h}+{audio}/b{h}/bv*+{audio}/b/best"
    return f"bv*+{audio}/b/best"


class YtDlpDownloader:
    """Downloads a video page with yt-dlp, reporting through the app's model."""

    def __init__(
        self,
        url: str,
        dest_path: str,
        opts: DownloadOptions,
        limiter=None,
        should_cancel: Optional[Callable[[], bool]] = None,
        on_progress: Optional[Callable[[Progress], None]] = None,
        on_filename: Optional[Callable[[str], None]] = None,
    ):
        self.url = url
        self.dest_path = dest_path
        self.opts = opts
        self.should_cancel = should_cancel or (lambda: False)
        self.on_progress = on_progress or (lambda p: None)
        self.on_filename = on_filename or (lambda name: None)
        self._dest_dir = os.path.dirname(os.path.abspath(self.dest_path)) or "."
        self._stem = os.path.splitext(os.path.basename(self.dest_path))[0]

        self._lock = threading.Lock()
        self._cancel_flag = threading.Event()
        self._completed = 0
        self._total = 0
        self._speed = 0.0
        self._last_emit = 0.0
        self._filenames: set[str] = set()
        # A merged download fetches the video track and the audio track as two
        # separate streams. Bytes from finished tracks are banked here so the
        # bar keeps climbing instead of restarting at the second track.
        self._base_completed = 0
        self._finished_files: set[str] = set()

    # -- progress -------------------------------------------------------------

    def _emit(self, phase: str = "") -> None:
        self.on_progress(
            Progress(
                completed=self._completed,
                total=self._total,
                active=1,
                speed=self._speed,
                phase=phase,
            )
        )

    def _combined_total(self, info: dict) -> int:
        """Sum the sizes of every track that will be downloaded.

        For a video+audio merge yt-dlp lists both streams; adding their sizes
        gives one stable total so the reported size does not jump from the
        video track's size down to the audio track's when the second begins.
        """
        total = 0
        for fmt in self._requested_formats(info):
            size = fmt.get("filesize") or fmt.get("filesize_approx")
            if size:
                total += int(size)
        return total

    def _requested_formats(self, info: dict) -> list:
        # yt-dlp exposes the streams under either key depending on the call.
        for key in ("requested_downloads", "requested_formats"):
            formats = info.get(key) or []
            if formats:
                return formats
        return []

    def _hook(self, status: dict) -> None:
        # yt-dlp calls this from its worker thread; raising Cancelled unwinds
        # the download the same way it does for the native engines.
        if self.should_cancel():
            raise Cancelled()
        state = status.get("status")
        if state == "downloading":
            info = status.get("info_dict") or {}
            combined = self._combined_total(info)
            if combined:
                self._total = combined
            else:
                # No per-track breakdown available: fall back to the current
                # track's own total on top of what earlier tracks banked, and
                # never let the reported size shrink.
                track_total = (
                    status.get("total_bytes")
                    or status.get("total_bytes_estimate")
                    or 0
                )
                if track_total:
                    self._total = max(
                        self._total, self._base_completed + int(track_total)
                    )
            downloaded = int(status.get("downloaded_bytes") or 0)
            self._completed = self._base_completed + downloaded
            self._speed = float(status.get("speed") or 0.0)
            now = time.monotonic()
            if now - self._last_emit >= 0.4:
                self._last_emit = now
                self._emit("下载中")
        elif state == "finished":
            name = status.get("filename")
            # Bank this track's bytes once, so the next track continues from
            # here rather than resetting the bar to zero.
            if not name or name not in self._finished_files:
                if name:
                    self._finished_files.add(name)
                self._base_completed += int(
                    status.get("downloaded_bytes")
                    or status.get("total_bytes")
                    or 0
                )
                if name:
                    self._filenames.add(name)
            self._completed = self._base_completed
            # Only call it a merge once every track has landed; a single
            # finished track whose sibling is still downloading is not a merge.
            info = status.get("info_dict") or {}
            expected = len(self._requested_formats(info))
            if expected and len(self._finished_files) >= expected:
                self._emit("合并音视频中")
            else:
                self._emit("下载中")

    def _post_hook(self, status: dict) -> None:
        # Post-processing (merge/remux) finished; report the final file name.
        info = status.get("info_dict") or {}
        final = info.get("filepath") or info.get("_filename")
        if final:
            self.on_filename(os.path.basename(final))

    # -- run ------------------------------------------------------------------

    def run(self) -> None:
        if not yt_dlp_available():
            raise DownloadError(
                "下载视频页需要 yt-dlp：请运行 pip install yt-dlp "
                "（并用 pip install -U yt-dlp 保持更新）"
            )

        # Fresh accumulators so a reused engine reports a clean run.
        self._base_completed = 0
        self._finished_files = set()
        self._completed = 0
        self._total = 0

        import yt_dlp

        save_dir = self._dest_dir
        os.makedirs(save_dir, exist_ok=True)

        has_ffmpeg = ffmpeg_available()
        ydl_opts = {
            # Let yt-dlp name the file from the real video title, then report
            # that name back so the task row shows something meaningful.
            "outtmpl": self._output_template(),
            "format": _format_selector(self.opts.prefer_height),
            "progress_hooks": [self._hook],
            "postprocessor_hooks": [self._post_hook],
            "noprogress": True,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "lazy_playlist": True,
            "continuedl": self.opts.enable_resume,
            "retries": max(0, self.opts.max_retries),
            "fragment_retries": max(0, self.opts.max_retries),
            # A handful of retries per extractor is plenty; the default can
            # make an unreachable site take minutes before reporting failure.
            "extractor_retries": 1,
            "concurrent_fragment_downloads": max(1, self.opts.max_connections),
            "socket_timeout": int(self.opts.idle_timeout) or 30,
            "overwrites": True,
            "proxy": self._ydl_proxy(),
            "restrictfilenames": False,
            "windowsfilenames": os.name == "nt",
            # Keep intermediate files predictable and clean.
            "paths": {"home": save_dir},
        }
        browser = (self.opts.cookies_from_browser or "").strip().lower()
        if browser:
            # yt-dlp takes (browser, profile, keyring, container); only the
            # browser name is required, the rest default sensibly.
            ydl_opts["cookiesfrombrowser"] = (browser, None, None, None)
        if has_ffmpeg:
            ydl_opts["merge_output_format"] = "mp4"
        else:
            # No ffmpeg: only a single muxed stream can be produced, never a
            # separate video+audio pair that would need merging.
            ydl_opts["format"] = self._single_stream_selector()

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(self.url, download=True)
                self._report_final_name(ydl, info)
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            # yt-dlp raises a wide family of errors; surface one clear message.
            message = str(exc).strip().splitlines()[0] if str(exc).strip() else "视频下载失败"
            raise DownloadError(message) from exc

        if self.should_cancel():
            raise Cancelled()
        self._completed = self._total or self._completed
        self._speed = 0.0
        self._emit("完成")

    def _report_final_name(self, ydl, info: dict) -> None:
        """Report the produced file's base name so the task row shows it.

        The post-processor hook usually fires, but a format that needed no
        merge may skip it, so fall back to asking yt-dlp for the path.
        """
        if info is None:
            return
        try:
            requested = info.get("requested_downloads") or []
            if requested:
                path = requested[0].get("filepath")
            else:
                path = ydl.prepare_filename(info)
        except Exception:  # noqa: BLE001
            path = None
        if path and os.path.exists(path):
            self.on_filename(os.path.basename(path))

    def _single_stream_selector(self) -> str:
        height = f"[height<={self.opts.prefer_height}]" if self.opts.prefer_height else ""
        return f"b{height}/best{height}/best"

    def _ydl_proxy(self) -> str:
        # yt-dlp accepts the same proxy URL; an empty string would confuse it,
        # so pass None when no proxy is configured.
        proxy = (self.opts.proxy or "").strip()
        return proxy or None

    def _output_template(self) -> str:
        # Name the file from the real video title; yt-dlp appends the real
        # extension. Windows forbids certain characters, which yt-dlp
        # substitutes automatically thanks to windowsfilenames.
        return os.path.join(self._dest_dir, "%(title)s.%(ext)s")
