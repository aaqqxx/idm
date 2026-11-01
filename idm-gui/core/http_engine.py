"""Segmented HTTP/HTTPS engine.

The file is split into contiguous spans; each worker opens its own ``Range``
request for its span and writes straight into the destination at the correct
absolute offset. A slow or failing span is split further while faster workers
keep making progress, and any span may be retried with backoff.
"""

from __future__ import annotations

import errno
import http.client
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
    sanitize_file_name,
)

#: Segments smaller than this stop being split further.
MIN_SPLIT = 64 * 1024

#: Status codes where retrying the same request cannot help: the server has
#: already given its final answer (auth, forbidden, gone, ...).
PERMANENT_STATUS = frozenset({400, 401, 402, 403, 404, 405, 406, 409, 410, 412, 451})

#: Extra wording for the statuses a user is most likely to hit.
PERMANENT_HINTS = {
    400: "（请求被服务器拒绝，检查地址是否完整）",
    401: "（需要登录，请在选项里填写用户名和密码）",
    403: "（服务器拒绝访问，可能需要 Referer 或 Cookie，或被防盗链拦截）",
    404: "（文件不存在或链接已失效）",
    410: "（文件已被服务器删除）",
    412: "（文件已变化，请去掉断点后重试）",
    451: "（因法律原因不可用）",
}

#: Local write failures that mean "stop now and tell the user", because no
#: amount of retrying will free up disk space.
DISK_ERRNOS = {
    errno.ENOSPC,
    errno.EROFS,
    errno.EFBIG,
    errno.EMFILE,
    errno.ENFILE,
    getattr(errno, "EDQUOT", errno.ENOSPC),
}


class PermanentDownloadError(DownloadError):
    """A failure that retrying cannot fix, so it is reported immediately."""


#: More hops than this and the address is a loop or a redirect farm.
MAX_REDIRECTS = 10


class RedirectTrace(urllib.request.HTTPRedirectHandler):
    """Follow redirects while remembering every hop taken.

    A dead link almost never answers "gone": it redirects to a parked domain or
    a portal, and the client then fails with "connection reset", which reads
    like a local network fault. Keeping the chain lets the failure say what
    really happened.
    """

    def __init__(self, limit: int = MAX_REDIRECTS):
        super().__init__()
        self.hops: list = []
        self.limit = limit

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if len(self.hops) >= self.limit:
            raise PermanentDownloadError(
                f"重定向次数过多（超过 {self.limit} 次），最后指向 {newurl}"
            )
        self.hops.append((code, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _RangeIgnored(Exception):
    """The server answered a ranged request with a full-body 200.

    The body then starts at byte 0, so writing it at a segment's offset would
    silently corrupt the file. The engine falls back to one ordered connection.
    """

    def __init__(self, message: str = "服务器忽略分段请求，改为单连接下载"):
        super().__init__(message)


#-- 判断一个 OSError 是否来自本地磁盘而不是网络 --#
def is_disk_error(exc: BaseException) -> bool:
    """True when the failure came from the local filesystem, not the socket.

    A full disk used to look like a network hiccup: the engine retried five
    times and reported a meaningless "download failed" while every attempt was
    writing nothing.
    """
    if isinstance(exc, (urllib.error.URLError, ConnectionError, TimeoutError)):
        return False
    return getattr(exc, "errno", None) in DISK_ERRNOS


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
    # Supplying our own redirect handler replaces urllib's default one, so the
    # hop list stays available on the opener for failure reporting.
    trace = RedirectTrace()
    handlers: list = [trace]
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
    opener.redirect_trace = trace
    return opener


#-- 把「地址被跳走了」和「网络连不上」分开，避免死链被误判成故障 --#
def describe_failure(url: str, trace, exc: BaseException) -> str:
    """Explain a probe failure, naming the redirect when there was one.

    ``http://host/file.zip`` that answers ``301 -> https://parked.example/`` is
    a dead link, not a broken network. Saying so saves the user from chasing
    their firewall.
    """
    detail = f"无法访问下载地址: {exc}"
    hops = getattr(trace, "hops", None) or []
    looped = "infinite loop" in str(exc).lower()
    if not hops and not looped:
        return detail
    final_url = hops[-1][1] if hops else url
    original = urllib.parse.urlparse(url)
    final = urllib.parse.urlparse(final_url)
    reasons = []
    if (final.netloc or "").lower() != (original.netloc or "").lower():
        reasons.append(f"被重定向到另一个站点 {final.netloc}")
    if final.path in ("", "/") and original.path not in ("", "/"):
        reasons.append("原文件名和路径在跳转中丢失")
    text = detail
    if reasons:
        text += f"\n地址{'，'.join(reasons)}：源文件可能已不存在，或站点已停用。"
    if looped:
        text += "\n地址在自我循环重定向（通常是站点已失效或需要登录），已停止尝试。"
    chain_urls = [url]
    for _code, hop in hops:
        if chain_urls[-1] != hop:
            chain_urls.append(hop)
    chain = " -> ".join(chain_urls)
    text += f"\n跳转链：{chain}"
    if "CERTIFICATE_VERIFY_FAILED" in str(exc):
        text += "\n对方证书无效（自签名证书），通常说明该地址已不是原来的站点。"
    return text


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


def probe(
    url: str, opts: DownloadOptions, timeout: float = 30
) -> tuple[int, bool, str, str, str]:
    """Return ``(size, supports_range, validator, final_url, disposition)``.

    A HEAD request is tried first because it is cheap; some servers reject it,
    so a ranged GET is the fallback. The ``Content-Disposition`` header is
    returned as well: it is how most download endpoints say what the file is
    really called, and the URL path often says nothing useful.
    """
    opener = build_opener(opts)

    req = urllib.request.Request(url, method="HEAD")
    try:
        with opener.open(req, timeout=timeout) as resp:
            size = int(resp.headers.get("Content-Length") or 0)
            accept_ranges = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
            validator = resp.headers.get("ETag") or resp.headers.get("Last-Modified") or ""
            disposition = resp.headers.get("Content-Disposition") or ""
            final_url = resp.geturl()
            if size > 0:
                return size, accept_ranges, validator, final_url, disposition
    except (urllib.error.URLError, OSError):
        pass

    # Fall back to a one-byte ranged GET.
    req = urllib.request.Request(url)
    req.add_header("Range", "bytes=0-0")
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            validator = resp.headers.get("ETag") or resp.headers.get("Last-Modified") or ""
            disposition = resp.headers.get("Content-Disposition") or ""
            if resp.status == 206:
                crange = resp.headers.get("Content-Range", "")
                match = re.match(r"bytes\s+\d+-\d+/(\d+)", crange)
                if match:
                    return int(match.group(1)), True, validator, final_url, disposition
            # Server ignored the Range header: it cannot be segmented.
            size = int(resp.headers.get("Content-Length") or 0)
            return size, False, validator, final_url, disposition
    except (urllib.error.URLError, OSError) as exc:
        raise DownloadError(
            describe_failure(url, getattr(opener, "redirect_trace", None), exc)
        ) from exc


#-- 只按路径分隔符取文件名，避免 Windows 把 "a:file.zip" 当成盘符+文件名 --#
def base_file_name(name: str) -> str:
    """Return the last path component, splitting on separators only.

    ``os.path.basename`` on Windows treats ``a:file.zip`` as a drive plus name
    and silently drops the ``a:`` part, which broke names such as
    ``filename="a:file.zip"`` coming from Content-Disposition.
    """
    return (name or "").replace("\\", "/").rsplit("/", 1)[-1]


def guess_file_name(url: str, content_disposition: str = "") -> str:
    """Derive a filename from Content-Disposition, then the URL path.

    Whatever it finds is passed through :func:`sanitize_file_name`, because
    both sources are attacker-controlled strings that Windows may refuse.
    """
    if content_disposition:
        match = re.search(
            r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", content_disposition, re.IGNORECASE
        )
        if match:
            name = urllib.parse.unquote(match.group(1)).strip()
            if name:
                return sanitize_file_name(base_file_name(name))
    path = urllib.parse.urlparse(url).path
    name = base_file_name(urllib.parse.unquote(path))
    if name:
        return sanitize_file_name(name)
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
        #: Set once the file handle must never be written again (teardown or a
        #: planned restart), so a straggling worker cannot outlive its file.
        self._closed = False
        #: Set when a server answered a ranged request with a full 200 body.
        self._range_broken = False
        self._last_emit = 0.0
        self._last_ckpt = 0.0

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

    #-- 上报一次进度：普通进度最多每 0.2 秒一次，阶段变化立即上报 --#
    def _emit(self, phase: str = "") -> None:
        # Eight connections reading 128 KiB each produced thousands of progress
        # callbacks per second, all of them fighting the manager's lock for a
        # row that the window repaints every 800 ms anyway.
        now = time.monotonic()
        if not phase and now - self._last_emit < 0.2:
            return
        self._last_emit = now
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

    #-- 下载一个分段：从当前偏移继续，可重试的失败才算重试 --#
    def _fetch_span(self, span: Span) -> None:
        """Download one span, resuming from its current position.

        Only failures that a retry can plausibly fix are retried. A 403 or a
        full disk is reported immediately instead of burning the retry budget
        and then showing a vague error.
        """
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
                    status = getattr(resp, "status", None) or resp.getcode()
                    if status == 200 and start > 0:
                        # The server ignored Range and sent the whole object
                        # from byte 0. Writing that here would corrupt the file.
                        if span.start != 0:
                            with self._lock:
                                self._range_broken = True
                            raise _RangeIgnored()
                        # Already one ordered transfer over the whole file, so
                        # this body is authoritative from byte 0: rewind the
                        # span and write what the server actually sent.
                        span.done = 0
                        start = 0
                    elif status not in (200, 206):
                        raise PermanentDownloadError(f"服务器返回 {status}")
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
            except (Cancelled, _RangeIgnored, PermanentDownloadError):
                raise
            except urllib.error.HTTPError as exc:
                message = self._describe_http_error(exc)
                if exc.code in PERMANENT_STATUS:
                    raise PermanentDownloadError(message) from exc
                last_error = message
                self._await_retry(exc.code, exc.headers, attempt)
            except (urllib.error.URLError, OSError, DownloadError,
                    http.client.HTTPException, ValueError) as exc:
                if isinstance(exc, OSError) and is_disk_error(exc):
                    raise PermanentDownloadError(
                        f"写入文件失败：{exc}（磁盘空间不足或无权限）"
                    ) from exc
                last_error = str(exc) or exc.__class__.__name__
                # A hard stall usually means the span is too big for the current
                # capacity; splitting lets another worker take half of it.
                if attempt >= 2 and span.remaining > MIN_SPLIT * 2:
                    with self._lock:
                        if span in self._spans:
                            self._split(span)
                    return
                self._await_retry(0, None, attempt)
            finally:
                self._set_active(-1)

        self._fail(span, last_error or "下载失败")

    #-- 把 HTTP 状态码翻译成用户能看懂的一句话 --#
    def _describe_http_error(self, exc: "urllib.error.HTTPError") -> str:
        hint = PERMANENT_HINTS.get(getattr(exc, "code", 0), "")
        return f"服务器返回 {getattr(exc, 'code', '?')}{hint}"

    #-- 重试前等待：退避加抖动，429/503 时尊重服务器的 Retry-After --#
    def _await_retry(self, status: int, headers, attempt: int) -> None:
        delay = min(0.25 * (2 ** attempt), 3.0) * (0.7 + random.random() * 0.6)
        if status in (429, 503) and headers is not None:
            raw = headers.get("Retry-After")
            if raw:
                try:
                    # A server asking for a long pause is better obeyed than
                    # hammered; cap it so a bad header cannot hang the task.
                    delay = max(delay, min(float(raw), 30.0))
                except (TypeError, ValueError):
                    pass
        if delay > 0:
            time.sleep(delay)

    def _write(self, offset: int, data: bytes) -> None:
        """Write at an absolute offset; positions never overlap between spans."""
        with self._lock:
            # A worker can outlive a planned restart or a cancel by one read;
            # writing through a dead handle would fail the whole transfer.
            if self._closed or self._handle is None:
                raise Cancelled()
            self._handle.seek(offset)
            self._handle.write(data)

    #-- 探测并打开下载所需的文件与检查点 --#
    def run(self) -> None:
        """Probe, plan, transfer, then publish the file atomically."""
        self._emit("正在探测…")
        size, supports_range, validator, final_url, _disposition = probe(
            self.url, self.opts
        )
        if size <= 0:
            # No Content-Length: common for generated files and anything sent
            # with chunked transfer encoding. IDM downloads those, so refusing
            # them was a needless failure.
            self._run_without_length(final_url)
            return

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

        try:
            if resume_bytes > 0:
                self._handle = open(work_path, "r+b")
                self._handle.truncate(size)
            else:
                self._spans = self._build_spans(size, count, None, "", "")
                resume_bytes = 0
                self._handle = open(work_path, "wb")
                self._handle.truncate(size)
        except OSError as exc:
            raise PermanentDownloadError(
                f"无法创建下载文件 {work_path}：{exc}"
            ) from exc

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
            if self._range_broken:
                # At least one server answer proved Range is not honoured. The
                # bytes written so far are worthless, so start a clean single
                # ordered transfer instead of publishing a corrupt file.
                self._restart_as_ordered_stream()
                self._transfer_all()

            if self._error:
                self._flush()
                ckpt.save(
                    final_url,
                    size,
                    validator,
                    [s.to_dict() for s in self._spans],
                )
                raise DownloadError(self._error)

            self._flush()
            self._close_handle()

            # Publish atomically: a partial file never appears under the real
            # name.
            os.replace(work_path, self.dest_path)
            ckpt.clear()
            self._emit("完成")
        except Exception:
            self._close_handle()
            # Keep the partial file and its checkpoint for a later resume.
            if self._error is None:
                ckpt.save(
                    final_url,
                    size,
                    validator,
                    [s.to_dict() for s in self._spans],
                )
            raise

    #-- 服务器忽略 Range 时：清空重来，改用单连接顺序下载 --#
    def _restart_as_ordered_stream(self) -> None:
        """Re-plan the whole file as one range after Range proved unreliable."""
        self._close_handle()
        self._error = None
        self._range_broken = True
        self.opts.max_connections = 1
        with self._lock:
            self._spans = [Span(0, self._total - 1)]
            self._downloaded = 0
            self._last_bytes = 0
            self._active = 0
        work_path = self.dest_path + ".part"
        try:
            self._handle = open(work_path, "wb")
            self._handle.truncate(self._total)
        except OSError as exc:
            raise PermanentDownloadError(
                f"无法创建下载文件 {work_path}：{exc}"
            ) from exc
        self._closed = False
        if self._ckpt:
            self._ckpt.clear()
        self._emit("服务器忽略分段请求，改为单连接下载…")

    #-- 关闭并作废当前文件句柄，避免残留线程继续写入 --#
    def _close_handle(self) -> None:
        with self._lock:
            self._closed = True
            handle = self._handle
            self._handle = None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

    #-- 把已写入的字节刷到磁盘，让检查点记录的进度真实存在 --#
    def _flush(self) -> None:
        handle = self._handle
        if handle is None or self._closed:
            return
        try:
            with self._lock:
                handle.flush()
                os.fsync(handle.fileno())
        except (OSError, ValueError):
            pass

    #-- 无 Content-Length 的地址：单连接顺序下载，未知大小也能拿到文件 --#
    def _run_without_length(self, final_url: str) -> None:
        """Fetch a response with no length in one ordered stream.

        There is no total to show, so progress only counts upward; resume is
        possible when the server honours a Range request on the retry, and the
        transfer restarts cleanly when it does not. Retries, cancel checks,
        rate limiting, atomic publish and the ``.part`` staging are the same as
        for a sized transfer.
        """
        self._final_url = final_url
        self._total = 0
        self.opts.max_connections = 1
        self._spans = []
        os.makedirs(os.path.dirname(self.dest_path) or ".", exist_ok=True)
        work_path = self.dest_path + ".part"
        try:
            self._handle = open(work_path, "wb")
        except OSError as exc:
            raise PermanentDownloadError(
                f"无法创建下载文件 {work_path}：{exc}"
            ) from exc
        self._closed = False
        self._emit("正在下载（服务器未提供大小）…")

        last_error = ""
        for attempt in range(self.opts.max_retries + 1):
            if self.should_cancel():
                self._close_handle()
                raise Cancelled()
            offset = self._downloaded
            opener = build_opener(self.opts)
            req = urllib.request.Request(self.url)
            if offset > 0:
                req.add_header("Range", f"bytes={offset}-")
            try:
                self._set_active(1)
                with opener.open(req, timeout=self.opts.idle_timeout) as resp:
                    status = getattr(resp, "status", None) or resp.getcode()
                    if offset > 0 and status != 206:
                        # Range ignored: the body restarts at byte 0, so the
                        # staged prefix would be duplicated. Truncate first.
                        with self._lock:
                            self._handle.seek(0)
                            self._handle.truncate(0)
                            self._downloaded = 0
                            self._last_bytes = 0
                    elif status not in (200, 206):
                        raise PermanentDownloadError(f"服务器返回 {status}")
                    written = self._downloaded
                    while True:
                        if self.should_cancel():
                            raise Cancelled()
                        chunk = resp.read(self.opts.buffer_size)
                        if not chunk:
                            break
                        if self.limiter:
                            self.limiter.take(len(chunk))
                        self._write(written, chunk)
                        written += len(chunk)
                        self._add_bytes(len(chunk))
                        self._emit()
                if self._downloaded <= 0:
                    raise DownloadError("服务器没有返回任何数据")
                self._flush()
                self._close_handle()
                os.replace(work_path, self.dest_path)
                self._emit("完成")
                return
            except (Cancelled, PermanentDownloadError):
                self._close_handle()
                raise
            except urllib.error.HTTPError as exc:
                message = self._describe_http_error(exc)
                if exc.code in PERMANENT_STATUS:
                    self._close_handle()
                    raise PermanentDownloadError(message) from exc
                last_error = message
                self._await_retry(exc.code, exc.headers, attempt)
            except (urllib.error.URLError, OSError, DownloadError,
                    http.client.HTTPException, ValueError) as exc:
                if isinstance(exc, OSError) and is_disk_error(exc):
                    self._close_handle()
                    raise PermanentDownloadError(
                        f"写入文件失败：{exc}（磁盘空间不足或无权限）"
                    ) from exc
                last_error = str(exc) or exc.__class__.__name__
                self._await_retry(0, None, attempt)
            finally:
                self._set_active(-1)

        self._close_handle()
        raise DownloadError(last_error or "下载失败")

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

    #-- 保存断点：先刷盘再写检查点，最多每 2 秒一次 --#
    def _checkpoint(self) -> None:
        """Persist span state so an interruption loses little work.

        The staged bytes are flushed to disk *before* the span table is written:
        a checkpoint that claims bytes which never reached the disk would make
        a later resume stitch a hole into the output. Writing it at most every
        two seconds keeps the fsync cost off the hot path.
        """
        if not self._ckpt:
            return
        now = time.monotonic()
        if self._last_ckpt and now - self._last_ckpt < 2.0:
            return
        self._last_ckpt = now
        self._flush()
        with self._lock:
            spans = [s.to_dict() for s in self._spans]
        try:
            self._ckpt.save(self._final_url, self._total, self._validator, spans)
        except OSError:
            # Checkpointing is an optimisation; failing to write it must not
            # abort an otherwise healthy transfer.
            pass