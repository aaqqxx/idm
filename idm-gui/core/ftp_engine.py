"""Segmented FTP engine.

FTP has no Range header, so parallelism comes from ``REST``: each worker opens
its own control + data connection pair (a control connection serves exactly
one data stream) and restarts the transfer at its own absolute offset, writing
straight into the destination at that offset.

Only plain FTP is supported. ``ftps://`` is rejected explicitly rather than
being downgraded to a cleartext connection.
"""

from __future__ import annotations

import ftplib
import os
import socket
import threading
import time
import urllib.parse
from typing import Callable, Optional

from .downloader import (
    Cancelled,
    DownloadError,
    DownloadOptions,
    Progress,
    RateLimiter,
    choose_connections,
)
from .http_engine import MIN_SPLIT, Span


class FTPFile(ftplib.FTP):
    """An FTP session that can be positioned at an arbitrary offset."""

    def transfer_at(self, path: str, offset: int, callback) -> None:
        """Stream ``path`` starting at ``offset`` through ``callback``.

        Binary mode is asserted first because ASCII mode would corrupt binary
        payloads and silently shift byte offsets, which breaks segmented writes.

        The restart offset is handed to ``transfercmd`` rather than sent by
        hand: ftplib issues PASV, opens the data connection, then REST, then
        RETR. Sending REST earlier would put the commands in the wrong order.
        """
        self.voidcmd("TYPE I")
        # transfercmd returns the bare data socket; wrap it so the payload can
        # be read incrementally instead of buffering the whole file.
        raw = self.transfercmd(
            f"RETR {path}", rest=str(offset) if offset > 0 else None
        )
        retr = raw.makefile("rb")
        try:
            while True:
                chunk = retr.read(64 * 1024)
                if not chunk:
                    break
                callback(chunk)
        finally:
            # Closing a half-drained data stream can raise on Windows; swallow
            # it so a Cancelled raised by the callback is not masked.
            try:
                retr.close()
            except OSError:
                pass
            try:
                raw.close()
            except OSError:
                pass
        self.voidresp()  # 226 transfer complete


class FTPConnectionPool:
    """Creates independent FTP sessions, one per worker."""

    def __init__(self, url: str, opts: DownloadOptions):
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() == "ftps":
            raise DownloadError(
                "暂不支持加密的 FTPS 连接，请改用 ftp:// 明文地址"
            )
        self.host = parsed.hostname or ""
        self.port = parsed.port or 21
        self.user = parsed.username or "anonymous"
        self.password = parsed.password or "anonymous@"
        self.path = urllib.parse.unquote(parsed.path or "/")
        self.opts = opts

    def connect(self, timeout: Optional[float] = None) -> FTPFile:
        ftp = FTPFile()
        ftp.encoding = "utf-8"
        ftp.connect(self.host, self.port, timeout or self.opts.idle_timeout)
        ftp.login(self.user, self.password)
        return ftp


class FTPDownloader:
    """Runs one segmented FTP transfer."""

    def __init__(
        self,
        url: str,
        dest_path: str,
        opts: DownloadOptions,
        limiter: Optional[RateLimiter] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
        on_progress: Optional[Callable[[Progress], None]] = None,
    ):
        self.url = url
        self.dest_path = dest_path
        self.opts = opts
        self.limiter = limiter or RateLimiter(opts.max_bytes_per_second)
        self.should_cancel = should_cancel or (lambda: False)
        self.on_progress = on_progress or (lambda p: None)

        self.pool = FTPConnectionPool(url, opts)

        self._lock = threading.Lock()
        self._spans: list[Span] = []
        self._downloaded = 0
        self._active = 0
        self._speed = 0.0
        self._last_sample = time.monotonic()
        self._last_bytes = 0
        self._error: Optional[str] = None
        self._handle = None

    def _add_bytes(self, count: int) -> None:
        with self._lock:
            self._downloaded += count

    def _set_active(self, delta: int) -> None:
        with self._lock:
            self._active += delta

    def _emit(self, phase: str = "") -> None:
        with self._lock:
            completed = self._downloaded
            segments = len(self._spans)
            finished = sum(1 for s in self._spans if s.complete)
            now = time.monotonic()
            if now - self._last_sample >= 0.5:
                self._speed = (completed - self._last_bytes) / (now - self._last_sample)
                self._last_sample = now
                self._last_bytes = completed
            speed, active = self._speed, self._active
        self.on_progress(
            Progress(
                completed=completed,
                total=self.total,
                active=active,
                speed=speed,
                segment=finished,
                segments=segments,
                phase=phase,
            )
        )

    @property
    def total(self) -> int:
        with self._lock:
            return sum(s.length for s in self._spans)

    def _claim(self, worker_id: int) -> Optional[Span]:
        """Take the largest unowned incomplete span, splitting it when oversized.

        The span is marked as owned before it is returned: without that, two
        workers can stream the same range and both write to it, which inflates
        the output and corrupts it.
        """
        while True:
            with self._lock:
                candidates = [
                    s for s in self._spans if not s.complete and not s.owner
                ]
                if not candidates:
                    return None
                span = max(candidates, key=lambda s: s.remaining)
                if span.remaining > MIN_SPLIT * 2:
                    half = span.remaining // 2
                    tail = Span(span.start + span.done + half, span.end)
                    span.end = span.start + span.done + half - 1
                    self._spans.append(tail)
                    continue
                span.owner = worker_id
                return span

    def _release(self, span: Span) -> None:
        """Give a span back so another worker can retry it."""
        with self._lock:
            span.owner = 0

    def _fetch_span(self, span: Span) -> None:
        """Download one span, opening a fresh session for each attempt.

        A data stream cannot be resumed in place, so every retry restarts from
        the span's live offset via ``REST``.
        """
        import random

        last_error = ""
        for attempt in range(self.opts.max_retries + 1):
            if self.should_cancel():
                raise Cancelled()
            start = span.start + span.done
            if start > span.end:
                span.done = span.length
                return

            ftp: Optional[FTPFile] = None
            try:
                self._set_active(1)
                ftp = self.pool.connect()

                def on_chunk(chunk: bytes, _span=span, _start=start) -> None:
                    if self.should_cancel():
                        raise Cancelled()
                    if self.limiter:
                        self.limiter.take(len(chunk))
                    offset = _span.start + _span.done
                    with self._lock:
                        self._handle.seek(offset)
                        self._handle.write(chunk)
                    _span.done += len(chunk)
                    self._add_bytes(len(chunk))
                    self._emit()

                remaining = span.end - start + 1
                ftp.transfer_at(self.pool.path, start, on_chunk)
                # A cancel that raced the final chunk must still take effect.
                if self.should_cancel():
                    raise Cancelled()
                if span.complete:
                    with self._lock:
                        if span in self._spans:
                            self._spans.remove(span)
                    return
                raise DownloadError("数据不完整")
            except Cancelled:
                raise
            # ftplib.all_errors already covers OSError and EOFError.
            except (*ftplib.all_errors, DownloadError) as exc:
                last_error = str(exc)
                backoff = min(0.25 * (2 ** attempt), 3.0)
                time.sleep(backoff * (0.7 + random.random() * 0.6))
            finally:
                self._set_active(-1)
                if ftp is not None:
                    try:
                        ftp.quit()
                    except Exception:
                        try:
                            ftp.close()
                        except Exception:
                            pass

        with self._lock:
            if self._error is None:
                self._error = last_error or "FTP 下载失败"

    def run(self) -> None:
        self._emit("正在探测…")
        probe = self.pool.connect()
        try:
            # SIZE is FTP's equivalent of a HEAD request.
            size = probe.size(self.pool.path)
            probe.quit()
        except ftplib.all_errors as exc:
            try:
                probe.close()
            except Exception:
                pass
            raise DownloadError(f"无法读取 FTP 文件信息: {exc}") from exc

        if size <= 0:
            raise DownloadError("FTP 服务器未返回文件大小")

        count = choose_connections(size, self.opts)
        self.opts.max_connections = max(
            1, min(self.opts.max_connections or 1, self.opts.hard_cap or 32)
        )
        self._spans = self._build_spans(size, count)
        self._total = size

        os.makedirs(os.path.dirname(self.dest_path) or ".", exist_ok=True)
        work_path = self.dest_path + ".part"
        self._handle = open(work_path, "wb")
        self._handle.truncate(size)

        threads: list[threading.Thread] = []
        stop = threading.Event()

        def worker(worker_id: int) -> None:
            while not stop.is_set():
                with self._lock:
                    if self._error:
                        return
                span = self._claim(worker_id)
                if span is None:
                    return
                try:
                    self._fetch_span(span)
                except Cancelled:
                    # Stop every worker: one cancelled transfer means the whole
                    # task was cancelled.
                    stop.set()
                    return
                except Exception as exc:  # noqa: BLE001
                    with self._lock:
                        if self._error is None:
                            self._error = str(exc)
                    return
                finally:
                    # Release the span so a failed one can be retried by
                    # another worker.
                    self._release(span)

        for index in range(min(self.opts.max_connections, max(1, count))):
            thread = threading.Thread(target=worker, args=(index + 1,), daemon=True)
            thread.start()
            threads.append(thread)

        while any(t.is_alive() for t in threads):
            time.sleep(0.1)
            self._emit()
        for thread in threads:
            thread.join(timeout=5)

        if self.should_cancel():
            # A cancelled transfer must not publish a partial file.
            try:
                self._handle.close()
            except Exception:
                pass
            try:
                os.remove(work_path)
            except OSError:
                pass
            raise Cancelled()

        if self._error:
            try:
                self._handle.close()
            except Exception:
                pass
            raise DownloadError(self._error)

        self._handle.flush()
        os.fsync(self._handle.fileno())
        self._handle.close()
        os.replace(work_path, self.dest_path)
        self._emit("完成")

    def _build_spans(self, size: int, count: int) -> list[Span]:
        count = max(1, count)
        chunk = size // count
        spans: list[Span] = []
        offset = 0
        for i in range(count):
            end = size - 1 if i == count - 1 else offset + chunk - 1
            if end < offset:
                break
            spans.append(Span(offset, end))
            offset = end + 1
        return spans