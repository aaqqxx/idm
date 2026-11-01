"""Download task model and the segmented download engine.

This mirrors the behaviour of the Go engine in ``internal/download`` so the GUI
behaves identically: multi-connection segmented transfers, idle watchdogs,
retry with backoff, resume from a validated checkpoint, and aggregate rate
limiting.

Three protocols are supported and picked automatically from the URL:

* ``http`` / ``https`` -- parallel ``Range`` requests
* ``ftp`` -- ``REST``-based segmented transfer, one session per connection
* ``m3u8`` / ``mpd`` -- HLS and DASH streams, fetched segment by segment
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
import urllib.parse
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Callable, Optional


class TaskState(Enum):
    """Lifecycle of a single download task."""

    PENDING = "pending"
    DOWNLOADING = "downloading"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    QUEUED = "queued"


#: States that still count as "not finished" for list filtering.
ACTIVE_STATES = {TaskState.PENDING, TaskState.DOWNLOADING, TaskState.QUEUED}


@dataclass
class Progress:
    """A progress snapshot handed to listeners."""

    completed: int = 0
    total: int = 0
    active: int = 0
    speed: float = 0.0  # bytes/second
    segment: int = 0
    segments: int = 0
    phase: str = ""

    @property
    def fraction(self) -> float:
        if self.total <= 0:
            return 0.0
        return min(1.0, self.completed / self.total)

    @property
    def percent(self) -> int:
        return int(self.fraction * 100)

    @property
    def eta_seconds(self) -> float:
        if self.speed <= 0 or self.total <= 0:
            return 0.0
        return max(0.0, (self.total - self.completed) / self.speed)


@dataclass
class DownloadOptions:
    """User-configurable engine tuning, mirroring the Go engine config."""

    max_connections: int = 8
    hard_cap: int = 16
    min_chunk_size: int = 10240  # 10 KiB, IDM's per-connection floor
    min_work_unit: int = 262144  # 256 KiB, smallest runtime split
    idle_timeout: float = 30.0
    max_retries: int = 5
    buffer_size: int = 131072
    max_bytes_per_second: int = 0  # 0 = unlimited
    prefer_height: int = 0  # HLS/DASH rendition selection
    enable_resume: bool = True
    state_directory: str = ""
    referer: str = ""
    headers: dict = field(default_factory=dict)
    cookies: list = field(default_factory=list)
    username: str = ""
    password: str = ""
    user_agent: str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) IDM-GUI/1.0"
    # HTTP/SOCKS proxy for every request, e.g. "http://127.0.0.1:7890" (Clash)
    # or "socks5://127.0.0.1:1080". Empty means a direct connection.
    proxy: str = ""
    # yt-dlp reads login cookies straight from a browser profile to get past
    # YouTube's "confirm you're not a bot" wall. One of: "", "firefox",
    # "chrome", "edge", "chromium", "brave", "opera", "vivaldi", "safari".
    # Empty disables it.
    cookies_from_browser: str = ""


@dataclass
class Task:
    """One download task as shown in the table."""

    task_id: int
    url: str
    file_name: str
    save_dir: str
    total: int = 0
    completed: int = 0
    state: TaskState = TaskState.PENDING
    speed: float = 0.0
    description: str = ""
    category: str = "未分类"
    protocol: str = "http"
    created_at: float = field(default_factory=time.time)
    connections: int = 0
    error: str = ""
    options: DownloadOptions = field(default_factory=DownloadOptions)
    #: Scheduling weight: higher runs first when slots are scarce.
    #: -1 low, 0 normal, 1 high, 2 highest.
    priority: int = 0
    #: Alternate addresses tried in order when :attr:`url` keeps failing.
    mirrors: list = field(default_factory=list)

    # Not persisted; used for display only.
    last_contact: str = ""

    @property
    def eta_seconds(self) -> float:
        if self.speed <= 0 or self.total <= 0:
            return 0.0
        return max(0.0, (self.total - self.completed) / self.speed)

    @property
    def progress_fraction(self) -> float:
        if self.total <= 0:
            return 0.0
        return min(1.0, self.completed / self.total)

    def size_text(self) -> str:
        return human_size(self.total)

    def speed_text(self) -> str:
        if self.state != TaskState.DOWNLOADING or self.speed <= 0:
            return ""
        return human_size(self.speed) + "/s"

    def eta_text(self) -> str:
        if self.state != TaskState.DOWNLOADING:
            return ""
        return human_eta(self.eta_seconds)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["state"] = self.state.value
        d["options"] = asdict(self.options)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Task":
        opts = DownloadOptions(**d.get("options", {}))
        known = {f for f in cls.__dataclass_fields__}
        payload = {k: v for k, v in d.items() if k in known and k != "options"}
        payload.pop("state", None)
        state = TaskState(d.get("state", "pending"))
        return cls(state=state, options=opts, **payload)


#: Human labels for ``Task.priority``.
PRIORITY_LABELS = {-1: "低", 0: "普通", 1: "高", 2: "最高"}


#-- 把任意输入收敛到合法优先级，避免坏值把调度顺序搞乱 --#
def clamp_priority(value) -> int:
    try:
        return max(-1, min(int(value), 2))
    except (TypeError, ValueError):
        return 0


def human_size(num: float) -> str:
    """Render a byte count the way a download manager shows sizes."""
    if num <= 0:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(num)} {unit}"
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def human_eta(seconds: float) -> str:
    """Render a remaining time as ``H:MM:SS`` (or ``M:SS`` under an hour)."""
    if seconds <= 0 or seconds == float("inf"):
        return ""
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def guess_category(file_name: str) -> str:
    """Classify a file into the IDM-style categories used by the tree view."""
    ext = os.path.splitext(file_name)[1].lower()
    if ext in {".zip", ".rar", ".7z", ".gz", ".bz2", ".xz", ".tar", ".iso"}:
        return "压缩文件"
    if ext in {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".pdf", ".txt", ".md", ".rtf"}:
        return "文档"
    if ext in {".mp3", ".flac", ".wav", ".aac", ".ogg", ".wma", ".m4a", ".opus"}:
        return "音乐"
    if ext in {".exe", ".msi", ".apk", ".deb", ".rpm", ".dmg", ".pkg", ".jar"}:
        return "程序"
    if ext in {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v", ".ts", ".m3u8", ".mpd"}:
        return "视频"
    return "文档"


#: Characters Windows rejects in a file name. They are replaced rather than
#: dropped so two different names cannot silently collapse into one.
ILLEGAL_NAME_CHARS = '<>:"/\\|?*'

#: Device names Windows refuses even with an extension (``CON.txt`` is as bad
#: as ``CON``), so they are escaped instead of accepted.
RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}

#: Longest name we will create, leaving headroom for the folder under MAX_PATH.
MAX_FILE_NAME = 180


#-- 把任意字符串整理成各平台都能落盘的文件名（按 Windows 最严格规则） --#
def sanitize_file_name(name: str, fallback: str = "download") -> str:
    """Make ``name`` safe to create on disk on any platform.

    A name taken from a URL path or from ``Content-Disposition`` can contain
    ``<>:"/\\|?*``, control characters, a trailing dot, or a reserved device
    name such as ``CON``. ``open()`` then fails with "invalid argument", which
    used to surface as a plain "download failed" for perfectly good links.
    """
    text = "".join(
        ("_" if ch in ILLEGAL_NAME_CHARS else ch)
        for ch in (name or "")
        if ord(ch) >= 32
    )
    # Windows silently drops trailing dots and spaces; do it explicitly so the
    # name we show is the name we create.
    text = text.strip().rstrip(" .")
    if not text:
        return fallback

    stem, _dot, ext = text.rpartition(".")
    if not stem and ext:
        # ".bashrc" has no extension, it is all stem.
        stem, ext = text, ""
    stem = stem.rstrip(" .")
    # Windows compares the part before the *first* dot against device names.
    if stem.split(".")[0].lower() in RESERVED_NAMES:
        stem = f"_{stem}"
    if not stem:
        return fallback

    suffix = f".{ext}" if ext else ""
    max_stem = max(1, MAX_FILE_NAME - len(suffix))
    if len(stem) > max_stem:
        stem = stem[:max_stem].rstrip(" .") or fallback
    return f"{stem}{suffix}"


#-- 目标已存在时给出不覆盖的备用名：name (1).ext --#
def unique_destination(directory: str, file_name: str, limit: int = 200) -> str:
    """Return a path that does not exist yet instead of overwriting a file.

    Different URLs share a basename all the time (``download``, ``index.php``),
    and publishing used to replace whatever was already there -- a finished
    download lost without a word. A half-written ``.part`` counts as occupied
    too, otherwise two concurrent tasks on the same name clobber each other's
    staging file.
    """

    def occupied(name: str) -> bool:
        path = os.path.join(directory, name)
        return os.path.exists(path) or os.path.exists(path + ".part")

    if not occupied(file_name):
        return os.path.join(directory, file_name)
    stem, ext = os.path.splitext(file_name)
    for index in range(1, limit + 1):
        candidate_name = f"{stem} ({index}){ext}"
        if not occupied(candidate_name):
            return os.path.join(directory, candidate_name)
    return os.path.join(directory, f"{stem} ({int(time.time())}){ext}")


class Cancelled(Exception):
    """Raised internally when a task is paused or removed."""


class DownloadError(Exception):
    """A transfer failed in a way the user should see."""


class RateLimiter:
    """Shared token bucket so the aggregate rate stays under the cap.

    All connections of a task pull from one limiter; that is what makes
    ``max_bytes_per_second`` an aggregate limit rather than a per-connection
    one.
    """

    def __init__(self, rate: int):
        self.rate = max(0, int(rate))
        self._tokens = float(self.rate)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def take(self, count: int) -> None:
        if self.rate <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                # Refill for the elapsed time, capped at one second's worth so
                # an idle task cannot bank unlimited credit.
                self._tokens = min(
                    float(self.rate),
                    self._tokens + (now - self._last) * self.rate,
                )
                self._last = now
                if self._tokens >= count:
                    self._tokens -= count
                    return
                deficit = count - self._tokens
                wait = deficit / self.rate
            time.sleep(min(wait, 0.25))

    def set_rate(self, rate: int) -> None:
        with self._lock:
            self.rate = max(0, int(rate))
            self._tokens = min(self._tokens, float(self.rate))


class Checkpoint:
    """Persisted segment state so an interrupted transfer can resume.

    Only segments whose validator still matches the remote object are reused;
    resuming against a changed file would silently corrupt the output.
    """

    VERSION = 1

    def __init__(self, path: str):
        self.path = path

    def load(self, url: str, size: int, validator: str) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return {}
        if data.get("version") != self.VERSION:
            return {}
        if data.get("url") != url:
            return {}
        if data.get("size") != size:
            return {}
        # A mismatching validator means the remote object changed; start over.
        if validator and data.get("validator") and data["validator"] != validator:
            return {}
        return data

    def save(self, url: str, size: int, validator: str, segments: list) -> None:
        payload = {
            "version": self.VERSION,
            "url": url,
            "size": size,
            "validator": validator,
            "segments": segments,
            "saved_at": time.time(),
        }
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        # Atomic rename: a crash can never leave a half-written checkpoint.
        os.replace(tmp, self.path)

    def clear(self) -> None:
        try:
            os.remove(self.path)
        except OSError:
            pass


def checkpoint_path(directory: str, url: str, file_name: str) -> str:
    """Derive a stable, filesystem-safe checkpoint path for a task."""
    import hashlib

    os.makedirs(directory, exist_ok=True)
    digest = hashlib.sha256(f"{url}|{file_name}".encode("utf-8")).hexdigest()[:32]
    return os.path.join(directory, f"{digest}.json")


def choose_connections(remaining: int, opts: DownloadOptions) -> int:
    """Reproduce IDM's connection-count decision.

    ``n = remaining / min_chunk`` capped by the user ceiling and the absolute
    cap. A tail smaller than one work unit is finished single-threaded.
    """
    cap = max(1, min(opts.max_connections or 1, opts.hard_cap or 32))
    if remaining <= 0:
        return 1
    if remaining < opts.min_chunk_size + 1:
        return 1
    return max(1, min(cap, remaining // opts.min_chunk_size))