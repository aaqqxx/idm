"""Task manager: persistence, scheduling, and the download worker pool.

The GUI talks only to this class. It owns the task list, decides which tasks
run concurrently, and routes each one to the right engine.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
from typing import Callable, Optional

from .downloader import (
    Cancelled,
    DownloadError,
    DownloadOptions,
    Progress,
    Task,
    TaskState,
    guess_category,
)
from .ftp_engine import FTPDownloader
from .http_engine import HttpDownloader, guess_file_name
from .stream_engine import StreamDownloader
from .ytdlp_engine import YtDlpDownloader


class TaskManager:
    """Owns the task list and drives the download workers."""

    def __init__(
        self,
        data_dir: str,
        on_change: Optional[Callable[[], None]] = None,
        concurrency: int = 4,
    ):
        self.data_dir = data_dir
        self.on_change = on_change or (lambda: None)
        self.concurrency = concurrency

        os.makedirs(data_dir, exist_ok=True)
        self._path = os.path.join(data_dir, "tasks.json")
        self._lock = threading.Lock()
        self._tasks: list[Task] = []
        self._next_id = 1
        self._running: dict[int, threading.Thread] = {}
        self._cancels: dict[int, threading.Event] = {}
        self._stop = threading.Event()

        self._load()
        self._scheduler = threading.Thread(target=self._schedule_loop, daemon=True)
        self._scheduler.start()

    # -- persistence ----------------------------------------------------------

    def _load(self) -> None:
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        for entry in data.get("tasks", []):
            try:
                task = Task.from_dict(entry)
            except Exception:
                continue
            # A task persisted as "downloading" had no worker attached when the
            # process ended. Restoring it as-is would leave it permanently
            # stuck with nothing progressing it, so surface it as paused and
            # let the user resume it (the checkpoint allows continuing).
            if task.state == TaskState.DOWNLOADING:
                task.state = TaskState.PAUSED
                task.speed = 0.0
            self._tasks.append(task)
        self._next_id = max((t.task_id for t in self._tasks), default=0) + 1

    def _save(self) -> None:
        payload = {"tasks": [t.to_dict() for t in self._tasks]}
        # The data directory can vanish under a running app -- the user may
        # clear it, or a cleaner may reap it. Recreate it so a save never
        # crashes a download just because the folder was removed.
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self._path)

    def _notify(self) -> None:
        try:
            self.on_change()
        except Exception:
            pass

    # -- task list ------------------------------------------------------------

    def tasks(self) -> list[Task]:
        with self._lock:
            return list(self._tasks)

    def add(self, url: str, save_dir: str, options: Optional[DownloadOptions] = None) -> Task:
        """Create a task. The file name is guessed from the URL."""
        options = options or DownloadOptions()
        file_name = guess_file_name(url)
        task = Task(
            task_id=self._next_id,
            url=url,
            file_name=file_name,
            save_dir=save_dir,
            category=guess_category(file_name),
            protocol=self._protocol_of(url),
            options=options,
        )
        self._next_id += 1
        with self._lock:
            self._tasks.append(task)
            self._save()
        self._notify()
        return task

    def remove(self, task_id: int) -> None:
        self.pause(task_id)
        with self._lock:
            self._tasks = [t for t in self._tasks if t.task_id != task_id]
            self._save()
        self._notify()

    def clear_completed(self) -> None:
        with self._lock:
            self._tasks = [t for t in self._tasks if t.state != TaskState.COMPLETED]
            self._save()
        self._notify()

    def pause(self, task_id: int) -> None:
        event = self._cancels.get(task_id)
        if event:
            event.set()
        with self._lock:
            task = self._find(task_id)
            if task and task.state == TaskState.DOWNLOADING:
                task.state = TaskState.PAUSED
                self._save()
        self._notify()

    def resume(self, task_id: int) -> None:
        with self._lock:
            task = self._find(task_id)
            if task and task.state in {TaskState.PAUSED, TaskState.FAILED}:
                task.state = TaskState.QUEUED
                task.error = ""
                self._save()
        self._notify()

    def pause_all(self) -> None:
        for task in self.tasks():
            if task.state == TaskState.DOWNLOADING:
                self.pause(task.task_id)

    def resume_all(self) -> None:
        for task in self.tasks():
            if task.state in {TaskState.PAUSED, TaskState.FAILED, TaskState.PENDING}:
                self.resume(task.task_id)

    # -- import / export ------------------------------------------------------

    #: Exported tasks always carry this marker so a foreign JSON file is not
    #: mistaken for a task list on import.
    EXPORT_MAGIC = "idm-gui/tasks"

    def export_tasks(self, include_done: bool = True) -> dict:
        """Serialise the task list into a portable, human-readable document.

        Resume progress is intentionally *not* exported: the staged ``.part``
        file and checkpoint live next to the destination and do not travel with
        this file. Imported unfinished tasks restart from scratch on their
        machine, while the URL and options come across intact.
        """
        tasks = []
        for task in self.tasks():
            if not include_done and task.state == TaskState.COMPLETED:
                continue
            data = task.to_dict()
            # Keep it portable and unambiguous.
            data["state"] = task.state.value
            data.pop("completed", None)
            tasks.append(data)
        return {
            "magic": self.EXPORT_MAGIC,
            "version": 1,
            "tasks": tasks,
        }

    def import_tasks(self, document: dict, save_dir: Optional[str] = None) -> list[Task]:
        """Merge tasks from an exported document; returns the new tasks.

        Imported tasks are added as paused so a large batch does not start
        downloading the moment it is imported. Duplicate URLs are skipped.
        ``save_dir`` overrides every imported destination, which is what you
        want when moving a list to a different machine or folder layout.
        """
        if not isinstance(document, dict) or document.get("magic") != self.EXPORT_MAGIC:
            raise ValueError("文件不是 IDM-GUI 导出的任务列表")
        entries = document.get("tasks")
        if not isinstance(entries, list):
            raise ValueError("任务列表格式损坏")

        existing = {task.url for task in self.tasks()}
        created: list[Task] = []
        with self._lock:
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                url = (entry.get("url") or "").strip()
                if not url or url in existing:
                    continue
                data = dict(entry)
                # Imported work has no staged file here, so start paused and
                # never claim partial progress we do not have.
                data["state"] = TaskState.PAUSED.value
                data["completed"] = 0
                data["total"] = 0
                data["task_id"] = self._next_id
                if save_dir:
                    data["save_dir"] = save_dir
                try:
                    task = Task.from_dict(data)
                except Exception:
                    continue
                task.category = guess_category(task.file_name)
                task.protocol = self._protocol_of(task.url)
                self._next_id += 1
                self._tasks.append(task)
                existing.add(url)
                created.append(task)
            self._save()
        self._notify()
        return created

    def set_speed_limit(self, task_id: int, bytes_per_second: int) -> None:
        with self._lock:
            task = self._find(task_id)
            if task:
                task.options.max_bytes_per_second = max(0, bytes_per_second)
                self._save()
        self._notify()

    def _find(self, task_id: int) -> Optional[Task]:
        for task in self._tasks:
            if task.task_id == task_id:
                return task
        return None

    # -- scheduling -----------------------------------------------------------

    def _schedule_loop(self) -> None:
        while not self._stop.is_set():
            self._start_pending()
            self._stop.wait(0.5)

    def _start_pending(self) -> None:
        with self._lock:
            running = sum(1 for t in self._tasks if t.state == TaskState.DOWNLOADING)
            slots = max(0, self.concurrency - running)
            queued = [
                t
                for t in self._tasks
                if t.state in {TaskState.PENDING, TaskState.QUEUED}
            ][:slots]
            for task in queued:
                task.state = TaskState.DOWNLOADING
            self._save()
        for task in queued:
            self._launch(task)
        if queued:
            self._notify()

    def _launch(self, task: Task) -> None:
        cancel = threading.Event()
        self._cancels[task.task_id] = cancel

        def run() -> None:
            try:
                self._run_task(task, cancel)
                with self._lock:
                    task.state = TaskState.COMPLETED
                    task.speed = 0
                    task.error = ""
                    self._save()
            except Cancelled:
                with self._lock:
                    if task.state == TaskState.DOWNLOADING:
                        task.state = TaskState.PAUSED
                    task.speed = 0
                    self._save()
            except DownloadError as exc:
                with self._lock:
                    task.state = TaskState.FAILED
                    task.error = str(exc)
                    task.speed = 0
                    self._save()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    task.state = TaskState.FAILED
                    task.error = str(exc)
                    task.speed = 0
                    self._save()
            finally:
                self._cancels.pop(task.task_id, None)
                self._notify()

        thread = threading.Thread(target=run, daemon=True)
        self._running[task.task_id] = thread
        thread.start()

    def _run_task(self, task: Task, cancel: threading.Event) -> None:
        dest = os.path.join(task.save_dir, task.file_name)
        opts = task.options

        def should_cancel() -> bool:
            return cancel.is_set()

        def on_progress(progress: Progress) -> None:
            with self._lock:
                task.completed = progress.completed
                if progress.total > 0:
                    task.total = progress.total
                task.speed = progress.speed
                task.connections = progress.active
                task.last_contact = time.strftime("%H:%M:%S")
            self._notify()

        def on_filename(name: str) -> None:
            # Video pages are named from the real title by yt-dlp; reflect it
            # so the task row shows the actual file rather than a URL guess.
            if name and name != task.file_name:
                with self._lock:
                    task.file_name = name
                    task.category = guess_category(name)
                self._notify()

        engine = self._engine_for(
            task, dest, opts, should_cancel, on_progress, on_filename
        )
        engine.run()

    def _engine_for(self, task, dest, opts, should_cancel, on_progress, on_filename=None):
        scheme = urllib.parse.urlparse(task.url).scheme.lower()
        if scheme == "ftp":
            return FTPDownloader(
                task.url, dest, opts, should_cancel=should_cancel, on_progress=on_progress
            )
        if scheme == "ftps":
            raise DownloadError("暂不支持加密的 FTPS 连接，请改用 ftp:// 明文地址")

        # A video page (YouTube and similar) needs yt-dlp: the media is behind
        # a page and split into tracks. Checked before the raw-stream cases so
        # a supported site is routed even when its URL has no stream suffix.
        if self._looks_like_video_page(task.url):
            return YtDlpDownloader(
                task.url, dest, opts,
                should_cancel=should_cancel, on_progress=on_progress,
                on_filename=on_filename,
            )

        # Stream detection is by content, so a signed URL without an extension
        # still routes correctly.
        if self._looks_like_stream_url(task.url):
            return StreamDownloader(
                task.url, dest, opts, should_cancel=should_cancel, on_progress=on_progress
            )
        return HttpDownloader(
            task.url, dest, opts, should_cancel=should_cancel, on_progress=on_progress
        )

    #: Hosts whose media sits behind a page and is best handled by yt-dlp. Not
    #: exhaustive -- yt-dlp supports ~1800 sites -- but these cover the common
    #: cases where a naive HTTP GET of the page URL would just fetch HTML.
    _VIDEO_PAGE_HOSTS = (
        "youtube.com", "youtu.be", "m.youtube.com", "music.youtube.com",
        "vimeo.com", "dailymotion.com", "dai.ly", "bilibili.com", "b23.tv",
        "youku.com", "iqiyi.com", "twitter.com", "x.com", "facebook.com",
        "instagram.com", "tiktok.com", "nicovideo.jp", "twitch.tv",
        "soundcloud.com", "bandcamp.com",
    )

    def _looks_like_video_page(self, url: str) -> bool:
        try:
            host = (urllib.parse.urlparse(url).hostname or "").lower()
        except ValueError:
            return False
        if not host:
            return False
        return any(host == h or host.endswith("." + h) for h in self._VIDEO_PAGE_HOSTS)

    def _looks_like_stream_url(self, url: str) -> bool:
        path = urllib.parse.urlparse(url).path.lower()
        return path.endswith((".m3u8", ".m3u", ".mpd"))

    def _protocol_of(self, url: str) -> str:
        scheme = urllib.parse.urlparse(url).scheme.lower()
        if scheme in ("ftp", "ftps"):
            return "ftp"
        if self._looks_like_video_page(url):
            return "video"
        if self._looks_like_stream_url(url):
            return "stream"
        return "http"

    def shutdown(self) -> None:
        self._stop.set()
        for event in list(self._cancels.values()):
            event.set()
        for thread in list(self._running.values()):
            # A thread that was recorded but never started cannot be joined.
            if thread.is_alive():
                thread.join(timeout=2)