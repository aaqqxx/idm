"""A small rotating log file, so a failure can be diagnosed after the fact.

The GUI has no console: every error an engine reports used to vanish the moment
the user dismissed the dialog, leaving "下载失败" with no way to find out which
request failed or why. This keeps a bounded, human-readable trail next to the
task list.
"""

from __future__ import annotations

import os
import threading
import time

#: Rotate at this size, keeping a couple of older files. A download log is for
#: diagnosing the last few runs, not for keeping a year of history.
MAX_BYTES = 2 * 1024 * 1024
KEEP_BACKUPS = 2


class LogBook:
    """Append-only, thread-safe, rotating text log."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()

    #-- 写一行日志；任何失败都静默放弃，日志绝不能影响下载 --#
    def write(self, level: str, message: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        # Multi-line failures (a redirect chain, for example) are folded onto
        # one line so the log stays greppable.
        flattened = message.replace("\r", " ").replace("\n", " | ")
        line = f"{stamp} [{level}] {flattened}\n"
        with self._lock:
            try:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                self._rotate_locked()
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError:
                # A read-only or full disk must not turn logging into a crash.
                pass

    def _rotate_locked(self) -> None:
        try:
            if os.path.getsize(self.path) < MAX_BYTES:
                return
        except OSError:
            return
        for index in range(KEEP_BACKUPS - 1, 0, -1):
            source = f"{self.path}.{index}"
            if os.path.exists(source):
                try:
                    os.replace(source, f"{self.path}.{index + 1}")
                except OSError:
                    return
        try:
            os.replace(self.path, f"{self.path}.1")
        except OSError:
            pass

    #-- 普通事件 --#
    def info(self, message: str) -> None:
        self.write("INFO", message)

    #-- 值得注意但不算失败的事情（自动重试、任务列表备份…） --#
    def warn(self, message: str) -> None:
        self.write("WARN", message)

    #-- 失败原因 --#
    def error(self, message: str) -> None:
        self.write("ERROR", message)
