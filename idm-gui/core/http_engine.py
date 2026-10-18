"""Segmented HTTP/HTTPS engine.

The file is split into contiguous spans; each worker opens its own ``Range``
request for its span and writes straight into the destination at the correct
absolute offset. A slow or failing span is split further while faster workers
keep making progress, and any span may be retried with backoff.
"""

from __future__ import annotations

import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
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

#: Segments smaller than this stop being split further.
MIN_SPLIT = 64 * 1024


@dataclass
class Span:
    """A contiguous byte range owned by one worker.

    ``owner`` is the id of the worker currently streaming this span. Without
    it two workers can claim the same range and both write to it, which
    corrupts the output and inflates its size.
    """

    start: int
    end: int  # inclusive
    done: int = 0
    owner: int = 0

    @property
    def length(self) -> int:
        return self.end - self.start + 1

    @property
    def remaining(self) -> int:
        return self.length - self.done

    @property
    def complete(self) -> bool:
        return self.done >= self.length

    def to_dict(self) -> dict:
        return {"start": self.start, "end": self.end, "done": self.done}

    @classmethod
    def from_dict(cls, d: dict) -> "Span":
        return cls(int(d["start"]), int(d["end"]), int(d.get("done", 0)))


def _proxy_handler(proxy: str):
    """Build a urllib handler for an http(s) or socks5 proxy URL.

    Returns ``None`` for an empty proxy so callers can connect directly. A
    socks proxy without PySocks installed raises a clear, actionable error
    instead of failing deep inside urllib.
    """
    proxy = (proxy or "").strip()
    if not proxy:
        return None
    scheme = proxy.split("://", 1)[0].lower() if "://" in proxy else "http"
    if scheme in ("http", "https"):
        # Both secure and plain targets go through the same proxy URL.
        return urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    if scheme.startswith("socks"):
        try:
            import socks  # noqa: F401  (PySocks)
            import sockshandler

            return sockshandler.SocksiPyHandler(*_parse_socks(proxy))
        except ImportError as exc:  # noqa: BLE001
            raise DownloadError(
                "使用 SOCKS 代理需要 PySocks：请运行 pip install pysocks"
            ) from exc
    raise DownloadError(f"不支持的代理协议：{proxy}")


def _parse_socks(proxy: str):
    # socks5://[user:pass@]host:port  -> (SOCKS5, host, port, rdns, user, pass)
    import urllib.parse

    parsed = urllib.parse.urlparse(proxy)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 1080
    user = parsed.username
    password = parsed.password
    return (host, port, user, password)


def build_opener(opts: DownloadOptions) -> urllib.request.OpenerDirector:
    """Build an opener carrying the configured proxy, headers, cookies and auth."""
    handlers: list = []
    if opts.username:
        # Basic auth is only attached when the URL actually challenges us, so
        # credentials are not leaked to unrelated hosts.
        handlers.append(_BasicAuthHandler(opts.username, opts.password))

    # Route all requests through the configured proxy. urllib handles http and
    # https proxy URLs natively; a socks5:// URL needs the optional PySocks
    # package, which _proxy_handler checks for and reports clearly.
    proxy_handler = _proxy_handler(opts.proxy)
    if proxy_handler is not None:
        handlers.append(proxy_handler)

    opener = urllib.request.build_opener(*handlers)
    opener.addheaders = [
        ("User-Agent", opts.user_agent),
        ("Accept", "*/*"),
        ("Accept-Encoding", "identity"),  # keep byte offsets meaningful
    ]
    if opts.referer:
        opener.addheaders.append(("Referer", opts.referer))
    if opts.cookies:
        opener.addheaders.append(("Cookie", "; ".join(opts.cookies)))
    for key, value in (opts.headers or {}).items():
        # Range and Content-Length are managed internally; letting callers set
        # them would corrupt segmented requests.
        if key.lower() in ("range", "content-length"):
            continue
        opener.addheaders.append((key, value))
    return opener


class _BasicAuthHandler(urllib.request.BaseHandler):
    """Adds an Authorization header after a 401 challenge."""

    def __init__(self, user: str, password: str):
        self.user = user
        self.password = password

    def http_error_401(self, req, fp, code, msg, headers):
        import base64

        token = base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        req.add_unredirected_header("Authorization", f"Basic {token}")
        return self.parent.open(req)


def probe(url: str, opts: DownloadOptions) -> tuple[int, bool, str, str]:
    """Return ``(size, supports_range, validator, final_url)``.

    A HEAD request is tried first because it is cheap; some servers reject it,
    so a ranged GET is the fallback.
    """
    opener = build_opener(opts)

    req = urllib.request.Request(url, method="HEAD")
    try:
        with opener.open(req, timeout=30) as resp:
            size = int(resp.headers.get("Content-Length") or 0)
            accept_ranges = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
            validator = resp.headers.get("ETag") or resp.headers.get("Last-Modified") or ""
            final_url = resp.geturl()
            if size > 0:
                return size, accept_ranges, validator, final_url
    except (urllib.error.URLError, OSError):
        pass

    # Fall back to a one-byte ranged GET.
    req = urllib.request.Request(url)
    req.add_header("Range", "bytes=0-0")
    try:
        with opener.open(req, timeout=30) as resp:
            final_url = resp.geturl()
            validator = resp.headers.get("ETag") or resp.headers.get("Last-Modified") or ""
            if resp.status == 206:
                crange = resp.headers.get("Content-Range", "")
                match = re.match(r"bytes\s+\d+-\d+/(\d+)", crange)
                if match:
                    return int(match.group(1)), True, validator, final_url
            # Server ignored the Range header: it cannot be segmented.
            size = int(resp.headers.get("Content-Length") or 0)
            return size, False, validator, final_url
    except (urllib.error.URLError, OSError) as exc:
        raise DownloadError(f"无法访问下载地址: {exc}") from exc


def guess_file_name(url: str, content_disposition: str = "") -> str:
    """Derive a filename from Content-Disposition, then the URL path."""
    if content_disposition:
        match = re.search(
            r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", content_disposition, re.IGNORECASE
        )
        if match:
            name = urllib.parse.unquote(match.group(1)).strip()
            if name:
                return os.path.basename(name)
    path = urllib.parse.urlparse(url).path
    name = os.path.basename(urllib.parse.unquote(path))
    if name:
        return name
    return "download"


class HttpDownloader:
    """Runs one segmented HTTP transfer, reporting progress as it goes."""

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

        self._lock = threading.Lock()
        self._spans: list[Span] = []
        self._downloaded = 0
        self._active = 0
        self._speed = 0.0
        self._last_sample = time.monotonic()
        self._last_bytes = 0
        self._error: Optional[str] = None
        self._handle = None

        # Filled in by run() once the remote object has been probed.
        self._ckpt: Optional[Checkpoint] = None
        self._final_url = url
        self._validator = ""
        self._total = 0

    # -- progress bookkeeping -------------------------------------------------

    def _add_bytes(self, count: int) -> None:
        with self._lock:
            self._downloaded += count

    def _set_active(self, delta: int) -> None:
        with self._lock:
            self._active += delta

    def _sample_speed(self) -> float:
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_sample
            if elapsed >= 0.5:
                self._speed = (self._downloaded - self._last_bytes) / elapsed
                self._last_sample = now
                self._last_bytes = self._downloaded
            return self._speed

    def _emit(self, phase: str = "") -> None:
        with self._lock:
            completed = self._downloaded
            segments = len(self._spans)
            finished = sum(1 for s in self._spans if s.complete)
            # total is computed here instead of via self.total: that property
            # would take self._lock again while we already hold it.
            total = sum(s.length for s in self._spans)
            active = self._active
        self.on_progress(
            Progress(
                completed=completed,
                total=total,
                active=active,
                speed=self._sample_speed(),
                segment=finished,
                segments=segments,
                phase=phase,
            )
        )

    # -- span management ------------------------------------------------------

    def _split(self, span: Span) -> None:
        """Halve a large span so idle capacity can pick up the second half.

        The caller must already hold ``self._lock``; taking it again here would
        deadlock, because ``threading.Lock`` is not reentrant.
        """
        if span.remaining < MIN_SPLIT * 2:
            return
        half = span.remaining // 2
        tail = Span(span.start + span.done + half, span.end)
        span.end = span.start + span.done + half - 1
        index = self._spans.index(span)
        self._spans.insert(index + 1, tail)

    def _claim(self, worker_id: int) -> Optional[Span]:
        """Take the largest unowned incomplete span, whole.

        Splitting happens exactly once per span, in ``_split_plan`` when the
        plan is first built, so a large file is handed out as a handful of big
        contiguous ranges (one streaming request each) rather than being
        shredded at claim time into thousands of fragments that each need
        their own TLS handshake.

        When every span is already owned the straggler loop in
        ``_transfer_all`` may split the largest one, letting a freed worker
        take half of it.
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
                        self._split(span)
                        changed = True

    def _release(self, span: Span) -> None:
        """Give a span back so another worker can retry it."""
        with self._lock:
            span.owner = 0

    def _complete(self, span: Span) -> None:
        with self._lock:
            # Keep the span in the list: it is the record of which byte ranges
            # are done, and the checkpoint relies on that. _claim skips
            # completed spans, so it is never handed out again.
            span.owner = 0

    def _fail(self, span: Span, message: str) -> None:
        with self._lock:
            if self._error is None:
                self._error = message

    @property
    def total(self) -> int:
        with self._lock:
            return sum(s.length for s in self._spans)

    # -- transfer -------------------------------------------------------------

    def _fetch_span(self, span: Span) -> None:
        """Download one span, resuming from its current position."""
        last_error = ""
        for attempt in range(self.opts.max_retries + 1):
            if self.should_cancel():
                raise Cancelled()
            start = span.start + span.done
            if start > span.end:
                span.done = span.length
                return

            opener = build_opener(self.opts)
            req = urllib.request.Request(self.url)
            req.add_header("Range", f"bytes={start}-{span.end}")

            try:
                self._set_active(1)
                with opener.open(req, timeout=self.opts.idle_timeout) as resp:
                    if resp.status not in (200, 206):
                        raise DownloadError(f"服务器返回 {resp.status}")
                    offset = start
                    while True:
                        if self.should_cancel():
                            raise Cancelled()
                        want = min(self.opts.buffer_size, span.end - offset + 1)
                        if want <= 0:
                            break
                        chunk = resp.read(want)
                        if not chunk:
                            # Clean EOF before the span filled: retry from here.
                            raise DownloadError("连接提前关闭")
                        if self.limiter:
                            self.limiter.take(len(chunk))
                        self._write(offset, chunk)
                        offset += len(chunk)
                        span.done += len(chunk)
                        self._add_bytes(len(chunk))
                        self._emit()
                if span.complete:
                    self._complete(span)
                    return
                raise DownloadError("数据不完整")
            except Cancelled:
                raise
            except (urllib.error.URLError, OSError, DownloadError) as exc:
                last_error = str(exc)
                # A hard stall usually means the span is too big for the current
                # capacity; splitting lets another worker take half of it.
                if attempt >= 2 and span.remaining > MIN_SPLIT * 2:
                    with self._lock:
                        if span in self._spans:
                            self._split(span)
                    return
                backoff = min(0.25 * (2 ** attempt), 3.0)
                # Jitter avoids every worker retrying in lockstep.
                time.sleep(backoff * (0.7 + random.random() * 0.6))
            finally:
                self._set_active(-1)

        self._fail(span, last_error or "下载失败")

    def _write(self, offset: int, data: bytes) -> None:
        """Write at an absolute offset; positions never overlap between spans."""
        with self._lock:
            self._handle.seek(offset)
            self._handle.write(data)

    def run(self) -> None:
        """Probe, plan, transfer, then publish the file atomically."""
        self._emit("正在探测…")
        size, supports_range, validator, final_url = probe(self.url, self.opts)
        if size <= 0:
            raise DownloadError("服务器未返回文件大小")

        self.opts.max_connections = max(
            1, min(self.opts.max_connections or 1, self.opts.hard_cap or 32)
        )

        state_dir = self.opts.state_directory or os.path.join(
            os.path.dirname(self.dest_path) or ".", ".checkpoints"
        )
        ckpt = Checkpoint(checkpoint_path(state_dir, final_url, self.dest_path))
        self._ckpt = ckpt
        self._final_url = final_url
        self._validator = validator
        self._total = size

        count = choose_connections(size, self.opts) if supports_range else 1
        if not supports_range:
            # Without Range support only a single ordered connection works.
            self.opts.max_connections = 1

        os.makedirs(os.path.dirname(self.dest_path) or ".", exist_ok=True)
        work_path = self.dest_path + ".part"

        # Resume is only valid when the partial file is still on disk; without
        # it the checkpointed offsets point at nothing, so start over.
        can_resume = os.path.exists(work_path) and self.opts.enable_resume
        self._spans = self._build_spans(
            size, count, ckpt if can_resume else None, final_url, validator
        )
        resume_bytes = sum(s.done for s in self._spans)

        if resume_bytes > 0:
            self._handle = open(work_path, "r+b")
            self._handle.truncate(size)
        else:
            self._spans = self._build_spans(size, count, None, "", "")
            resume_bytes = 0
            self._handle = open(work_path, "wb")
            self._handle.truncate(size)

        self._downloaded = resume_bytes
        self._last_bytes = resume_bytes

        # A resumed plan can hold fragments written by an older run; coalesce
        # adjacent spans first so resume costs one request per range. A fresh
        # plan is already well-formed, so it skips the merge. Either way the
        # remaining work is then split once to fair shares for this run's
        # connection count.
        if resume_bytes > 0:
            self._coalesce()
        self._split_plan()

        try:
            self._transfer_all()
            if self._error:
                ckpt.save(
                    final_url,
                    size,
                    validator,
                    [s.to_dict() for s in self._spans],
                )
                raise DownloadError(self._error)

            self._handle.flush()
            os.fsync(self._handle.fileno())
            self._handle.close()

            # Publish atomically: a partial file never appears under the real
            # name.
            os.replace(work_path, self.dest_path)
            ckpt.clear()
            self._emit("完成")
        except Exception:
            try:
                self._handle.close()
            except Exception:
                pass
            # Keep the partial file and its checkpoint for a later resume.
            if self._error is None:
                ckpt.save(
                    final_url,
                    size,
                    validator,
                    [s.to_dict() for s in self._spans],
                )
            raise

    def _build_spans(
        self,
        size: int,
        count: int,
        ckpt: Optional[Checkpoint],
        url: str,
        validator: str,
    ) -> list[Span]:
        """Create spans, restoring any previously completed work."""
        spans: list[Span] = []
        if ckpt is not None:
            data = ckpt.load(url, size, validator)
            for entry in data.get("segments", []):
                try:
                    spans.append(Span.from_dict(entry))
                except (KeyError, ValueError, TypeError):
                    spans = []
                    break
            if spans:
                # Normalise so the restored spans cover exactly [0, size):
                # drop anything past the end and fill any gap, so a partially
                # corrupt checkpoint cannot leave holes in the output.
                spans.sort(key=lambda s: s.start)
                normalised: list[Span] = []
                cursor = 0
                for s in spans:
                    if s.end >= size:
                        s.end = size - 1
                    if s.start > cursor:
                        normalised.append(Span(cursor, s.start - 1))
                    elif s.start < cursor:
                        # Overlapping entry: keep only the uncovered tail and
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
        offset = 0
        for i in range(count):
            end = size - 1 if i == count - 1 else offset + chunk - 1
            if end < offset:
                break
            spans.append(Span(offset, end))
            offset = end + 1
        return spans

    def coalesce_spans(self, spans: list[Span]) -> list[Span]:
        """Merge adjacent spans into whole runs so resume streams big ranges.

        A checkpoint written before the plan fix can hold thousands of ~110 KiB
        fragments; resuming them as-is replays one TLS handshake per fragment,
        which on a high-latency link destroys throughput. This merges adjacent
        spans back into large contiguous ranges, then ``_split_plan`` divides
        only the remaining work into one piece per connection.

        Merging never discards downloaded data: a span is absorbed into the
        one before it only when that predecessor is fully written (so the
        absorbed prefix stays contiguous) or when the span itself has not
        started (so there is nothing to lose). ``done`` always stays a prefix
        count, which is exactly the resume offset.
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

    def _transfer_all(self) -> None:
        """Drive workers until every span completes or one fails outright."""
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
                    stop.set()
                    return
                except Exception as exc:  # noqa: BLE001 - surfaced via _error
                    self._fail(span, str(exc))
                    stop.set()
                    return
                finally:
                    # The span is either complete or failed; either way it must
                    # not stay owned, or it would never be retried.
                    self._release(span)
                self._checkpoint()

        count = max(1, len(self._spans))
        for index in range(min(self.opts.max_connections, count)):
            thread = threading.Thread(target=worker, args=(index + 1,), daemon=True)
            thread.start()
            threads.append(thread)

        # Periodically split the largest unowned span so stragglers get help.
        # The floor is one fair share of the remaining work: this never
        # shreds the plan, and it never touches a span while a worker owns
        # it, so writers cannot overlap.
        while any(t.is_alive() for t in threads):
            time.sleep(0.5)
            with self._lock:
                if self._error:
                    break
                remaining = sum(s.remaining for s in self._spans if not s.complete)
                workers = max(1, int(self.opts.max_connections or 1))
                fair = max(
                    remaining // workers,
                    MIN_SPLIT * 2,
                    int(getattr(self.opts, "min_work_unit", 0) or 0),
                )
                biggest = max(
                    (s for s in self._spans if not s.complete and not s.owner),
                    key=lambda s: s.remaining,
                    default=None,
                )
                capacity = max(1, self.opts.max_connections - self._active)
                if biggest and capacity > 0 and biggest.remaining > fair * 2:
                    self._split(biggest)
            self._emit()

        for thread in threads:
            thread.join(timeout=5)

        with self._lock:
            remaining = sum(1 for s in self._spans if not s.complete)
        if remaining and not self._error:
            self._error = "部分分段未完成"

    def _checkpoint(self) -> None:
        """Persist span state so an interruption loses little work."""
        if not self._ckpt:
            return
        with self._lock:
            spans = [s.to_dict() for s in self._spans]
        try:
            self._ckpt.save(self._final_url, self._total, self._validator, spans)
        except OSError:
            # Checkpointing is an optimisation; failing to write it must not
            # abort an otherwise healthy transfer.
            pass