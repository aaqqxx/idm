"""HLS and DASH stream engine.

Streams are many small resources rather than one ranged object, so segments
are fetched concurrently, each written to its own file in a staging directory,
then concatenated in playlist order and published atomically.

Staging on disk (rather than in memory) is what makes resume possible: a
completed segment is renamed into place, so a crash or cancellation leaves the
finished segments behind and a later run skips them. The staging directory
carries a manifest recording a signature of the resolved playlist; if the
playlist changes, the signature no longer matches and the staged data is
discarded instead of being stitched to a different stream.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.request
from typing import Callable, Optional

from .dash_parser import parse_mpd
from .downloader import Cancelled, DownloadError, DownloadOptions, Progress, RateLimiter
from .hls_parser import parse_m3u8
from .http_engine import build_opener
from .stream_models import StreamSegment, looks_like_stream, select_variant

#: Checkpoint manifest version; bump if the on-disk layout changes.
MANIFEST_VERSION = 1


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


def _signature(segments, manifest_text: str = "") -> str:
    """A stable fingerprint of a resolved stream.

    Both the manifest body and the resolved segment list are hashed. Hashing
    the segment URLs alone would miss the case where a playlist keeps the same
    URLs but changes their contents (a re-encoded or rolling stream); the raw
    manifest text catches that. This plays the role a validator plays for ranged
    downloads.
    """
    digest = hashlib.sha256()
    if manifest_text:
        digest.update(manifest_text.encode("utf-8"))
        digest.update(b"||")
    for segment in segments:
        digest.update(segment.url.encode("utf-8"))
        digest.update(b"|")
        if segment.byte_range:
            offset, length = segment.byte_range
            digest.update(f"{offset}-{length}".encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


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
        self._staging_dir = dest_path + ".segments"
        self._manifest_path = os.path.join(self._staging_dir, "manifest.json")
        self._done: set = set()
        self._done_count = 0
        self._active = 0
        self._speed = 0.0
        self._last_sample = 0.0
        self._last_bytes = 0
        self._last_emit = 0.0
        self._bytes = 0
        self._error: Optional[str] = None
        self._segments = []
        self._kind = ""
        self._resumed_segments = 0
        self._manifest_text = ""
        self.total_bytes = 0

    #-- 打开一个流请求：走统一的 opener，代理/Cookie/Referer/认证全部生效 --#
    def _open(self, url: str, byte_range=None):
        """Open a stream request through the shared opener.

        Building the request by hand used to skip the configured proxy and the
        Cookie/Referer/Basic-auth options, so every stream download failed for
        users behind Clash even though plain downloads worked.
        """
        opener = build_opener(self.opts)
        req = urllib.request.Request(url)
        if byte_range and byte_range[0] is not None:
            offset, length = byte_range
            req.add_header("Range", f"bytes={offset}-{offset + length - 1}")
        return opener.open(req, timeout=self.opts.idle_timeout)

    #-- 读取一个小对象（清单、密钥、加密分段）到内存 --#
    def _fetch(self, url: str, byte_range=None) -> bytes:
        # 64 MiB is a generous ceiling for a manifest, a key, or one encrypted
        # segment; the old 512 MiB allowance invited an out-of-memory crash.
        with self._open(url, byte_range) as resp:
            return resp.read(64 * 1024 * 1024)

    #-- 读取流清单，失败时退避重试，避免一次抖动就整单失败 --#
    def _fetch_manifest(self, url: str) -> str:
        last_error = ""
        for attempt in range(self.opts.max_retries + 1):
            if self.should_cancel():
                raise Cancelled()
            try:
                return self._fetch(url).decode("utf-8", "replace")
            except Exception as exc:  # noqa: BLE001 - retried below
                last_error = str(exc) or exc.__class__.__name__
                time.sleep(min(0.5 * (2 ** attempt), 5.0))
        raise DownloadError(f"无法读取流清单：{last_error}")

    #-- 把一个分段直接流式写进暂存文件，大分段不再整块占用内存 --#
    def _fetch_segment_to_file(self, index: int, segment) -> int:
        """Stream one segment straight to its staging file.

        A single HLS/DASH segment can be hundreds of megabytes; reading it into
        memory in full is what turned a long stream into a RAM problem.
        """
        final = self._segment_file(index)
        tmp = final + ".download"
        written = 0
        try:
            with self._open(segment.url, segment.byte_range) as resp:
                with open(tmp, "wb") as out:
                    while True:
                        if self.should_cancel():
                            raise Cancelled()
                        block = resp.read(self.opts.buffer_size)
                        if not block:
                            break
                        if self.limiter:
                            self.limiter.take(len(block))
                        out.write(block)
                        written += len(block)
                        self._add_bytes(len(block))
                    out.flush()
                    os.fsync(out.fileno())
            os.replace(tmp, final)
        except BaseException:
            # A cancelled or failed segment must not leave a half file that a
            # later resume would mistake for a finished one.
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return written

    #-- 累加已下载字节、采样速度并按需上报进度 --#
    def _add_bytes(self, count: int) -> None:
        now = time.monotonic()
        with self._lock:
            self._bytes += count
            if now - self._last_sample >= 0.5:
                elapsed = max(now - self._last_sample, 1e-6)
                self._speed = (self._bytes - self._last_bytes) / elapsed
                self._last_sample = now
                self._last_bytes = self._bytes
            done, total = self._done_count, len(self._segments)
            active, speed = self._active, self._speed
        if now - self._last_emit < 0.2:
            return
        self._last_emit = now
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

    def _load_manifest(self) -> str:
        """Download the manifest and resolve it into an ordered segment list."""
        text = self._fetch_manifest(self.url)
        kind = looks_like_stream(text)

        if kind == "dash":
            self._manifest_text = text
            self._segments = parse_mpd(text, self.url, self.opts.prefer_height)
            return "dash"

        is_master, variants, segments = parse_m3u8(text, self.url)
        guard = 0
        while is_master and guard < 5:
            variant = select_variant(variants, self.opts.prefer_height)
            if not variant.url:
                raise DownloadError("流清单中缺少媒体地址")
            text = self._fetch_manifest(variant.url)
            is_master, variants, segments = parse_m3u8(text, variant.url)
            guard += 1

        if not segments:
            raise DownloadError("流清单中没有分段")
        self._segments = segments
        self._manifest_text = text
        return kind or "hls"

    def _decrypt(self, data: bytes, segment) -> bytes:
        """AES-128-CBC with PKCS#7; IV comes from the playlist or the sequence."""
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        key = self._fetch(segment.key_uri)
        iv = segment.key_iv or segment.sequence.to_bytes(16, "big")
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        return _strip_pkcs7(decryptor.update(data) + decryptor.finalize())

    # -- staging --------------------------------------------------------------

    def _segment_file(self, index: int) -> str:
        return os.path.join(self._staging_dir, f"{index:06d}.seg")

    def _prepare_staging(self, signature: str) -> None:
        """Create the staging directory, resuming only if the stream matches.

        A mismatching (or missing) manifest means the staged data is not for
        this stream, so it is wiped and the transfer starts over.
        """
        resume = False
        if os.path.isdir(self._staging_dir):
            try:
                with open(self._manifest_path, "r", encoding="utf-8") as fh:
                    manifest = json.load(fh)
                resume = (
                    manifest.get("version") == MANIFEST_VERSION
                    and manifest.get("signature") == signature
                    and manifest.get("count") == len(self._segments)
                )
            except (OSError, ValueError):
                resume = False

        if not resume:
            self._wipe_staging()
            os.makedirs(self._staging_dir, exist_ok=True)
            manifest = {
                "version": MANIFEST_VERSION,
                "source": self.url,
                "kind": self._kind,
                "signature": signature,
                "count": len(self._segments),
            }
            tmp = self._manifest_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(manifest, fh)
            os.replace(tmp, self._manifest_path)
            self._resumed_segments = 0
            return

        # Resume: trust only fully written segment files.
        for index in range(len(self._segments)):
            if os.path.exists(self._segment_file(index)):
                self._done.add(index)
        self._resumed_segments = len(self._done)
        self._done_count = len(self._done)
        for index in self._done:
            try:
                self._bytes += os.path.getsize(self._segment_file(index))
            except OSError:
                pass

    def _wipe_staging(self) -> None:
        import shutil

        if os.path.isdir(self._staging_dir):
            shutil.rmtree(self._staging_dir, ignore_errors=True)

    def _write_segment(self, index: int, data: bytes) -> None:
        """Write a segment atomically so a half-written file is never trusted."""
        final = self._segment_file(index)
        tmp = final + ".part"
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, final)

    # -- workers --------------------------------------------------------------

    #-- 下载一个分段：优先流式落盘，加密分段才整块解密后写入 --#
    def _segment_worker(self, index: int, segment) -> None:
        if self.should_cancel():
            return

        last_error = ""
        for attempt in range(self.opts.max_retries + 1):
            if self.should_cancel():
                return
            try:
                with self._lock:
                    self._active += 1
                if segment.key_uri:
                    data = self._fetch(segment.url, segment.byte_range)
                    data = self._decrypt(data, segment)
                    if self.limiter:
                        self.limiter.take(len(data))
                    self._write_segment(index, data)
                    self._add_bytes(len(data))
                else:
                    self._fetch_segment_to_file(index, segment)
                with self._lock:
                    self._done.add(index)
                    self._done_count += 1
                    done, total, active = (
                        self._done_count,
                        len(self._segments),
                        self._active,
                    )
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
            except Cancelled:
                # Pausing is not a failure: do not burn retries on it.
                return
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc) or exc.__class__.__name__
                time.sleep(min(0.25 * (2 ** attempt), 3.0))
            finally:
                with self._lock:
                    self._active -= 1
        with self._lock:
            if self._error is None:
                self._error = last_error or "分段下载失败"

    # -- run ------------------------------------------------------------------

    def run(self) -> None:
        self._kind = self._load_manifest()
        signature = _signature(self._segments, self._manifest_text)
        self._prepare_staging(signature)

        # Only fetch segments that are not already staged.
        pending = [i for i in range(len(self._segments)) if i not in self._done]
        workers = max(1, min(self.opts.max_connections or 4, 16))

        queue = list(pending)
        queue_lock = threading.Lock()

        def worker() -> None:
            while True:
                if self.should_cancel():
                    return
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

        if self.should_cancel():
            # Keep the staging directory so the task can be resumed later.
            raise Cancelled()
        if self._error:
            raise DownloadError(self._error)

        # Assemble in playlist order and publish atomically. Assembly of a long
        # stream takes real time, so it has to stay cancellable and report
        # progress instead of looking frozen at "download 100%".
        os.makedirs(os.path.dirname(self.dest_path) or ".", exist_ok=True)
        work_path = self.dest_path + ".part"
        total = 0
        reported = 0
        try:
            with open(work_path, "wb") as out:
                for index in range(len(self._segments)):
                    path = self._segment_file(index)
                    try:
                        with open(path, "rb") as seg:
                            # Copy in blocks so a large segment does not balloon
                            # memory during assembly.
                            while True:
                                if self.should_cancel():
                                    raise Cancelled()
                                block = seg.read(1024 * 1024)
                                if not block:
                                    break
                                out.write(block)
                                total += len(block)
                                if total - reported >= 8 * 1024 * 1024:
                                    reported = total
                                    self.on_progress(
                                        Progress(
                                            completed=total,
                                            total=0,
                                            active=0,
                                            speed=self._speed,
                                            segment=index,
                                            segments=len(self._segments),
                                            phase="合并分段中…",
                                        )
                                    )
                    except OSError as exc:
                        raise DownloadError(f"分段 {index} 缺失: {exc}") from exc
                out.flush()
                os.fsync(out.fileno())
        except Cancelled:
            # The staged segments are still on disk, so a resume can reassemble
            # later; the half-written output must not linger under any name.
            try:
                os.remove(work_path)
            except OSError:
                pass
            raise

        self.total_bytes = total
        os.replace(work_path, self.dest_path)

        # The finished file is published; the staging directory is now junk.
        self._wipe_staging()

        # Report real bytes at the end so the row stops claiming the file is as
        # big as the number of segments.
        self.on_progress(
            Progress(
                completed=total,
                total=total,
                active=0,
                speed=self._speed,
                segment=len(self._segments),
                segments=len(self._segments),
                phase=self._kind,
            )
        )
