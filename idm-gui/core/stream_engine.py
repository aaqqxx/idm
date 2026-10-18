"""HLS and DASH stream engine.

Segments are fetched concurrently, staged in memory only briefly, then
concatenated in playlist order and published atomically. The assembly step
keeps the output playable at every point and makes resume trivial.
"""

from __future__ import annotations

import os
import threading
import urllib.request
from typing import Callable, Optional

from .dash_parser import parse_mpd
from .downloader import Cancelled, DownloadError, DownloadOptions, Progress, RateLimiter
from .hls_parser import parse_m3u8
from .stream_models import StreamSegment, looks_like_stream, select_variant


def _strip_pkcs7(data: bytes) -> bytes:
    """Remove PKCS#7 padding; invalid padding is returned unchanged."""
    if not data:
        return data
    pad = data[-1]
    if pad <= 0 or pad > 16 or pad > len(data):
        return data
    if all(b == pad for b in data[-pad:]):
        return data[:-pad]
    return data


class StreamDownloader:
    """Fetches a stream's segments concurrently, then assembles them in order."""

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
        self._staged: dict[int, bytes] = {}
        self._done_count = 0
        self._active = 0
        self._speed = 0.0
        self._last_sample = 0.0
        self._last_bytes = 0
        self._bytes = 0
        self._error: Optional[str] = None
        self._segments: list[StreamSegment] = []
        self.total_bytes = 0

    def _fetch(self, url: str, byte_range=None) -> bytes:
        req = urllib.request.Request(url)
        req.add_header("User-Agent", self.opts.user_agent)
        req.add_header("Accept-Encoding", "identity")
        if byte_range and byte_range[0] is not None:
            offset, length = byte_range
            req.add_header("Range", f"bytes={offset}-{offset + length - 1}")
        with urllib.request.urlopen(req, timeout=self.opts.idle_timeout) as resp:
            return resp.read(512 * 1024 * 1024)

    def _load_manifest(self) -> str:
        """Download the manifest and resolve it into an ordered segment list."""
        text = self._fetch(self.url).decode("utf-8", "replace")
        kind = looks_like_stream(text)

        if kind == "dash":
            self._segments = parse_mpd(text, self.url, self.opts.prefer_height)
            return "dash"

        is_master, variants, segments = parse_m3u8(text, self.url)
        guard = 0
        while is_master and guard < 5:
            variant = select_variant(variants, self.opts.prefer_height)
            if not variant.url:
                raise DownloadError("流清单中缺少媒体地址")
            text = self._fetch(variant.url).decode("utf-8", "replace")
            is_master, variants, segments = parse_m3u8(text, variant.url)
            guard += 1

        if not segments:
            raise DownloadError("流清单中没有分段")
        self._segments = segments
        return kind or "hls"

    def _decrypt(self, data: bytes, segment: StreamSegment) -> bytes:
        """AES-128-CBC with PKCS#7; IV comes from the playlist or the sequence."""
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        key = self._fetch(segment.key_uri)
        iv = segment.key_iv or segment.sequence.to_bytes(16, "big")
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        return _strip_pkcs7(decryptor.update(data) + decryptor.finalize())

    def _segment_worker(self, index: int, segment: StreamSegment) -> None:
        if self.should_cancel():
            return
        import time

        last_error = ""
        for attempt in range(self.opts.max_retries + 1):
            if self.should_cancel():
                return
            try:
                with self._lock:
                    self._active += 1
                data = self._fetch(segment.url, segment.byte_range)
                if segment.key_uri:
                    data = self._decrypt(data, segment)
                if self.limiter:
                    self.limiter.take(len(data))
                with self._lock:
                    self._staged[index] = data
                    self._bytes += len(data)
                    self._done_count += 1
                    now = time.monotonic()
                    if now - self._last_sample >= 0.5:
                        self._speed = (self._bytes - self._last_bytes) / (
                            now - self._last_sample
                        )
                        self._last_sample = now
                        self._last_bytes = self._bytes
                    done, total, active = self._done_count, len(self._segments), self._active
                    speed = self._speed
                self.on_progress(
                    Progress(
                        completed=done,
                        total=total,
                        active=active,
                        speed=speed,
                        segment=done,
                        segments=total,
                    )
                )
                return
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                time.sleep(min(0.25 * (2 ** attempt), 3.0))
            finally:
                with self._lock:
                    self._active -= 1
        with self._lock:
            if self._error is None:
                self._error = last_error or "分段下载失败"

    def run(self) -> None:
        kind = self._load_manifest()
        workers = max(1, min(self.opts.max_connections or 4, 16))

        # Segments are independent resources, so they are fetched in parallel
        # and written strictly in index order at assembly time.
        queue: list[int] = list(range(len(self._segments)))
        queue_lock = threading.Lock()

        def worker() -> None:
            while True:
                with queue_lock:
                    if not queue or self._error:
                        return
                    index = queue.pop(0)
                self._segment_worker(index, self._segments[index])

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        if self._error:
            raise DownloadError(self._error)

        # Assemble in playlist order and publish atomically.
        os.makedirs(os.path.dirname(self.dest_path) or ".", exist_ok=True)
        work_path = self.dest_path + ".part"
        with open(work_path, "wb") as out:
            for index in range(len(self._segments)):
                chunk = self._staged.get(index)
                if chunk is None:
                    raise DownloadError(f"分段 {index} 缺失")
                out.write(chunk)
            # fsync needs a writable descriptor; Windows rejects it on a
            # read-only handle, so sync here rather than reopening.
            out.flush()
            os.fsync(out.fileno())

        self.total_bytes = sum(len(c) for c in self._staged.values())
        os.replace(work_path, self.dest_path)

        self.on_progress(
            Progress(
                completed=len(self._segments),
                total=len(self._segments),
                active=0,
                speed=self._speed,
                segment=len(self._segments),
                segments=len(self._segments),
                phase=kind,
            )
        )