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
    Checkpoint,
    DownloadError,
    DownloadOptions,
    Progress,
    RateLimiter,
    checkpoint_path,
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

        # Filled in by run() once the remote file has been probed.
        self._ckpt: Optional[Checkpoint] = None
        self._validator = ""
        self._total = 0
        self._last_ckpt = 0.0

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
        """Take the largest unowned incomplete span, whole.

        Splitting happens exactly once per span, in ``_split_plan`` when the
        plan is first built, so a large file is handed out as a handful of big
        contiguous ranges (one streaming session each) rather than being
        shredded at claim time into fragments that each need a fresh control
        plus data connection pair.

        The span is marked as owned before it is returned: without that, two
        workers can stream the same range and both write to it, which inflates
        the output and corrupts it.
        """
        with self._lock:
            candidates = [
                s for s in self._spans if not s.complete and not s.owner
            ]
            if not candidates:
                return None
            span = max(candidates, key=lambda s: s.remaining)
            span.owner = worker_id
            return span

    def _split_plan(self) -> None:
        """Pre-divide large unowned spans so free workers have something to take.

        Called once after the initial plan is built (and never on the hot
        path): each span bigger than one fair share of the remaining work is
        halved until every piece is a fair share or smaller. Every piece stays
        large, and no span is ever touched while owned, so writers cannot
        overlap.
        """
        with self._lock:
            remaining = sum(s.remaining for s in self._spans if not s.complete)
            workers = max(1, int(self.opts.max_connections or 1))
            fair = max(
                remaining // workers,
                MIN_SPLIT * 2,
                int(getattr(self.opts, "min_work_unit", 0) or 0),
            )
            changed = True
            while changed:
                changed = False
                for span in list(self._spans):
                    if span.complete or span.owner:
                        continue
                    if span.remaining > fair * 2:
                        half = span.remaining // 2
                        tail = Span(span.start + span.done + half, span.end)
                        span.end = span.start + span.done + half - 1
                        self._spans.append(tail)
                        changed = True

    def coalesce_spans(self, spans: list[Span]) -> list[Span]:
        """Merge adjacent spans into whole runs so resume streams big ranges.

        A checkpoint written before the plan fix can hold thousands of ~110 KiB
        fragments; resuming them as-is replays one control+data connection per
        fragment. This merges adjacent spans back into large contiguous ranges,
        then ``_split_plan`` divides only the remaining work into one piece per
        connection.

        Merging never discards downloaded data: a span is absorbed into the one
        before it only when that predecessor is fully written or when the span
        itself has not started. ``done`` always stays a prefix count, which is
        exactly the resume offset.
        """
        spans = sorted(spans, key=lambda s: s.start)
        merged: list[Span] = []
        for span in spans:
            if merged and merged[-1].end + 1 == span.start:
                prev = merged[-1]
                prev_complete = prev.done == prev.length
                if prev_complete or span.done == 0:
                    prefix = prev.length if prev_complete else prev.done
                    prev.end = span.end
                    prev.done = min(prefix + span.done, prev.length)
                    continue
            merged.append(span)
        return merged

    def _coalesce(self) -> None:
        with self._lock:
            self._spans = self.coalesce_spans(self._spans)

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
                    # The span stays in the list: it records which byte ranges
                    # are done so the checkpoint can describe full coverage on
                    # resume. _claim skips completed spans.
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

    def _probe(self) -> tuple[int, str]:
        """Return ``(size, validator)`` for the remote file.

        ``SIZE`` gives the length; ``MDTM`` gives a modification marker that
        acts as the validator, so a resume against a changed file is rejected
        instead of silently mixing old and new bytes.

        ftplib has no ``mdtm`` helper, so the command is sent directly.
        """
        ftp = self.pool.connect()
        try:
            size = ftp.size(self.pool.path)
            validator = ""
            try:
                reply = ftp.sendcmd(f"MDTM {self.pool.path}")
                if reply.startswith("213"):
                    validator = reply[3:].strip()
            except Exception:
                # MDTM is optional in RFC 959; fall back to size-only checks.
                validator = ""
            ftp.quit()
        except ftplib.all_errors as exc:
            try:
                ftp.close()
            except Exception:
                pass
            raise DownloadError(f"无法读取 FTP 文件信息: {exc}") from exc
        return int(size or 0), validator

    def _checkpoint(self, force: bool = False) -> None:
        """Persist span progress so an interruption can be resumed.

        Writes are rate-limited because the state changes on every chunk.
        """
        if self._ckpt is None:
            return
        now = time.monotonic()
        if not force and now - self._last_ckpt < 2.0:
            return
        self._last_ckpt = now
        with self._lock:
            spans = [s.to_dict() for s in self._spans]
        try:
            self._ckpt.save(self.url, self._total, self._validator, spans)
        except OSError:
            # Checkpointing is an optimisation; losing it must not abort an
            # otherwise healthy transfer.
            pass

    def run(self) -> None:
        self._emit("正在探测…")
        size, validator = self._probe()
        if size <= 0:
            raise DownloadError("FTP 服务器未返回文件大小")
        self._validator = validator
        self._total = size

        count = choose_connections(size, self.opts)
        self.opts.max_connections = max(
            1, min(self.opts.max_connections or 1, self.opts.hard_cap or 32)
        )

        os.makedirs(os.path.dirname(self.dest_path) or ".", exist_ok=True)
        work_path = self.dest_path + ".part"
        state_dir = self.opts.state_directory or os.path.join(
            os.path.dirname(self.dest_path) or ".", ".checkpoints"
        )
        self._ckpt = Checkpoint(checkpoint_path(state_dir, self.url, self.dest_path))

        # Resume only makes sense when the staged file survived too; otherwise
        # the recorded offsets would point at bytes that no longer exist.
        can_resume = os.path.exists(work_path) and self.opts.enable_resume
        self._spans = self._build_spans(
            size, count, self._ckpt if can_resume else None
        )
        resume_bytes = sum(s.done for s in self._spans)

        if resume_bytes > 0:
            self._handle = open(work_path, "r+b")
            self._handle.truncate(size)
        else:
            self._spans = self._build_spans(size, count, None)
            resume_bytes = 0
            self._handle = open(work_path, "wb")
            self._handle.truncate(size)

        self._downloaded = resume_bytes
        self._last_bytes = resume_bytes

        # A resumed plan can hold fragments written by an older run; coalesce
        # adjacent spans first so resume costs one request per range. A fresh
        # plan is already well-formed, so it skips the merge. Then split the
        # remaining work once to fair shares for this run's connection count.
        if resume_bytes > 0:
            self._coalesce()
        self._split_plan()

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
            self._checkpoint()
        for thread in threads:
            thread.join(timeout=5)

        if self.should_cancel():
            # A cancelled transfer keeps its staged file and checkpoint so the
            # user can resume it; nothing is published under the real name.
            self._checkpoint(force=True)
            try:
                self._handle.close()
            except Exception:
                pass
            raise Cancelled()

        if self._error:
            self._checkpoint(force=True)
            try:
                self._handle.close()
            except Exception:
                pass
            raise DownloadError(self._error)

        self._handle.flush()
        os.fsync(self._handle.fileno())
        self._handle.close()
        os.replace(work_path, self.dest_path)
        self._ckpt.clear()
        self._emit("完成")

    def _build_spans(
        self, size: int, count: int, ckpt: Optional[Checkpoint] = None
    ) -> list[Span]:
        """Create spans, restoring any work recorded by an earlier attempt."""
        if ckpt is not None:
            data = ckpt.load(self.url, size, self._validator)
            spans: list[Span] = []
            for entry in data.get("segments", []):
                try:
                    spans.append(Span.from_dict(entry))
                except (KeyError, ValueError, TypeError):
                    spans = []
                    break
            if spans:
                spans.sort(key=lambda s: s.start)
                # Normalise so the restored spans cover exactly [0, size):
                # drop anything past the end and insert spans for any gap, so a
                # partially corrupt checkpoint cannot leave holes in the file.
                normalised: list[Span] = []
                cursor = 0
                for s in spans:
                    if s.end >= size:
                        s.end = size - 1
                    if s.start > cursor:
                        normalised.append(Span(cursor, s.start - 1))
                    elif s.start < cursor:
                        # Overlapping entries: keep only the uncovered tail and
                        # rebase done so it stays a prefix of the new range.
                        s.done = max(0, s.done - (cursor - s.start))
                        s.start = cursor
                        if s.start > s.end:
                            continue
                    # done can never exceed the span length it now covers.
                    s.done = min(s.done, s.end - s.start + 1)
                    normalised.append(s)
                    cursor = s.end + 1
                if cursor < size:
                    normalised.append(Span(cursor, size - 1))
                return normalised

        count = max(1, count)
        chunk = size // count
        spans = []
        offset = 0
        for i in range(count):
            end = size - 1 if i == count - 1 else offset + chunk - 1
            if end < offset:
                break
            spans.append(Span(offset, end))
            offset = end + 1
        return spans