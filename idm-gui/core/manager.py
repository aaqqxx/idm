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
    Checkpoint,
    DownloadError,
    DownloadOptions,
    PRIORITY_LABELS,
    Progress,
    Task,
    TaskState,
    checkpoint_path,
    clamp_priority,
    guess_category,
    sanitize_file_name,
    unique_destination,
)
from .ftp_engine import FTPDownloader
from .http_engine import (
    HttpDownloader,
    PermanentDownloadError,
    guess_file_name,
    is_disk_error,
    probe,
)
from .logbook import LogBook
from .stream_engine import StreamDownloader
from .ytdlp_engine import YtDlpDownloader


class TaskManager:
    """Owns the task list and drives the download workers."""

    #: A manager built without ``__init__`` (tests, migrations) still has a
    #: sink to log into: logging must never be the reason a download fails.
    log = LogBook(os.devnull)

    def __init__(
        self,
        data_dir: str,
        on_change: Optional[Callable[[], None]] = None,
        concurrency: int = 4,
    ):
        self.data_dir = data_dir
        self.on_change = on_change or (lambda: None)
        self.concurrency = concurrency

        # Auto-retry: a dropped connection or a busy server must not require a
        # human click. Only failures a retry can plausibly fix are retried, and
        # the wait doubles each time so a dead host is not hammered.
        self.auto_retry_enabled = True
        self.max_auto_retries = 3
        self.auto_retry_base_delay = 5.0
        self.auto_retry_max_delay = 60.0
        #: Automatic retries already spent per task (not persisted).
        self._retries: dict[int, int] = {}
        #: Earliest monotonic time a retried task may start again.
        self._retry_at: dict[int, float] = {}

        os.makedirs(data_dir, exist_ok=True)
        self._path = os.path.join(data_dir, "tasks.json")
        # Keep the trail next to the task list so both travel together.
        self.log = LogBook(
            os.path.join(os.path.dirname(os.path.abspath(data_dir)) or ".", "idm-gui.log")
        )
        self._lock = threading.Lock()
        self._tasks: list[Task] = []
        self._next_id = 1
        self._running: dict[int, threading.Thread] = {}
        self._cancels: dict[int, threading.Event] = {}
        self._stop = threading.Event()
        # Which engine run currently owns a task. A paused engine can take up
        # to the idle timeout to unwind, so without this a resume would start a
        # second engine on the same file and the late one would stomp on it.
        self._runs: dict[int, int] = {}
        self._run_seq = 0
        #: Human-readable note when the persisted list could not be read; the
        #: window shows it instead of silently starting with no tasks.
        self.load_warning = ""

        self._load()
        self._scheduler = threading.Thread(target=self._schedule_loop, daemon=True)
        self._scheduler.start()

    # -- persistence ----------------------------------------------------------

    #-- 加载任务列表，损坏时备份原文件并尽量恢复 --#
    def _load(self) -> None:
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            self.load_warning = self._quarantine_task_file(exc)
            return
        if not isinstance(data, dict):
            self.load_warning = self._quarantine_task_file("格式不是任务列表")
            return
        entries = data.get("tasks")
        if not isinstance(entries, list):
            self.load_warning = self._quarantine_task_file("任务列表格式损坏")
            return
        skipped = 0
        for entry in entries:
            if not isinstance(entry, dict):
                skipped += 1
                continue
            try:
                task = Task.from_dict(entry)
            except Exception:
                skipped += 1
                continue
            # A name that cannot exist on this filesystem would only fail later,
            # so repair it while loading instead of at download time.
            task.file_name = sanitize_file_name(task.file_name or "")
            # A task persisted as "downloading" had no worker attached when the
            # process ended. Restoring it as-is would leave it permanently
            # stuck with nothing progressing it, so surface it as paused and
            # let the user resume it (the checkpoint allows continuing).
            if task.state == TaskState.DOWNLOADING:
                task.state = TaskState.PAUSED
                task.speed = 0.0
            self._tasks.append(task)
        if skipped and not self.load_warning:
            self.load_warning = f"有 {skipped} 个任务条目无法读取，已跳过"
        self._next_id = max((t.task_id for t in self._tasks), default=0) + 1
        if skipped:
            self.log.warn(f"加载任务列表：{skipped} 个条目无法读取，已跳过")
        if self._tasks:
            self.log.info(f"加载任务列表：恢复 {len(self._tasks)} 个任务")

    #-- 把读不动的任务列表改名留档，避免下一次保存把它覆盖掉 --#
    def _quarantine_task_file(self, reason) -> str:
        """Move an unreadable task list out of the way instead of overwriting it.

        A truncated write (power loss, Task Manager) used to leave a file that
        failed to parse; the very next save then replaced it with an empty
        list, losing every task for good.
        """
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = f"{self._path}.corrupt-{stamp}"
        try:
            os.replace(self._path, backup)
        except OSError as exc:
            self.log.error(f"任务列表读取失败（{reason}），且无法备份：{exc}")
            return f"任务列表读取失败：{reason}"
        self.log.warn(
            f"任务列表损坏（{reason}），原文件已备份为 {os.path.basename(backup)}"
        )
        return f"任务列表损坏，原文件已备份为 {os.path.basename(backup)}"

    #-- 保存任务列表，写失败只记录不抛出，避免下载因此中断 --#
    def _save(self) -> None:
        payload = {"tasks": [t.to_dict() for t in self._tasks]}
        # The data directory can vanish under a running app -- the user may
        # clear it, or a cleaner may reap it. Recreate it so a save never
        # crashes a download just because the folder was removed.
        try:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self._path)
        except OSError as exc:
            # Losing the list on disk is bad, but aborting a healthy transfer
            # (or a GUI action) because of it would be worse.
            self.load_warning = f"任务列表保存失败：{exc}"
            self.log.error(f"任务列表保存失败：{exc}")

    def _notify(self) -> None:
        try:
            self.on_change()
        except Exception:
            pass

    # -- task list ------------------------------------------------------------

    def tasks(self) -> list[Task]:
        with self._lock:
            return list(self._tasks)

    def add(
        self,
        url: str,
        save_dir: str,
        options: Optional[DownloadOptions] = None,
        mirrors: Optional[list] = None,
    ) -> Task:
        """Create a task. The file name is guessed from the URL.

        ``mirrors`` are tried in order when the primary address fails, so a
        file that one host has dropped can still arrive from another.
        """
        options = options or DownloadOptions()
        file_name = sanitize_file_name(guess_file_name(url))
        task = Task(
            task_id=self._next_id,
            url=url,
            file_name=file_name,
            save_dir=save_dir,
            category=guess_category(file_name),
            protocol=self._protocol_of(url),
            options=options,
            mirrors=[m for m in (mirrors or []) if m and m != url],
        )
        self._next_id += 1
        with self._lock:
            self._tasks.append(task)
            self._save()
        self.log.info(f"任务已添加 #{task.task_id} {task.url} -> {file_name}")
        self._notify()
        return task

    #-- 给任务改名：统一做文件名清洗，正在下载时不允许改 --#
    def rename(self, task_id: int, file_name: str) -> bool:
        """Rename a task's target file, sanitising the name.

        Returns False when the task is running (its engine already holds the
        old path) or when no usable name was given.
        """
        if not (file_name or "").strip():
            return False
        cleaned = sanitize_file_name(file_name)
        with self._lock:
            task = self._find(task_id)
            if task is None or task.state == TaskState.DOWNLOADING:
                return False
            if cleaned == task.file_name:
                return True
            task.file_name = cleaned
            task.category = guess_category(cleaned)
            self._save()
        self.log.info(f"任务 #{task_id} 改名为 {cleaned}")
        self._notify()
        return True

    #-- 删除任务：先停引擎并等它退出，再移除，避免残留线程继续写文件 --#
    def remove(self, task_id: int) -> None:
        self.pause(task_id)
        thread = self._running.get(task_id)
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=2)
        with self._lock:
            # Drop the run token first: a thread that outlived the join must not
            # write state for a task that is no longer in the list.
            self._runs.pop(task_id, None)
            self._retries.pop(task_id, None)
            self._retry_at.pop(task_id, None)
            self._tasks = [t for t in self._tasks if t.task_id != task_id]
            self._save()
        self.log.info(f"任务 #{task_id} 已删除")
        self._notify()

    def clear_completed(self) -> None:
        with self._lock:
            for task in self._tasks:
                if task.state == TaskState.COMPLETED:
                    self._retries.pop(task.task_id, None)
                    self._retry_at.pop(task.task_id, None)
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

    #-- 手动继续：清掉自动重试计数，让人工操作从第 1 次算起 --#
    def resume(self, task_id: int) -> None:
        with self._lock:
            task = self._find(task_id)
            if task and task.state in {TaskState.PAUSED, TaskState.FAILED}:
                task.state = TaskState.QUEUED
                task.error = ""
                if task.description.startswith(self.RETRY_MARKER):
                    task.description = ""
                self._retries.pop(task_id, None)
                self._retry_at.pop(task_id, None)
                self._save()
        self._notify()

    #-- 全部停止：正在下载的立即取消，排队等待的也一起转为暂停 --#
    def pause_all(self) -> None:
        for task in self.tasks():
            if task.state == TaskState.DOWNLOADING:
                self.pause(task.task_id)
        with self._lock:
            changed = False
            for task in self._tasks:
                # Without this the queue kept starting new tasks right after
                # "stop all", which made the button look broken.
                if task.state in {TaskState.PENDING, TaskState.QUEUED}:
                    task.state = TaskState.PAUSED
                    changed = True
            if changed:
                self._save()
        self._notify()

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
                # An exported list can come from a machine whose names are
                # illegal here (or from a hand-edited file).
                task.file_name = sanitize_file_name(task.file_name or "")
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

    #-- 设置优先级：数值越大越先启动（用于并发槽位紧张时） --#
    def set_priority(self, task_id: int, priority: int) -> None:
        value = clamp_priority(priority)
        with self._lock:
            task = self._find(task_id)
            if task is None or task.priority == value:
                return
            task.priority = value
            self._save()
        self.log.info(
            f"任务 #{task_id} 优先级改为 {PRIORITY_LABELS.get(value, value)}"
        )
        self._notify()

    def _find(self, task_id: int) -> Optional[Task]:
        for task in self._tasks:
            if task.task_id == task_id:
                return task
        return None

    # -- run bookkeeping ------------------------------------------------------

    #: Prefix put in a task's description while it waits for an automatic retry.
    RETRY_MARKER = "自动重试 "

    #-- 判断一个失败是否值得自动重试（重试也没用的错误直接放弃） --#
    def _retryable(self, exc: BaseException) -> bool:
        """True when waiting and trying again could plausibly succeed.

        A 403, a missing file, or a full disk will answer the same way forever;
        retrying those only delays the error the user needs to see. A dropped
        connection, a stalled segment, or a 503 is exactly what IDM's automatic
        reconnect is for.
        """
        if isinstance(exc, PermanentDownloadError):
            return False
        if isinstance(exc, Cancelled):
            return False
        # Unsupported scheme/feature: no amount of retrying changes the answer.
        return "暂不支持" not in str(exc)

    #-- 失败后按退避排队重试；返回 False 表示应当就此置为失败 --#
    def _schedule_auto_retry(
        self, task: Task, token: int, exc: BaseException
    ) -> bool:
        if not self.auto_retry_enabled or not self._retryable(exc):
            return False
        with self._lock:
            # A newer run (or a removal) owns the task now; stay out of its way.
            if self._runs.get(task.task_id) != token:
                return False
            attempt = self._retries.get(task.task_id, 0) + 1
            if attempt > self.max_auto_retries:
                self._retries.pop(task.task_id, None)
                self._retry_at.pop(task.task_id, None)
                return False
            self._retries[task.task_id] = attempt
            # Doubling wait, capped, so a dead host is not hammered and a brief
            # hiccup is retried quickly.
            delay = min(
                self.auto_retry_base_delay * (2 ** (attempt - 1)),
                self.auto_retry_max_delay,
            )
            self._retry_at[task.task_id] = time.monotonic() + delay
            task.state = TaskState.QUEUED
            task.error = str(exc)
            task.speed = 0.0
            task.description = (
                f"{self.RETRY_MARKER}{attempt}/{self.max_auto_retries}"
            )
            self._save()
        self.log.warn(
            f"任务 #{task.task_id} 自动重试 {attempt}/{self.max_auto_retries}：{exc}"
        )
        return True

    #-- 登记一次新的引擎运行，返回本次运行的令牌 --#
    def _begin_run(self, task_id: int, cancel: threading.Event) -> int:
        """Register a new engine run for a task and return its token.

        A paused engine can take up to the idle timeout to unwind, so a resume
        that arrives before it exits used to start a second engine on the same
        file: two writers on one ``.part``, and the late thread deleting the
        *new* cancel event so "stop" stopped working. The token says which run
        owns the task, and only the owner may change its state.
        """
        with self._lock:
            self._run_seq += 1
            token = self._run_seq
            self._runs[task_id] = token
            self._cancels[task_id] = cancel
            return token

    #-- 结束一次运行，只清理本次运行自己的登记 --#
    def _end_run(self, task_id: int, token: int, cancel: threading.Event) -> None:
        with self._lock:
            # Compare the event object so a late thread can never drop the
            # cancel handle belonging to a newer run.
            if self._cancels.get(task_id) is cancel:
                self._cancels.pop(task_id, None)
                self._running.pop(task_id, None)
            if self._runs.get(task_id) == token:
                self._runs.pop(task_id, None)

    #-- 仅在本次运行仍拥有该任务时写入终态 --#
    def _apply_state(
        self, task: Task, token: int, state: TaskState, error: str = ""
    ) -> None:
        with self._lock:
            if self._runs.get(task.task_id) != token:
                return
            task.state = state
            task.error = error
            task.speed = 0.0
            if state == TaskState.COMPLETED:
                # A finished task has no retries left to spend.
                self._retries.pop(task.task_id, None)
                self._retry_at.pop(task.task_id, None)
                if task.description.startswith(self.RETRY_MARKER):
                    task.description = ""
            self._save()
        # Logged outside the lock: the file write must not hold up the manager.
        if state == TaskState.COMPLETED:
            self.log.info(
                f"任务 #{task.task_id} 完成 {task.file_name} ({task.total} 字节)"
            )
        elif state == TaskState.FAILED:
            self.log.error(f"任务 #{task.task_id} 失败 {task.url}：{error}")

    # -- scheduling -----------------------------------------------------------

    def _schedule_loop(self) -> None:
        while not self._stop.is_set():
            self._start_pending()
            self._stop.wait(0.5)

    #-- 调度一轮：把排队中的任务按空槽启动，跳过仍有线程在收尾的任务 --#
    def _start_pending(self) -> None:
        with self._lock:
            live = {
                task_id
                for task_id, thread in self._running.items()
                if thread.is_alive()
            }
            downloading = {
                t.task_id for t in self._tasks if t.state == TaskState.DOWNLOADING
            }
            # A paused task whose engine is still winding down keeps its slot.
            # Counting only "downloading" used to let the scheduler overshoot,
            # and the overlap is exactly what produced two writers on one file.
            running = len(downloading | live)
            slots = max(0, self.concurrency - running)
            now = time.monotonic()
            ready = [
                t
                for t in self._tasks
                if t.state in {TaskState.PENDING, TaskState.QUEUED}
                and t.task_id not in live
                # A task waiting out its retry backoff is not due yet.
                and self._retry_at.get(t.task_id, 0.0) <= now
            ]
            # Highest priority first; ties keep the order they were added in.
            # Without this a 10 MB file added last would wait behind the 5 GB
            # one regardless of what the user cares about.
            ready.sort(key=lambda t: (-t.priority, t.task_id))
            queued = ready[:slots]
            for task in queued:
                task.state = TaskState.DOWNLOADING
                self._retry_at.pop(task.task_id, None)
            if queued:
                self._save()
        for task in queued:
            self._launch(task)
        if queued:
            self._notify()

    #-- 主地址失败时切换到下一个备用地址：清掉半成品与断点，从头再来 --#
    def _try_next_mirror(self, task: Task, token: int, exc: BaseException) -> bool:
        """Retarget a failed task at its next mirror and requeue it.

        A half-written file and a checkpoint from another host describe bytes
        that mirror may not have, so both are discarded -- splicing two sources
        into one file would look like success and produce garbage.
        """
        if isinstance(exc, Cancelled) or is_disk_error(exc):
            return False
        with self._lock:
            if self._runs.get(task.task_id) != token:
                return False
            remaining = list(task.mirrors or [])
            if not remaining:
                return False
            replacement = remaining.pop(0)
            dest = os.path.join(task.save_dir, task.file_name)
            state_dir = task.options.state_directory or os.path.join(
                task.save_dir, ".checkpoints"
            )
            try:
                Checkpoint(checkpoint_path(state_dir, task.url, dest)).clear()
            except OSError:
                pass
            try:
                os.remove(dest + ".part")
            except OSError:
                pass
            task.mirrors = remaining
            task.url = replacement
            task.protocol = self._protocol_of(replacement)
            task.state = TaskState.QUEUED
            task.completed = 0
            task.total = 0
            task.speed = 0.0
            task.error = ""
            task.description = f"已换用备用地址（还剩 {len(remaining)} 个）"
            self._save()
        self.log.warn(
            f"任务 #{task.task_id} 主地址失败（{exc}），改用备用地址 {replacement}"
        )
        return True

    #-- 设置备用地址列表（界面里可随时改） --#
    def set_mirrors(self, task_id: int, mirrors: list) -> None:
        cleaned = [m for m in (mirrors or []) if m]
        with self._lock:
            task = self._find(task_id)
            if task is None:
                return
            cleaned = [m for m in cleaned if m != task.url]
            if task.mirrors == cleaned:
                return
            task.mirrors = cleaned
            self._save()
        self.log.info(f"任务 #{task_id} 备用地址 {len(cleaned)} 个")
        self._notify()

    #-- 启动一个任务的工作线程，并用运行令牌隔离新旧运行 --#
    def _launch(self, task: Task) -> None:
        cancel = threading.Event()
        token = self._begin_run(task.task_id, cancel)
        self.log.info(
            f"任务 #{task.task_id} 开始下载 {task.url} -> "
            f"{os.path.join(task.save_dir, task.file_name)}"
        )

        def run() -> None:
            try:
                self._run_task(task, cancel, token)
                self._apply_state(task, token, TaskState.COMPLETED, "")
            except Cancelled:
                with self._lock:
                    if self._runs.get(task.task_id) == token:
                        # Leave a newer state (the user may already have hit
                        # "resume", making this QUEUED) untouched.
                        if task.state == TaskState.DOWNLOADING:
                            task.state = TaskState.PAUSED
                        task.speed = 0.0
                        self._save()
            except DownloadError as exc:
                if self._schedule_auto_retry(task, token, exc):
                    return
                # Retrying this host is pointless (or it ran out of budget), so
                # an alternate address gets a chance before giving up.
                if self._try_next_mirror(task, token, exc):
                    return
                self._apply_state(task, token, TaskState.FAILED, str(exc))
            except Exception as exc:  # noqa: BLE001
                if self._try_next_mirror(task, token, exc):
                    return
                self._apply_state(task, token, TaskState.FAILED, str(exc))
            finally:
                self._end_run(task.task_id, token, cancel)
                self._notify()

        thread = threading.Thread(target=run, daemon=True)
        with self._lock:
            self._running[task.task_id] = thread
        thread.start()

    #-- 执行一次任务：路由到对应引擎并转发进度 --#
    def _run_task(self, task: Task, cancel: threading.Event, token: int) -> None:
        dest = os.path.join(task.save_dir, task.file_name)
        if task.protocol == "http":
            dest = self._prepare_http_destination(task, dest)
        opts = task.options

        def should_cancel() -> bool:
            return cancel.is_set()

        def on_progress(progress: Progress) -> None:
            with self._lock:
                # A late engine from a superseded run must not move the row.
                if self._runs.get(task.task_id) != token:
                    return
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
                    if self._runs.get(task.task_id) != token:
                        return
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

    #-- 决定真正落盘的名字：优先 Content-Disposition，且绝不覆盖已有文件 --#
    def _prepare_http_destination(self, task: Task, dest: str) -> str:
        """Pick the name a plain HTTP task will actually be written under.

        Both decisions happen before the engine opens any file:

        * a task whose name was merely guessed from the URL is renamed to the
          server's ``Content-Disposition`` name, which is what makes
          ``download.php?id=7`` land as ``report.pdf`` instead of ``download``;
        * a name that already exists on disk gets ``(1)`` appended, so a
          finished download is never replaced by another task that happens to
          share a basename.

        A resume (a ``.part`` already on disk) keeps its name: renaming then
        would orphan the bytes already downloaded.
        """
        had_part = os.path.exists(dest + ".part")
        renamed = False
        if not had_part and self._auto_named(task):
            remote = self._remote_name(task)
            if remote and remote != task.file_name:
                self._assign_name(task, remote)
                dest = os.path.join(task.save_dir, remote)
                renamed = True
        # A resume (our own .part already on disk) keeps its name; a fresh
        # task must not clobber another task's staging file or a finished
        # download, so it gets a "(1)" style name when anything is occupied.
        if renamed or not os.path.exists(dest + ".part"):
            final = unique_destination(task.save_dir, task.file_name)
            if os.path.basename(final) != task.file_name:
                self._assign_name(task, os.path.basename(final))
                dest = final
        return dest

    #-- 任务名是否只是从 URL 猜的（用户没改过） --#
    def _auto_named(self, task: Task) -> bool:
        return task.file_name == sanitize_file_name(guess_file_name(task.url))

    #-- 一次轻量探针：问服务器这个文件到底叫什么，失败就沿用现有名字 --#
    def _remote_name(self, task: Task) -> str:
        timeout = min(max(float(task.options.idle_timeout or 10.0), 5.0), 15.0)
        try:
            _size, _ranges, _validator, final_url, disposition = probe(
                task.url, task.options, timeout=timeout
            )
        except Exception:  # noqa: BLE001 - the engine reports the real error
            return ""
        name = guess_file_name(final_url or task.url, disposition)
        # "download" means the server said nothing; keep the existing guess.
        return "" if name == "download" else name

    #-- 在运行线程里更新任务名并落盘 --#
    def _assign_name(self, task: Task, name: str) -> None:
        with self._lock:
            task.file_name = name
            task.category = guess_category(name)
            self._save()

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

    #-- 关闭管理器：取消全部下载、等待线程退出，并作废所有运行令牌 --#
    def shutdown(self) -> None:
        self._stop.set()
        for event in list(self._cancels.values()):
            event.set()
        for thread in list(self._running.values()):
            # A thread that was recorded but never started cannot be joined.
            if thread.is_alive():
                thread.join(timeout=2)
        with self._lock:
            # Anything still unwinding must not write state during teardown.
            self._runs.clear()
            self._cancels.clear()
            self._running.clear()