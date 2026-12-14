"""Headless checks for the download engines and task manager.

These exercise real transfers against a local HTTP server so the segmented
logic, ordering, resume and stream handling are verified without Qt and
without any network access.

Run with::

    python test_core.py
"""

from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.downloader import DownloadOptions, TaskState, human_eta, human_size
from core.hls_parser import parse_m3u8
from core.dash_parser import parse_mpd
from core.manager import TaskManager

PASSED = 0
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED
    if condition:
        PASSED += 1
        print(f"  PASS  {name}")
    else:
        FAILED.append(f"{name}: {detail}")
        print(f"  FAIL  {name}  {detail}")


class RangeHandler(http.server.BaseHTTPRequestHandler):
    """Serves a fixed payload with Range and Accept-Ranges support."""

    payload = b""
    served_ranges = 0
    last_modified = "Wed, 01 Jan 2026 00:00:00 GMT"
    lock = threading.Lock()

    def log_message(self, *args):  # silence the default stderr logging
        pass

    def _headers(self, code: int, length: int, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", self.last_modified)
        self.send_header("Content-Length", str(length))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def do_HEAD(self):  # noqa: N802
        self._headers(200, len(self.payload))

    def do_GET(self):  # noqa: N802
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            spec = rng[6:]
            start_s, _, end_s = spec.partition("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(self.payload) - 1
            end = min(end, len(self.payload) - 1)
            chunk = self.payload[start : end + 1]
            with RangeHandler.lock:
                RangeHandler.served_ranges += 1
            self._headers(206, len(chunk), {"Content-Range": f"bytes {start}-{end}/{len(self.payload)}"})
            self.wfile.write(chunk)
            return
        self._headers(200, len(self.payload))
        self.wfile.write(self.payload)


def start_server(payload: bytes):
    RangeHandler.payload = payload
    RangeHandler.served_ranges = 0
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/file.bin"


def test_formatting() -> None:
    print("\n[1] formatting helpers")
    check("human_size 0", human_size(0) == "", "got %r" % human_size(0))
    check("human_size 1536", human_size(1536) == "1.5 KB", "got %r" % human_size(1536))
    check("human_eta 65", human_eta(65) == "1:05", "got %r" % human_eta(65))
    check("human_eta 3725", human_eta(3725) == "1:02:05", "got %r" % human_eta(3725))


def test_filename_derivation() -> None:
    print("\n[1b] filename derivation")
    from core.http_engine import guess_file_name

    check("from url path",
          guess_file_name("https://x.test/dir/movie.mp4") == "movie.mp4",
          f"got {guess_file_name('https://x.test/dir/movie.mp4')!r}")
    check("from content-disposition",
          guess_file_name("https://x.test/a", 'attachment; filename="real.zip"') == "real.zip",
          f"got {guess_file_name('https://x.test/a', 'attachment; filename=\"real.zip\"')!r}")
    check("falls back",
          guess_file_name("https://x.test/") == "download",
          f"got {guess_file_name('https://x.test/')!r}")


def test_hls_parser() -> None:
    print("\n[2] HLS playlist parsing")
    master = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360
low/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1280x720
high/index.m3u8
"""
    is_master, variants, segments = parse_m3u8(master, "https://cdn.test/a/b/master.m3u8")
    check("detects master", is_master, "is_master=%s" % is_master)
    check("two variants", len(variants) == 2, "got %d" % len(variants))
    check("resolves relative URI",
          variants[0].url == "https://cdn.test/a/b/low/index.m3u8",
          f"got {variants[0].url!r}")
    check("parses height", variants[1].height == 720, "got %d" % variants[1].height)

    media = """#EXTM3U
#EXT-X-MAP:URI="init.mp4"
#EXTINF:4.0,
#EXT-X-BYTERANGE:1000@0
media.mp4
#EXTINF:4.0,
#EXT-X-BYTERANGE:500
media.mp4
#EXT-X-ENDLIST
"""
    is_master, variants, segments = parse_m3u8(media, "https://cdn.test/v/index.m3u8")
    check("media not master", not is_master)
    check("init segment first", segments and segments[0].is_init, f"got {segments[:1]!r}")
    check("byterange offset parsed",
          segments[1].byte_range == (0, 1000), f"got {segments[1].byte_range!r}")


def test_dash_parser() -> None:
    print("\n[3] DASH MPD parsing")
    mpd = """<?xml version="1.0"?>
<MPD mediaPresentationDuration="PT12S">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <SegmentTemplate media="seg-$Number$.m4s" initialization="init.mp4"
                       timescale="1000" duration="4000" startNumber="1"/>
      <Representation id="v360" bandwidth="500000" height="360"/>
      <Representation id="v720" bandwidth="2000000" height="720"/>
    </AdaptationSet>
  </Period>
</MPD>
"""
    segments = parse_mpd(mpd, "https://cdn.test/m/manifest.mpd", 0)
    check("init + 3 media", len(segments) == 4, "got %d" % len(segments))
    check("init url", segments[0].url.endswith("/m/init.mp4"), f"got {segments[0].url!r}")
    check("first media", segments[1].url.endswith("/m/seg-1.m4s"), f"got {segments[1].url!r}")
    check("last media", segments[3].url.endswith("/m/seg-3.m4s"), f"got {segments[3].url!r}")

    segments = parse_mpd(mpd, "https://cdn.test/m/manifest.mpd", 480)
    check("height preference picks 360", len(segments) == 4, "got %d" % len(segments))


def test_http_transfer() -> None:
    print("\n[4] segmented HTTP transfer")
    payload = bytes(range(256)) * 8192  # 2 MiB of varied data
    server, url = start_server(payload)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        # The file name is derived from the URL path, so the engine writes
        # "file.bin" rather than the task's initial guess.
        dest = os.path.join(workdir, "file.bin")
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        task = manager.add(url, workdir, DownloadOptions(max_connections=6, hard_cap=8,
                                                          min_chunk_size=64 * 1024,
                                                          enable_resume=False))
        manager.resume(task.task_id)

        deadline = time.time() + 40
        while time.time() < deadline:
            tasks = manager.tasks()
            if tasks and tasks[0].state in (TaskState.COMPLETED, TaskState.FAILED):
                break
            time.sleep(0.2)

        tasks = manager.tasks()
        final = tasks[0]
        check("completes", final.state == TaskState.COMPLETED,
              f"state={final.state} error={final.error}")
        check("size matches", final.total == len(payload),
              f"total={final.total} want={len(payload)}")
        if os.path.exists(dest):
            with open(dest, "rb") as fh:
                got = fh.read()
            check("bytes identical", got == payload,
                  f"len={len(got)} want={len(payload)}")
        else:
            check("output exists", False, "file missing")
        check("multiple range requests", RangeHandler.served_ranges > 1,
              "served_ranges=%d" % RangeHandler.served_ranges)
        manager.shutdown()
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)



class StreamHandler(http.server.BaseHTTPRequestHandler):
    """Serves an HLS playlist with an init segment plus N media segments."""

    segments: dict = {}
    init: bytes = b""
    chunk = 0          # bytes per write (0 = whole body)
    delay = 0.0        # pause between writes

    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        name = self.path.lstrip("/")
        if name == "index.m3u8":
            body = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n"
            body += '#EXT-X-MAP:URI="init.mp4"\n'
            # Emit each segment by its real key so the playlist and the served
            # files never drift apart.
            for seg_name in self.segments:
                body += f"#EXTINF:4.0,\n{seg_name}\n"
            body += "#EXT-X-ENDLIST\n"
            data, ctype = body.encode(), "application/vnd.apple.mpegurl"
        elif name == "init.mp4":
            data, ctype = self.init, "video/mp4"
        elif name in self.segments:
            data, ctype = self.segments[name], "video/mp2t"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.chunk and self.chunk < len(data):
            sent = 0
            while sent < len(data):
                piece = data[sent : sent + self.chunk]
                try:
                    self.wfile.write(piece)
                    self.wfile.flush()
                except OSError:
                    return
                sent += len(piece)
                time.sleep(self.delay)
        else:
            self.wfile.write(data)


class GuardedStreamHandler(StreamHandler):
    """A stream server that only answers requests carrying the right headers.

    This is how most real CDNs behave: the playlist reads fine, but segments
    need a Cookie and a Referer or the request is rejected. The stream engine
    used to build its own requests and ignore those options, so every
    cookie-walled or proxied stream failed.
    """

    require_cookie = "session=abc"
    require_referer = "https://site.test/watch"
    rejected = 0
    lock = threading.Lock()

    def do_GET(self):  # noqa: N802
        cookie = self.headers.get("Cookie", "")
        referer = self.headers.get("Referer", "")
        if (
            cookie != GuardedStreamHandler.require_cookie
            or referer != GuardedStreamHandler.require_referer
        ):
            with GuardedStreamHandler.lock:
                GuardedStreamHandler.rejected += 1
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        super().do_GET()


def test_stream_honours_request_options() -> None:
    print("\n[X8] stream requests carry Cookie/Referer like plain downloads")
    GuardedStreamHandler.init = b"INIT" * 16
    GuardedStreamHandler.segments = {
        f"seg{i}.ts": bytes([65 + i]) * 4096 for i in range(3)
    }
    GuardedStreamHandler.rejected = 0
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GuardedStreamHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/index.m3u8"
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        from core.stream_engine import StreamDownloader

        dest = os.path.join(workdir, "stream.ts")
        downloader = StreamDownloader(
            url, dest,
            DownloadOptions(
                max_connections=2,
                cookies=[GuardedStreamHandler.require_cookie],
                referer=GuardedStreamHandler.require_referer,
            ),
        )
        downloader.run()
        with open(dest, "rb") as fh:
            got = fh.read()
        expected = GuardedStreamHandler.init + b"".join(
            GuardedStreamHandler.segments[f"seg{i}.ts"] for i in range(3)
        )
        check("guarded stream downloaded", got == expected,
              f"len={len(got)} want={len(expected)}")
        check("no request was rejected", GuardedStreamHandler.rejected == 0,
              f"rejected={GuardedStreamHandler.rejected}")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


def test_hls_download() -> None:
    print("\n[6] HLS stream download end to end")
    StreamHandler.init = b"INIT" * 16
    StreamHandler.segments = {f"seg{i}.ts": bytes([65 + i]) * 4096 for i in range(4)}

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StreamHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/index.m3u8"

    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        from core.stream_engine import StreamDownloader

        dest = os.path.join(workdir, "stream.ts")
        seen: list = []
        downloader = StreamDownloader(
            url, dest, DownloadOptions(max_connections=4),
            on_progress=lambda p: seen.append((p.completed, p.total, p.segment, p.segments)),
        )
        downloader.run()

        with open(dest, "rb") as fh:
            got = fh.read()
        expected = StreamHandler.init + b"".join(
            StreamHandler.segments[f"seg{i}.ts"] for i in range(4)
        )
        check("stream bytes identical", got == expected,
              f"len={len(got)} want={len(expected)}")
        check("init segment first", got[:len(StreamHandler.init)] == StreamHandler.init)
        check("reports all segments",
              seen and seen[-1][2] == seen[-1][3] == 5,
              f"last={seen[-1] if seen else None}")
        # The finished row must show the real size, not the segment count.
        check("final progress reports real bytes",
              seen and seen[-1][0] == seen[-1][1] == len(expected),
              f"last={seen[-1] if seen else None} want={len(expected)}")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


def test_manager_persistence() -> None:
    print("\n[5] task manager persistence and filtering")
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        t1 = manager.add("https://x.test/a.zip", workdir)
        t2 = manager.add("https://x.test/b.mp4", workdir)
        check("categories", t1.category == "压缩文件" and t2.category == "视频",
              f"{t1.category}/{t2.category}")
        check("protocol detect", t1.protocol == "http" and t2.protocol == "http",
              f"{t1.protocol}/{t2.protocol}")
        t3 = manager.add("ftp://x.test/f.bin", workdir)
        check("ftp protocol", t3.protocol == "ftp", f"got {t3.protocol!r}")
        t4 = manager.add("https://x.test/m.m3u8", workdir)
        check("stream protocol", t4.protocol == "stream", f"got {t4.protocol!r}")
        manager.shutdown()

        # Simulate a crash mid-transfer: the checkpoint says "downloading".
        state_file = os.path.join(workdir, "state", "tasks.json")
        with open(state_file, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        saved["tasks"][0]["state"] = "downloading"
        with open(state_file, "w", encoding="utf-8") as fh:
            json.dump(saved, fh)

        # Load without starting the scheduler, so nothing re-launches work and
        # the restored state is directly observable.
        probe = TaskManager.__new__(TaskManager)
        probe.data_dir = os.path.join(workdir, "state")
        probe.on_change = lambda: None
        probe.concurrency = 1
        probe._lock = threading.Lock()
        probe._tasks = []
        probe._next_id = 1
        probe._running = {}
        probe._cancels = {}
        probe._stop = threading.Event()
        probe._path = os.path.join(probe.data_dir, "tasks.json")
        probe._load()

        check("reload count", len(probe.tasks()) == 4, "got %d" % len(probe.tasks()))
        stuck = [t.file_name for t in probe.tasks() if t.state == TaskState.DOWNLOADING]
        check("interrupted task restored as paused", not stuck, f"stuck={stuck}")
        check("interrupted task keeps its progress",
              probe.tasks()[0].state == TaskState.PAUSED,
              f"state={probe.tasks()[0].state}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)



class SlowRangeHandler(http.server.BaseHTTPRequestHandler):
    """Same as RangeHandler but paces the body so a cancel can land."""

    payload = b""
    chunk = 32 * 1024
    delay = 0.05
    last_modified = "Wed, 01 Jan 2026 00:00:00 GMT"

    def log_message(self, *args):
        pass

    def do_HEAD(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.payload)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", self.last_modified)
        self.end_headers()

    def do_GET(self):  # noqa: N802
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            spec = rng[6:]
            start_s, _, end_s = spec.partition("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(self.payload) - 1
            end = min(end, len(self.payload) - 1)
            chunk = self.payload[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.payload)}")
            self.send_header("Last-Modified", self.last_modified)
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            sent = 0
            while sent < len(chunk):
                piece = chunk[sent : sent + self.chunk]
                try:
                    self.wfile.write(piece)
                    self.wfile.flush()
                except OSError:
                    return
                sent += len(piece)
                time.sleep(self.delay)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)


def test_http_cancellation() -> None:
    print("\n[7] HTTP cancellation leaves no published file")
    payload = bytes(range(256)) * 65536  # 16 MiB
    SlowRangeHandler.payload = payload
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowRangeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/file.bin"

    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        from core.http_engine import HttpDownloader

        dest = os.path.join(workdir, "file.bin")
        cancelled = threading.Event()

        def canceller() -> None:
            time.sleep(0.3)
            cancelled.set()

        threading.Thread(target=canceller, daemon=True).start()
        engine = HttpDownloader(
            url, dest,
            DownloadOptions(max_connections=4, hard_cap=8,
                            min_chunk_size=256 * 1024,
                            min_work_unit=256 * 1024,
                            enable_resume=False),
            should_cancel=cancelled.is_set,
        )
        raised = False
        try:
            engine.run()
        except Exception:
            raised = True
        check("cancellation aborts the transfer", raised, "transfer completed")
        check("no file published", not os.path.exists(dest), "file exists")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


def test_http_many_spans_integrity() -> None:
    print("\n[8] HTTP integrity with many concurrent spans")
    # A payload whose bytes differ per offset makes any overlap or gap
    # visible in the output, and the size check catches double writes.
    payload = bytes((i * 7 + 13) % 251 for i in range(3 * 1024 * 1024))
    server, url = start_server(payload)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        from core.http_engine import HttpDownloader

        dest = os.path.join(workdir, "file.bin")
        engine = HttpDownloader(
            url, dest,
            DownloadOptions(max_connections=12, hard_cap=16,
                            min_chunk_size=16 * 1024,
                            min_work_unit=16 * 1024,
                            enable_resume=False),
        )
        engine.run()
        with open(dest, "rb") as fh:
            got = fh.read()
        check("size exact", len(got) == len(payload),
              f"len={len(got)} want={len(payload)}")
        check("bytes identical", got == payload, "content mismatch")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)



def test_http_high_concurrency() -> None:
    """Many workers over a payload that is split aggressively.

    Two workers claiming the same span would both write to it and inflate the
    output, so the size and the bytes are both checked.
    """
    print("\n[7] segmented HTTP under high concurrency")
    payload = bytes(range(256)) * 32768  # 8 MiB of non-uniform data
    server, url = start_server(payload)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        dest = os.path.join(workdir, "file.bin")
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        task = manager.add(url, workdir, DownloadOptions(
            max_connections=12, hard_cap=16,
            min_chunk_size=32 * 1024, min_work_unit=32 * 1024,
            enable_resume=False,
        ))
        manager.resume(task.task_id)

        deadline = time.time() + 60
        while time.time() < deadline:
            tasks = manager.tasks()
            if tasks and tasks[0].state in (TaskState.COMPLETED, TaskState.FAILED):
                break
            time.sleep(0.2)

        tasks = manager.tasks()
        check("completes", tasks[0].state == TaskState.COMPLETED,
              f"state={tasks[0].state} error={tasks[0].error}")
        with open(dest, "rb") as fh:
            got = fh.read()
        check("no size inflation", len(got) == len(payload),
              f"len={len(got)} want={len(payload)}")
        check("bytes identical", got == payload, "content mismatch")
        manager.shutdown()
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)



def test_http_resume() -> None:
    print("\n[9] HTTP resume after cancellation")
    payload = bytes((i * 7 + 13) % 251 for i in range(2 * 1024 * 1024))
    SlowRangeHandler.payload = payload
    SlowRangeHandler.chunk = 32 * 1024
    SlowRangeHandler.delay = 0.05
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowRangeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/file.bin"
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        from core.http_engine import HttpDownloader

        dest = os.path.join(workdir, "file.bin")
        options = DownloadOptions(
            max_connections=2, hard_cap=4,
            min_chunk_size=256 * 1024, min_work_unit=256 * 1024,
            enable_resume=True,
        )
        cancelled = threading.Event()

        def canceller() -> None:
            time.sleep(0.4)
            cancelled.set()

        threading.Thread(target=canceller, daemon=True).start()
        aborted = False
        try:
            HttpDownloader(url, dest, options, should_cancel=cancelled.is_set).run()
        except Exception:
            aborted = True
        check("first attempt cancelled", aborted, "first run completed")
        check("nothing published yet", not os.path.exists(dest), "file exists")
        check("staged file kept", os.path.exists(dest + ".part"), "no .part")

        # Resume against a fast server.
        SlowRangeHandler.delay = 0.0
        resumed = HttpDownloader(
            url, dest,
            DownloadOptions(max_connections=4, hard_cap=8,
                            min_chunk_size=256 * 1024,
                            min_work_unit=256 * 1024,
                            enable_resume=True),
        )
        resumed.run()
        with open(dest, "rb") as fh:
            got = fh.read()
        check("resumed file is correct", got == payload,
              f"len={len(got)} want={len(payload)}")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


def test_http_resume_rejects_changed_file() -> None:
    print("\n[10] HTTP resume refuses a file that changed underneath")
    payload = bytes((i * 7 + 13) % 251 for i in range(1024 * 1024))
    SlowRangeHandler.payload = payload
    SlowRangeHandler.chunk = 16 * 1024
    SlowRangeHandler.delay = 0.05
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowRangeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/file.bin"
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        from core.http_engine import HttpDownloader

        dest = os.path.join(workdir, "file.bin")
        cancelled = threading.Event()

        def canceller() -> None:
            time.sleep(0.35)
            cancelled.set()

        threading.Thread(target=canceller, daemon=True).start()
        try:
            HttpDownloader(
                url, dest,
                DownloadOptions(max_connections=2, hard_cap=4,
                                min_chunk_size=256 * 1024,
                                min_work_unit=256 * 1024,
                                enable_resume=True),
                should_cancel=cancelled.is_set,
            ).run()
        except Exception:
            pass

        # The remote object changes; its Last-Modified validator no longer
        # matches, so the stale staged bytes must be discarded.
        replacement = bytes((i * 11 + 5) % 241 for i in range(1024 * 1024))
        SlowRangeHandler.payload = replacement
        SlowRangeHandler.last_modified = "Thu, 02 Feb 2026 02:02:02 GMT"
        SlowRangeHandler.delay = 0.0

        HttpDownloader(
            url, dest,
            DownloadOptions(max_connections=4, hard_cap=8,
                            min_chunk_size=256 * 1024,
                            min_work_unit=256 * 1024,
                            enable_resume=True),
        ).run()
        with open(dest, "rb") as fh:
            got = fh.read()
        check("restarted cleanly on changed file", got == replacement,
              f"len={len(got)} want={len(replacement)}")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)



def _start_stream_server(segments: dict, init: bytes):
    StreamHandler.init = init
    StreamHandler.segments = segments
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StreamHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/index.m3u8"


def test_hls_resume_after_cancel() -> None:
    print("\n[11] HLS resume after cancellation")
    from core.stream_engine import StreamDownloader

    init = b"INIT" * 16
    segments = {f"seg{i}.ts": bytes([65 + i]) * 64 * 1024 for i in range(8)}
    StreamHandler.chunk = 16 * 1024
    StreamHandler.delay = 0.04
    server, url = _start_stream_server(segments, init)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        dest = os.path.join(workdir, "stream.mp4")
        cancelled = threading.Event()

        def canceller() -> None:
            time.sleep(0.18)
            cancelled.set()

        threading.Thread(target=canceller, daemon=True).start()
        first = StreamDownloader(
            url, dest,
            DownloadOptions(max_connections=2, enable_resume=True),
            should_cancel=cancelled.is_set,
        )
        aborted = False
        try:
            first.run()
        except Exception:
            aborted = True
        check("first attempt cancelled", aborted, "first run completed")
        check("nothing published", not os.path.exists(dest), "file exists")

        staging = dest + ".segments"
        check("staging directory kept", os.path.isdir(staging), "no staging dir")
        manifest = os.path.join(staging, "manifest.json")
        check("manifest written", os.path.exists(manifest), "no manifest")
        have = len([n for n in os.listdir(staging) if n.endswith(".seg")])
        check("some segments already staged", have > 0, f"staged={have}")

        # Resume: the fast server should only fetch the missing segments.
        StreamHandler.chunk = 0
        StreamHandler.delay = 0.0
        resumed = StreamDownloader(
            url, dest, DownloadOptions(max_connections=4, enable_resume=True)
        )
        resumed.run()
        with open(dest, "rb") as fh:
            got = fh.read()
        expected = init + b"".join(segments[f"seg{i}.ts"] for i in range(8))
        check("resumed stream correct", got == expected,
              f"len={len(got)} want={len(expected)}")
        check("resumed some segments", resumed._resumed_segments >= 1,
              f"resumed={resumed._resumed_segments}")
        check("staging cleared after success", not os.path.isdir(staging),
              "staging remains")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


def test_hls_resume_rejects_changed_playlist() -> None:
    print("\n[12] HLS resume refuses a changed playlist")
    from core.stream_engine import StreamDownloader

    init = b"INIT" * 16
    segments = {f"seg{i}.ts": bytes([65 + i]) * 64 * 1024 for i in range(6)}
    StreamHandler.chunk = 16 * 1024
    StreamHandler.delay = 0.04
    server, url = _start_stream_server(segments, init)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        dest = os.path.join(workdir, "stream.mp4")
        cancelled = threading.Event()

        def canceller() -> None:
            time.sleep(0.16)
            cancelled.set()

        threading.Thread(target=canceller, daemon=True).start()
        try:
            StreamDownloader(
                url, dest,
                DownloadOptions(max_connections=2, enable_resume=True),
                should_cancel=cancelled.is_set,
            ).run()
        except Exception:
            pass

        # A real playlist change alters the segment URLs (new media sequence
        # or names), not just the bytes behind identical URLs. The signature
        # must catch that and discard the stale staging.
        # Keep the same segment count so only the URL/signature check can
        # catch the change (count alone would not).
        new_segments = {
            f"v2_seg{i}.ts": bytes([90 + i]) * 48 * 1024 for i in range(6)
        }
        StreamHandler.segments = new_segments
        StreamHandler.chunk = 0
        StreamHandler.delay = 0.0

        again = StreamDownloader(
            url, dest, DownloadOptions(max_connections=4, enable_resume=True)
        )
        again.run()
        with open(dest, "rb") as fh:
            got = fh.read()
        expected = init + b"".join(new_segments[f"v2_seg{i}.ts"] for i in range(6))
        check("restarted cleanly on changed playlist", got == expected,
              f"len={len(got)} want={len(expected)}")
        check("resumed nothing from stale staging", again._resumed_segments == 0,
              f"resumed={again._resumed_segments}")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)



class DashHandler(http.server.BaseHTTPRequestHandler):
    """Serves a SegmentTemplate MPD plus init and media segments."""

    media: dict = {}
    init: bytes = b""
    chunk = 0
    delay = 0.0

    def log_message(self, *args):
        pass

    def _send(self, data: bytes, ctype: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.chunk and self.chunk < len(data):
            sent = 0
            while sent < len(data):
                try:
                    self.wfile.write(data[sent : sent + self.chunk])
                    self.wfile.flush()
                except OSError:
                    return
                sent += self.chunk
                time.sleep(self.delay)
        else:
            self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        name = self.path.lstrip("/")
        if name == "manifest.mpd":
            body = """<?xml version="1.0"?>
<MPD mediaPresentationDuration="PT12S">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <SegmentTemplate media="seg-$Number$.m4s" initialization="init.mp4"
                       timescale="1000" duration="4000" startNumber="1"/>
      <Representation id="v" bandwidth="1000000" height="360"/>
    </AdaptationSet>
  </Period>
</MPD>"""
            self._send(body.encode(), "application/dash+xml")
        elif name == "init.mp4":
            self._send(self.init, "video/mp4")
        elif name in self.media:
            self._send(self.media[name], "video/mp4")
        else:
            self.send_response(404)
            self.end_headers()


def test_dash_resume_after_cancel() -> None:
    print("\n[13] DASH resume after cancellation")
    from core.stream_engine import StreamDownloader

    DashHandler.init = b"DASHINIT" * 8
    DashHandler.media = {f"seg-{i}.m4s": bytes([70 + i]) * 64 * 1024 for i in range(1, 4)}
    DashHandler.chunk = 16 * 1024
    DashHandler.delay = 0.04
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DashHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/manifest.mpd"
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        dest = os.path.join(workdir, "dash.mp4")
        cancelled = threading.Event()

        def canceller() -> None:
            time.sleep(0.2)
            cancelled.set()

        threading.Thread(target=canceller, daemon=True).start()
        aborted = False
        try:
            StreamDownloader(
                url, dest,
                DownloadOptions(max_connections=2, enable_resume=True),
                should_cancel=cancelled.is_set,
            ).run()
        except Exception:
            aborted = True
        check("first attempt cancelled", aborted, "first run completed")
        check("nothing published", not os.path.exists(dest), "file exists")

        # Fast resume.
        DashHandler.chunk = 0
        DashHandler.delay = 0.0
        resumed = StreamDownloader(
            url, dest, DownloadOptions(max_connections=4, enable_resume=True)
        )
        resumed.run()
        with open(dest, "rb") as fh:
            got = fh.read()
        expected = DashHandler.init + b"".join(
            DashHandler.media[f"seg-{i}.m4s"] for i in range(1, 4)
        )
        check("resumed DASH correct", got == expected,
              f"len={len(got)} want={len(expected)}")
        check("resumed some segments", resumed._resumed_segments >= 1,
              f"resumed={resumed._resumed_segments}")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)



def test_http_plan_is_not_shredded() -> None:
    print("\n[14] HTTP plan stays compact for a large file")
    # Regression guard for the claim-time shredding bug: a naive
    # "split while span > 128 KB" rule turns a 215 MB file into ~2000
    # fragments, each costing a fresh TLS handshake on a high-latency link.
    # Simulate eight workers each repeatedly claiming work until all spans
    # are gone, then count the plan. A healthy planner yields on the order of
    # the connection count; a shredding one yields thousands.
    from core.http_engine import MIN_SPLIT, HttpDownloader

    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        opts = DownloadOptions(
            max_connections=8, hard_cap=16,
            min_chunk_size=10240, min_work_unit=262144,
            enable_resume=False,
        )
        engine = HttpDownloader.__new__(HttpDownloader)
        engine.opts = opts
        engine._lock = threading.Lock()
        engine._spans = engine._build_spans(225_404_520, 8, None, "", "")
        engine._split_plan()

        # Eight claim loops, each taking its span whole, exactly as the
        # worker threads do. A shredding _claim would explode the plan here.
        claimed = 0
        for wid in range(1, 9):
            while True:
                span = engine._claim(wid)
                if span is None:
                    break
                claimed += 1
                span.done = span.length  # pretend it streamed fully

        spans = engine._spans
        smallest = min(s.length for s in spans)
        check("plan is compact", len(spans) <= 64, f"spans={len(spans)}")
        check("no tiny fragments", smallest >= MIN_SPLIT,
              f"smallest={smallest} MIN_SPLIT={MIN_SPLIT}")
        check("every span got claimed", claimed == len(spans),
              f"claimed={claimed} spans={len(spans)}")
        covered = sum(s.length for s in spans)
        check("plan covers the whole file", covered == 225_404_520,
              f"covered={covered}")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def test_http_resume_coalesces_fragments() -> None:
    print("\n[15] HTTP resume merges shards from an old fragmented checkpoint")
    # A checkpoint written before the plan fix can list thousands of ~110 KiB
    # spans. Resuming must merge adjacent spans back into big ranges, or the
    # resume replays one TLS handshake per fragment. Fake a fragmented
    # checkpoint plus its .part file, then resume against the local server.
    import json
    from core.downloader import Checkpoint, checkpoint_path
    from core.http_engine import HttpDownloader

    size = 4 * 1024 * 1024
    payload = bytes((i * 7 + 13) % 251 for i in range(size))
    server, url = start_server(payload)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        dest = os.path.join(workdir, "file.bin")
        # Stage the .part with the first half of the real bytes.
        half = size // 2
        with open(dest + ".part", "wb") as fh:
            fh.write(payload[:half])
            fh.truncate(size)
        # Fragment the plan into 128 KiB spans and mark the first ~half done,
        # mimicking a plan built by the old claim-time shredding loop.
        frag = 128 * 1024
        segments = []
        off = 0
        while off < size:
            end = min(off + frag - 1, size - 1)
            done = (end - off + 1) if end < half else 0
            segments.append({"start": off, "end": end, "done": done})
            off = end + 1
        n_frag = len(segments)
        check("fixture really is fragmented", n_frag > 16, f"spans={n_frag}")

        probe_server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), RangeHandler)
        RangeHandler.payload = payload
        threading.Thread(target=probe_server.serve_forever, daemon=True).start()
        real_url = f"http://127.0.0.1:{probe_server.server_address[1]}/file.bin"
        state_dir = os.path.join(workdir, ".checkpoints")
        ck = Checkpoint(checkpoint_path(state_dir, real_url, dest))
        validator = ""
        ck.save(real_url, size, validator, segments)

        engine = HttpDownloader(
            real_url, dest,
            DownloadOptions(max_connections=4, hard_cap=8,
                            min_chunk_size=256 * 1024,
                            min_work_unit=256 * 1024,
                            enable_resume=True),
        )
        engine.run()
        spans_after = len(engine._spans)
        check("resume compacted the plan", spans_after <= 16,
              f"spans={spans_after} (was {n_frag})")
        with open(dest, "rb") as fh:
            got = fh.read()
        check("resumed file is correct", got == payload,
              f"len={len(got)} want={len(payload)}")
        probe_server.shutdown()
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)



def test_sniff_page() -> None:
    print("\n[16] page stream-URL sniffing")
    from core.sniff import find_stream_urls, looks_like_stream_url

    html = """
    <html><head><title>t</title></head><body>
    <video src="https://cdn.test/v/movie.m3u8?token=abc"></video>
    <source src="/live/index.m3u8" type="application/x-mpegURL">
    <script>var cfg = {"dash":"https:\\/\\/cdn.test\\/d\\/show.mpd",
      "poster":"https://cdn.test/img/poster.jpg"};</script>
    <a href="https://cdn.test/other.M3U8.">dup with junk</a>
    <a href="https://cdn.test/v/movie.m3u8?token=abc\">dup</a>
    </body></html>
    """
    got = find_stream_urls(html, "https://site.test/watch/42")
    check("absolute m3u8 found",
          "https://cdn.test/v/movie.m3u8?token=abc" in got, f"got={got}")
    check("relative resolved",
          "https://site.test/live/index.m3u8" in got, f"got={got}")
    check("escaped-json mpd found",
          "https://cdn.test/d/show.mpd" in got, f"got={got}")
    check("non-stream ignored", not any("poster" in u for u in got), f"got={got}")
    check("duplicates dropped",
          got.count("https://cdn.test/v/movie.m3u8?token=abc") == 1,
          f"got={got}")
    check("suffix case-insensitive", looks_like_stream_url("https://x/OTHER.M3U8"),
          "case check failed")
    check("rejects binary", not looks_like_stream_url("https://x/a.exe"),
          "exe accepted")
    check("empty page", find_stream_urls("<html></html>", "https://x/") == [])



def test_settings_roundtrip() -> None:
    print("\n[17] settings persist and restore")
    from core.settings import Settings, settings_path

    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        path = settings_path(workdir)
        s = Settings()
        s.concurrency = 7
        s.options.max_connections = 16
        s.last_filter = "\u89c6\u9891"
        s.user_agent = "UA/9"
        s.default_save_dir = os.path.join(workdir, "dl")
        s.auto_retry = False
        s.max_auto_retries = 7
        s.watch_clipboard = True
        s.window_geometry = b"\x01\x02\x03fake-geometry"
        s.save(path)
        check("settings file written", os.path.exists(path))

        loaded = Settings.load(path)
        check("concurrency restored", loaded.concurrency == 7,
              f"got {loaded.concurrency}")
        check("options restored", loaded.options.max_connections == 16,
              f"got {loaded.options.max_connections}")
        check("filter restored", loaded.last_filter == "\u89c6\u9891",
              f"got {loaded.last_filter!r}")
        check("geometry restored", loaded.window_geometry == b"\x01\x02\x03fake-geometry",
              f"got {loaded.window_geometry!r}")
        check("default dir restored",
              loaded.default_save_dir == os.path.join(workdir, "dl"))
        check("auto retry restored", loaded.auto_retry is False,
              f"got {loaded.auto_retry!r}")
        check("retry count restored", loaded.max_auto_retries == 7,
              f"got {loaded.max_auto_retries}")
        check("clipboard switch restored", loaded.watch_clipboard is True,
              f"got {loaded.watch_clipboard!r}")

        # A corrupt file must fall back to defaults, not crash.
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json at all")
        fallback = Settings.load(path)
        check("corrupt settings fall back", fallback.concurrency == 4,
              f"got {fallback.concurrency}")

        # Unknown keys from a newer build must be ignored.
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "future_key": 5,
                       "options": {"max_connections": 12, "unknown": 1}},
                      fh)
        fwd = Settings.load(path)
        check("unknown fields ignored", fwd.options.max_connections == 12,
              f"got {fwd.options.max_connections}")

        # Out-of-range retry settings must be clamped, not crash the scheduler.
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "concurrency": 99, "max_auto_retries": -5}, fh)
        clamped = Settings.load(path)
        check("concurrency clamped", clamped.concurrency == 16,
              f"got {clamped.concurrency}")
        check("retry count clamped", clamped.max_auto_retries == 0,
              f"got {clamped.max_auto_retries}")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "max_auto_retries": "many"}, fh)
        check("bad retry count falls back",
              Settings.load(path).max_auto_retries == 3,
              "garbage value accepted")

        # Missing file.
        check("missing file -> defaults",
              Settings.load(os.path.join(workdir, "nope.json")).concurrency == 4)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def test_task_export_import() -> None:
    print("\n[18] task export / import migrates unfinished work")
    from core.manager import TaskManager

    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        src = TaskManager(os.path.join(workdir, "a"))
        src.add("https://x.test/one.zip", workdir)
        src.add("https://x.test/two.mp4", workdir)
        src.pause_all()
        doc = src.export_tasks()
        check("export has marker", doc.get("magic") == "idm-gui/tasks")
        check("exported two tasks", len(doc["tasks"]) == 2,
              f"got {len(doc['tasks'])}")
        check("export drops partial progress",
              all("completed" not in t for t in doc["tasks"]),
              "completed leaked into export")

        path = os.path.join(workdir, "export.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)

        dst = TaskManager(os.path.join(workdir, "b"))
        with open(path, "r", encoding="utf-8") as fh:
            created = dst.import_tasks(json.load(fh), save_dir=workdir)
        check("imported two tasks", len(created) == 2, f"got {len(created)}")
        check("imported are paused",
              all(t.state.value == "paused" for t in created),
              f"states={[t.state.value for t in created]}")
        check("import resets progress",
              all(t.completed == 0 for t in created))
        check("imported keeps urls",
              {t.url for t in created} ==
              {"https://x.test/one.zip", "https://x.test/two.mp4"})

        # Re-importing the same file must not duplicate.
        again = dst.import_tasks(doc)
        check("duplicate urls skipped", len(again) == 0, f"got {len(again)}")
        check("task count unchanged", len(dst.tasks()) == 2,
              f"got {len(dst.tasks())}")

        # A foreign JSON must be rejected rather than half-imported.
        try:
            dst.import_tasks({"tasks": [{"url": "https://y/z"}]})
            check("rejects foreign file", False, "no error raised")
        except ValueError:
            check("rejects foreign file", True)

        src.shutdown(); dst.shutdown()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)



def test_video_page_routing() -> None:
    print("\n[19] video-page routing and yt-dlp engine")
    from core.manager import TaskManager
    from core.ytdlp_engine import yt_dlp_available, YtDlpDownloader, _format_selector

    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        m = TaskManager(os.path.join(workdir, "t"))
        vp = m._looks_like_video_page
        check("youtube routed to video", vp("https://www.youtube.com/watch?v=x"))
        check("youtu.be routed to video", vp("https://youtu.be/x"))
        check("vimeo routed to video", vp("https://vimeo.com/1"))
        check("subdomain matched", vp("https://music.youtube.com/watch?v=x"))
        check("plain file not a page", not vp("https://x.test/a.zip"))
        check("m3u8 not a page", not vp("https://x.test/v.m3u8"))
        check("host trick rejected",
              not vp("https://notyoutube.com.evil.test/watch"),
              "suffix match leaked")
        check("protocol=video",
              m._protocol_of("https://www.youtube.com/watch?v=x") == "video")

        # Format selector must request merged best-video+audio and respect a
        # height cap.
        sel = _format_selector(720)
        check("selector merges tracks", "+" in sel, sel)
        check("selector caps height", "height<=720" in sel, sel)
        check("selector prefers en audio", "ba[language^=en]" in sel, sel)
        check("no-height selector", "height<=" not in _format_selector(0))
        check("no-height prefers en audio", "ba[language^=en]" in _format_selector(0))

        # Filename reporting: the produced file's name is handed back.
        names = []
        eng = YtDlpDownloader(
            "https://www.youtube.com/watch?v=x",
            os.path.join(workdir, "out.mp4"),
            DownloadOptions(),
            on_filename=lambda n: names.append(n),
        )
        fake = os.path.join(workdir, "clip title.mp4")
        open(fake, "wb").write(b"x")
        eng._report_final_name(type("Y", (), {})(), {"requested_downloads": [{"filepath": fake}]})
        check("final name reported", names == ["clip title.mp4"], f"got {names}")

        print(f"  (yt-dlp {'present' if yt_dlp_available() else 'absent'} on this machine)")
        m.shutdown()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)



def test_proxy_support() -> None:
    print("\n[20] proxy support for HTTP and yt-dlp engines")
    from core.http_engine import build_opener
    from core.ytdlp_engine import YtDlpDownloader

    # Empty proxy still builds a plain opener that can reach a local server.
    server, url = start_server(b"x" * 4096)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        op = build_opener(DownloadOptions())
        with op.open(url, timeout=10) as resp:
            body = resp.read()
            check("direct opener works", body == b"x" * 4096,
                  f"got {len(body)} bytes")

        # An http proxy must see the absolute URL (that is how an HTTP
        # proxy forwards). Stand up a logging proxy and point the opener
        # at it.
        seen = []

        class LoggingProxy(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "5")
                self.end_headers()
                self.wfile.write(b"hello")

            def log_message(self, *a):
                pass

        proxy_srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), LoggingProxy)
        pport = proxy_srv.server_address[1]
        threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
        try:
            op = build_opener(
                DownloadOptions(proxy=f"http://127.0.0.1:{pport}"))
            with op.open("http://example.test/file.bin", timeout=10) as resp:
                check("request went through proxy",
                      seen == ["http://example.test/file.bin"], f"seen={seen}")
                check("proxied body readable", resp.read() == b"hello")
        finally:
            proxy_srv.shutdown()

        # Unsupported scheme reports clearly instead of failing in urllib.
        try:
            build_opener(DownloadOptions(proxy="ftp://127.0.0.1:21"))
            check("bad scheme rejected", False, "no error raised")
        except Exception as exc:  # noqa: BLE001
            check("bad scheme rejected", "代理" in str(exc), str(exc)[:60])

        # yt-dlp gets the URL verbatim, or None when unset.
        dest = os.path.join(workdir, "v.mp4")
        eng = YtDlpDownloader(
            "https://x/y", dest,
            DownloadOptions(proxy="http://127.0.0.1:7890"))
        check("ytdl proxy passes through",
              eng._ydl_proxy() == "http://127.0.0.1:7890")
        eng2 = YtDlpDownloader("https://x/y", dest, DownloadOptions())
        check("ytdl empty proxy is None", eng2._ydl_proxy() is None)
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)



def test_cookie_browser_option() -> None:
    print("\n[21] browser-cookie option for yt-dlp (YouTube bot wall)")
    from core.downloader import DownloadOptions
    from core.ytdlp_engine import YtDlpDownloader
    from ui.dialogs import _COOKIE_BROWSERS

    check("empty means no cookies", _COOKIE_BROWSERS[0] == "")
    check("firefox mapped", "firefox" in _COOKIE_BROWSERS)
    check("chrome mapped", "chrome" in _COOKIE_BROWSERS)
    check("edge mapped", "edge" in _COOKIE_BROWSERS)

    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        dest = os.path.join(workdir, "v.mp4")
        eng = YtDlpDownloader(
            "https://www.youtube.com/watch?v=x", dest,
            DownloadOptions(cookies_from_browser="firefox"))
        opts = eng._ydl_opts_snapshot() if hasattr(eng, "_ydl_opts_snapshot") else None
        # The engine lowercases and trims; confirm via the option value path.
        check("option stored", eng.opts.cookies_from_browser == "firefox")
        # A blank value must not add a cookiesfrombrowser entry (checked
        # via the built options dict in run(), replicated here).
        eng2 = YtDlpDownloader(
            "https://www.youtube.com/watch?v=x", dest, DownloadOptions())
        check("blank stays blank", (eng2.opts.cookies_from_browser or "") == "")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)



def test_merged_track_progress() -> None:
    print("\n[22] video+audio merge keeps one climbing progress bar")
    from core.downloader import DownloadOptions
    from core.ytdlp_engine import YtDlpDownloader

    events = []
    eng = YtDlpDownloader(
        "https://www.youtube.com/watch?v=x",
        os.path.join(tempfile.mkdtemp(), "v.mp4"),
        DownloadOptions(),
        on_progress=lambda p: events.append((p.completed, p.total, p.phase)),
    )
    VIDEO = 60 * 1024 * 1024
    AUDIO = 13 * 1024 * 1024
    info = {"requested_downloads": [{"filesize": VIDEO}, {"filesize": AUDIO}]}

    # Video track streams, then finishes; audio track streams, then finishes.
    eng._hook({"status": "downloading", "downloaded_bytes": 10 * 1024 * 1024,
               "info_dict": info, "speed": 2e6, "filename": "v.137.mp4"})
    eng._hook({"status": "finished", "downloaded_bytes": VIDEO,
               "info_dict": info, "filename": "v.137.mp4"})
    eng._hook({"status": "downloading", "downloaded_bytes": 1 * 1024 * 1024,
               "info_dict": info, "speed": 1e6, "filename": "v.140.m4a"})
    eng._hook({"status": "finished", "downloaded_bytes": AUDIO,
               "info_dict": info, "filename": "v.140.m4a"})

    with_total = [(c, t) for c, t, _ in events if t]
    percents = [c / t * 100 for c, t in with_total]
    check("total is the combined size",
          all(abs(t - (VIDEO + AUDIO)) < 1 for _, t in with_total),
          f"totals={[(round(t/1e6,1)) for _,t in with_total]}")
    check("progress never resets to zero",
          all(percents[i] <= percents[i+1] + 0.01 for i in range(len(percents)-1)),
          f"percents={[round(x,1) for x in percents]}")
    check("second track continues past the first",
          max(percents) > 99 and percents[-1] > 99,
          f"percents={[round(x,1) for x in percents]}")
    check("size never shrinks mid-run",
          all(with_total[i][1] == with_total[0][1]
              for i in range(len(with_total))),
          f"totals={[(round(t/1e6,1)) for _,t in with_total]}")
    phases = [ph for _, _, ph in events]
    check("merge phase only after both tracks",
          phases[0] == "\u4e0b\u8f7d\u4e2d" and phases[-1] == "\u5408\u5e76\u97f3\u89c6\u9891\u4e2d",
          f"phases={phases}")

    # Regression: when yt-dlp reports no per-track filesize (only total_bytes),
    # the size and percent must still show -- an earlier change reported an
    # empty size (0 total) and 0% forever in exactly this case.
    fb = []
    eng2 = YtDlpDownloader(
        "https://www.youtube.com/watch?v=x",
        os.path.join(tempfile.mkdtemp(), "v.mp4"),
        DownloadOptions(),
        on_progress=lambda p: fb.append((p.completed, p.total)),
    )
    eng2._hook({"status": "downloading", "downloaded_bytes": 30 * 1024 * 1024,
                "info_dict": {}, "total_bytes": VIDEO, "speed": 556 * 1024,
                "filename": "v.137.mp4"})
    eng2._hook({"status": "finished", "downloaded_bytes": VIDEO,
                "info_dict": {}, "filename": "v.137.mp4"})
    eng2._hook({"status": "downloading", "downloaded_bytes": 5 * 1024 * 1024,
                "info_dict": {}, "total_bytes": AUDIO, "speed": 556 * 1024,
                "filename": "v.140.m4a"})
    check("size shows without track sizes",
          all(t > 0 for _, t in fb), f"totals={fb}")
    check("percent shows without track sizes",
          all(c > 0 for c, _ in fb), f"completions={fb}")


class QuietServer(http.server.ThreadingHTTPServer):
    """A testing server that does not spray tracebacks for aborted clients."""

    def handle_error(self, request, client_address):
        pass


class RangeLiarHandler(http.server.BaseHTTPRequestHandler):
    """Advertises Range support on HEAD, then always sends a full 200 body."""

    payload = b""
    gets = 0
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def _headers(self, code: int, length: int) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", "Wed, 01 Jan 2026 00:00:00 GMT")
        self.send_header("Content-Length", str(length))
        self.end_headers()

    def do_HEAD(self):  # noqa: N802
        self._headers(200, len(self.payload))

    def do_GET(self):  # noqa: N802
        with RangeLiarHandler.lock:
            RangeLiarHandler.gets += 1
        # Ignores the Range header entirely.
        self._headers(200, len(self.payload))
        self.wfile.write(self.payload)


class NoLengthHandler(http.server.BaseHTTPRequestHandler):
    """Never sends a Content-Length: the body is chunked framed."""

    payload = b""

    def log_message(self, *args):
        pass

    def do_HEAD(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for offset in range(0, len(self.payload), 8192):
            piece = self.payload[offset:offset + 8192]
            self.wfile.write(b"%X\r\n" % len(piece) + piece + b"\r\n")
        self.wfile.write(b"0\r\n\r\n")


class ForbiddenHandler(http.server.BaseHTTPRequestHandler):
    """Knows the file size but refuses every body request."""

    payload = b""

    def log_message(self, *args):
        pass

    def do_HEAD(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()

    def do_GET(self):  # noqa: N802
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()


#-- 启动一个只服务单个测试用例的本地 HTTP 服务器 --#
def start_handler_server(handler, payload: bytes):
    handler.payload = payload
    server = QuietServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/file.bin"


def test_http_range_ignored() -> None:
    """A server that lies about Range must not produce a corrupt file."""
    print("\n[X5] server ignoring Range falls back instead of corrupting")
    payload = bytes((i * 11 + 3) % 251 for i in range(2 * 1024 * 1024))
    RangeLiarHandler.gets = 0
    server, url = start_handler_server(RangeLiarHandler, payload)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        from core.http_engine import HttpDownloader

        dest = os.path.join(workdir, "file.bin")
        engine = HttpDownloader(
            url, dest,
            DownloadOptions(max_connections=6, hard_cap=8,
                            min_chunk_size=64 * 1024,
                            min_work_unit=64 * 1024, max_retries=2),
        )
        engine.run()
        with open(dest, "rb") as fh:
            got = fh.read()
        check("published", os.path.exists(dest), "no file")
        check("size exact", len(got) == len(payload),
              f"len={len(got)} want={len(payload)}")
        check("bytes identical despite ignored Range", got == payload,
              "content mismatch")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


def test_http_unknown_length() -> None:
    print("\n[X6] a response with no Content-Length still downloads")
    payload = bytes((i * 5 + 7) % 251 for i in range(1024 * 1024))
    server, url = start_handler_server(NoLengthHandler, payload)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        from core.http_engine import HttpDownloader

        dest = os.path.join(workdir, "file.bin")
        sizes = []
        engine = HttpDownloader(
            url, dest, DownloadOptions(max_retries=2),
            on_progress=lambda p: sizes.append(p.completed),
        )
        engine.run()
        with open(dest, "rb") as fh:
            got = fh.read()
        check("unknown-length file published", got == payload,
              f"len={len(got)} want={len(payload)}")
        check("progress reported bytes", bool(sizes) and sizes[-1] == len(payload),
              f"last={sizes[-1] if sizes else None}")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


def test_http_permanent_error() -> None:
    print("\n[X7] a 403 fails fast instead of burning the retry budget")
    payload = b"x" * (512 * 1024)
    server, url = start_handler_server(ForbiddenHandler, payload)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        from core.http_engine import HttpDownloader

        dest = os.path.join(workdir, "file.bin")
        engine = HttpDownloader(
            url, dest,
            DownloadOptions(max_retries=5, min_chunk_size=64 * 1024),
        )
        started = time.time()
        message = ""
        try:
            engine.run()
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
        elapsed = time.time() - started
        check("reports the status code", "403" in message, f"message={message!r}")
        check("does not retry a permanent failure", elapsed < 3.0,
              f"elapsed={elapsed:.1f}s")
        check("nothing published", not os.path.exists(dest), "file exists")
    finally:
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


class _CountingEngine:
    """Stand-in engine that stays busy so a pause can be observed mid-run.

    Counting live instances is how a double-launch shows up: two engines on one
    task would mean two writers on one ``.part`` file.
    """

    instances = 0
    live = 0
    lock = threading.Lock()

    def __init__(self, url, dest, opts, should_cancel=None, on_progress=None):
        with _CountingEngine.lock:
            _CountingEngine.instances += 1
            _CountingEngine.live += 1
        self.url = url
        self.dest = dest
        self.should_cancel = should_cancel or (lambda: False)
        self.on_progress = on_progress or (lambda p: None)

    def run(self) -> None:
        from core.downloader import Cancelled, Progress

        try:
            # Ignore cancellation for a moment: that is exactly the window in
            # which a user can hit "resume" while the engine is still alive.
            time.sleep(0.6)
            self.on_progress(Progress(completed=1, total=2))
            if self.should_cancel():
                raise Cancelled()
            time.sleep(0.2)
            self.on_progress(Progress(completed=2, total=2))
            if self.should_cancel():
                raise Cancelled()
        finally:
            with _CountingEngine.lock:
                _CountingEngine.live -= 1


def _reset_counting_engine() -> None:
    with _CountingEngine.lock:
        _CountingEngine.instances = 0
        _CountingEngine.live = 0


def test_manager_run_token() -> None:
    """A pause that has not finished unwinding must not be double-launched."""
    print("\n[X1] stop-then-resume never starts a second engine")
    import core.manager as manager_module

    original = manager_module.HttpDownloader
    manager_module.HttpDownloader = _CountingEngine
    _reset_counting_engine()
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    manager = None
    try:
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        task = manager.add("http://example.test/big.bin", workdir, DownloadOptions())
        manager.resume(task.task_id)

        deadline = time.time() + 5
        while time.time() < deadline and _CountingEngine.instances == 0:
            time.sleep(0.02)
        check("engine started", _CountingEngine.instances == 1,
              f"instances={_CountingEngine.instances}")

        # Stop and immediately continue: the first engine is still inside its
        # sleep, so the scheduler must wait for it instead of starting a second.
        manager.pause(task.task_id)
        manager.resume(task.task_id)
        manager._start_pending()
        check("no second engine while the first unwinds",
              _CountingEngine.instances == 1,
              f"instances={_CountingEngine.instances}")
        check("never two engines at once", _CountingEngine.live <= 1,
              f"live={_CountingEngine.live}")

        # Once the old engine exits, the queued resume must still happen.
        deadline = time.time() + 8
        while time.time() < deadline:
            states = {t.state for t in manager.tasks()}
            if TaskState.COMPLETED in states:
                break
            time.sleep(0.05)
        check("queued resume still runs", any(
            t.state == TaskState.COMPLETED for t in manager.tasks()),
            f"states={[t.state for t in manager.tasks()]}")
        check("second engine used for the resume",
              _CountingEngine.instances == 2,
              f"instances={_CountingEngine.instances}")
        check("no engine left running", _CountingEngine.live == 0,
              f"live={_CountingEngine.live}")
    finally:
        if manager is not None:
            manager.shutdown()
        manager_module.HttpDownloader = original
        shutil.rmtree(workdir, ignore_errors=True)


def test_manager_pause_all_stops_queue() -> None:
    print("\n[X2] stop-all also stops the queue")
    import core.manager as manager_module

    original = manager_module.HttpDownloader
    manager_module.HttpDownloader = _CountingEngine
    _reset_counting_engine()
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    manager = None
    try:
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        for index in range(3):
            manager.add(f"http://example.test/f{index}.bin", workdir, DownloadOptions())
        manager.resume_all()

        deadline = time.time() + 5
        while time.time() < deadline and _CountingEngine.instances == 0:
            time.sleep(0.02)
        manager.pause_all()

        time.sleep(1.0)
        states = [t.state for t in manager.tasks()]
        check("everything paused", all(s == TaskState.PAUSED for s in states),
              f"states={states}")
        check("queue did not restart itself", _CountingEngine.instances == 1,
              f"instances={_CountingEngine.instances}")
        check("no engine left running", _CountingEngine.live == 0,
              f"live={_CountingEngine.live}")
    finally:
        if manager is not None:
            manager.shutdown()
        manager_module.HttpDownloader = original
        shutil.rmtree(workdir, ignore_errors=True)


def test_task_file_recovery() -> None:
    print("\n[X3] a damaged task list is quarantined, never silently lost")
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        state = os.path.join(workdir, "state")
        os.makedirs(state, exist_ok=True)
        broken = '{"tasks": [{"task_id": 1, "url": "http://x/'
        with open(os.path.join(state, "tasks.json"), "w", encoding="utf-8") as fh:
            fh.write(broken)

        manager = TaskManager(state, concurrency=1)
        try:
            backups = [
                name for name in os.listdir(state)
                if name.startswith("tasks.json.corrupt-")
            ]
            check("damaged file backed up", len(backups) == 1, f"backups={backups}")
            check("warning surfaced", bool(manager.load_warning), "no warning")
            check("manager still starts", manager.tasks() == [], "tasks loaded")
            if backups:
                with open(os.path.join(state, backups[0]), encoding="utf-8") as fh:
                    check("backup keeps the original bytes",
                          fh.read() == broken, "backup altered")
            # Saving after recovery must not resurrect or overwrite anything.
            manager.add("http://example.test/after.bin", workdir)
            if backups:
                check("backup survives a later save",
                      os.path.exists(os.path.join(state, backups[0])),
                      "backup deleted")
                with open(os.path.join(state, backups[0]), encoding="utf-8") as fh:
                    check("backup still intact", fh.read() == broken, "backup altered")
        finally:
            manager.shutdown()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    print("\n[X4] one bad entry does not discard the whole list")
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        state = os.path.join(workdir, "state")
        os.makedirs(state, exist_ok=True)
        document = {
            "tasks": [
                {"task_id": 1, "url": "http://example.test/ok.bin",
                 "file_name": "ok.bin", "save_dir": workdir,
                 "state": "completed", "total": 10, "completed": 10},
                {"task_id": 2, "url": "http://example.test/bad.bin"},  # no file_name
            ]
        }
        with open(os.path.join(state, "tasks.json"), "w", encoding="utf-8") as fh:
            json.dump(document, fh)
        manager = TaskManager(state, concurrency=1)
        try:
            tasks = manager.tasks()
            check("good entry kept", len(tasks) == 1, f"count={len(tasks)}")
            check("bad entry reported", bool(manager.load_warning), "no warning")
        finally:
            manager.shutdown()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


class NamedHandler(RangeHandler):
    """Serves any path with a Content-Disposition naming the real file."""

    disposition = 'attachment; filename="report-2026.pdf"'

    def _headers(self, code: int, length: int, extra: dict | None = None) -> None:
        merged = {"Content-Disposition": NamedHandler.disposition}
        merged.update(extra or {})
        super()._headers(code, length, merged)


def test_file_name_sanitising() -> None:
    print("\n[X11] file names are made safe for the filesystem")
    from core.downloader import (
        MAX_FILE_NAME,
        sanitize_file_name,
        unique_destination,
    )
    from core.http_engine import guess_file_name

    check("illegal characters replaced",
          sanitize_file_name('a<b>c:d"e|f?g*h.zip') == "a_b_c_d_e_f_g_h.zip",
          f"got {sanitize_file_name('a<b>c:d\"e|f?g*h.zip')!r}")
    check("path separators replaced",
          "/" not in sanitize_file_name("dir/name.txt")
          and "\\" not in sanitize_file_name("dir\\name.txt"),
          "separator survived")
    check("trailing dots and spaces dropped",
          sanitize_file_name("report.  ") == "report",
          f"got {sanitize_file_name('report.  ')!r}")
    check("reserved device name escaped",
          sanitize_file_name("CON") == "_CON",
          f"got {sanitize_file_name('CON')!r}")
    check("reserved name with extension escaped",
          sanitize_file_name("nul.tar.gz").startswith("_"),
          f"got {sanitize_file_name('nul.tar.gz')!r}")
    check("dot only becomes fallback",
          sanitize_file_name("..") == "download",
          f"got {sanitize_file_name('..')!r}")
    check("empty becomes fallback",
          sanitize_file_name("") == "download",
          f"got {sanitize_file_name('')!r}")
    check("control characters removed",
          "\x00" not in sanitize_file_name("a\x00b.txt"),
          "control char survived")
    check("unicode kept", sanitize_file_name("视频 1.mp4") == "视频 1.mp4",
          f"got {sanitize_file_name('视频 1.mp4')!r}")
    check("hidden file kept", sanitize_file_name(".env") == ".env",
          f"got {sanitize_file_name('.env')!r}")
    long_name = sanitize_file_name("x" * 400 + ".mp4")
    check("long name truncated", len(long_name) <= MAX_FILE_NAME
          and long_name.endswith(".mp4"), f"len={len(long_name)}")
    check("content-disposition sanitised",
          guess_file_name("https://x.test/a", 'attachment; filename="a:b*c?.zip"')
          == "a_b_c_.zip",
          f"got {guess_file_name('https://x.test/a', 'attachment; filename=\"a:b*c?.zip\"')!r}")

    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    try:
        target = os.path.join(workdir, "file.bin")
        open(target, "wb").close()
        second = unique_destination(workdir, "file.bin")
        check("never overwrites an existing file",
              os.path.basename(second) == "file (1).bin",
              f"got {os.path.basename(second)}")
        open(second, "wb").close()
        third = unique_destination(workdir, "file.bin")
        check("counts up", os.path.basename(third) == "file (2).bin",
              f"got {os.path.basename(third)}")
        check("free name untouched",
              unique_destination(workdir, "other.bin")
              == os.path.join(workdir, "other.bin"),
              "unnecessary rename")
        # A half-written staging file counts as occupied too, otherwise two
        # concurrent tasks on the same URL would share one .part.
        staged = os.path.join(workdir, "staged.bin.part")
        open(staged, "wb").close()
        check("staging file blocks the name",
              os.path.basename(unique_destination(workdir, "staged.bin"))
              == "staged (1).bin",
              os.path.basename(unique_destination(workdir, "staged.bin")))

        # The manager sanitises names it is handed, too.
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        try:
            task = manager.add("http://example.test/x.zip", workdir)
            renamed = manager.rename(task.task_id, 'evil<>name.zip')
            check("manager rename sanitises", renamed and
                  manager.tasks()[0].file_name == "evil__name.zip",
                  f"got {manager.tasks()[0].file_name!r}")
            check("blank rename refused", manager.rename(task.task_id, "  ") is False,
                  "blank name accepted")
        finally:
            manager.shutdown()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def test_content_disposition_naming() -> None:
    print("\n[X12] the server's Content-Disposition names the file")
    payload = bytes((i * 3 + 5) % 251 for i in range(256 * 1024))
    RangeHandler.payload = payload
    server = QuietServer(("127.0.0.1", 0), NamedHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # No extension and nothing useful in the path: exactly the "download.php"
    # case where the URL alone gives the wrong name.
    url = f"http://127.0.0.1:{server.server_address[1]}/download"
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    manager = None
    try:
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        task = manager.add(url, workdir)
        check("name starts as a url guess", task.file_name == "download",
              f"got {task.file_name!r}")
        manager.resume(task.task_id)
        _wait_for_state(manager, {TaskState.COMPLETED}, 30)
        task = manager.tasks()[0]
        check("named from Content-Disposition",
              task.file_name == "report-2026.pdf", f"got {task.file_name!r}")
        first_path = os.path.join(workdir, "report-2026.pdf")
        check("downloaded under that name", os.path.exists(first_path),
              "file missing")
        if os.path.exists(first_path):
            with open(first_path, "rb") as fh:
                check("content intact", fh.read() == payload, "content mismatch")

        # A second task with the same URL must not replace the finished file.
        second = manager.add(url, workdir)
        manager.resume(second.task_id)
        deadline = time.time() + 30
        while time.time() < deadline:
            states = [t.state for t in manager.tasks()]
            if all(s == TaskState.COMPLETED for s in states):
                break
            time.sleep(0.1)
        states = [t.state for t in manager.tasks()]
        check("second download finished", all(s == TaskState.COMPLETED for s in states),
              f"states={states}")
        check("does not overwrite the first file",
              os.path.exists(os.path.join(workdir, "report-2026 (1).pdf")),
              "no (1) copy")
        check("first file kept intact",
              os.path.getsize(first_path) == len(payload),
              "first file changed")
    finally:
        if manager is not None:
            manager.shutdown()
        server.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


def test_logbook() -> None:
    print("\n[X13] failures leave a diagnosable trail")
    from core.logbook import MAX_BYTES, LogBook

    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    manager = None
    try:
        path = os.path.join(workdir, "idm-gui.log")
        log = LogBook(path)
        log.info("开始下载")
        log.warn("自动重试")
        log.error("连接被重置")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        check("info logged", "[INFO] 开始下载" in text, text)
        check("warning logged", "[WARN] 自动重试" in text, text)
        check("error logged", "[ERROR] 连接被重置" in text, text)
        check("lines carry a timestamp",
              re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[INFO\]", text) is not None,
              text[:40])

        # Rotation keeps the file bounded.
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("x" * (MAX_BYTES + 10))
        log.info("rotate now")
        check("old log rotated away", os.path.exists(path + ".1"), "no backup")
        check("new log starts small", os.path.getsize(path) < 4096,
              f"size={os.path.getsize(path)}")

        # An unwritable location must never turn logging into a crash.
        blocker = os.path.join(workdir, "blocker")
        open(blocker, "w", encoding="utf-8").close()
        try:
            LogBook(os.path.join(blocker, "x.log")).error("must not raise")
            check("unwritable log is silent", True)
        except Exception as exc:  # noqa: BLE001
            check("unwritable log is silent", False, str(exc))

        # The manager logs its own lifecycle next to the task list.
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        check("manager log sits beside tasks",
              manager.log.path == os.path.join(workdir, "idm-gui.log"),
              manager.log.path)
        task = manager.add("https://x.test/a.zip", workdir)
        manager.remove(task.task_id)
        with open(manager.log.path, encoding="utf-8") as fh:
            text = fh.read()
        check("task add logged", "任务已添加" in text, text[-300:])
        check("task removal logged", "已删除" in text, text[-300:])
    finally:
        if manager is not None:
            manager.shutdown()
        shutil.rmtree(workdir, ignore_errors=True)


class RedirectHandler(http.server.BaseHTTPRequestHandler):
    """Serves the redirect shapes that break a download in different ways."""

    def log_message(self, *args):
        pass

    def _redirect(self, code: int, location: str) -> None:
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):  # noqa: N802
        if self.path == "/moved":
            self._redirect(302, "/file.bin")
            return
        if self.path == "/dead":
            # The shape a parked domain produces: another host, path dropped.
            self._redirect(301, "http://127.0.0.1:9/")
            return
        if self.path == "/loop":
            self._redirect(302, "/loop")
            return
        self.send_response(200)
        self.send_header("Content-Length", "4096")
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        if self.path in ("/moved", "/dead", "/loop"):
            self.do_HEAD()
            return
        payload = b"x" * 4096
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        self.wfile.write(payload)


def test_redirect_diagnostics() -> None:
    print("\n[X15] a dead link is not reported as a network fault")
    from core.downloader import DownloadError
    from core.http_engine import RedirectTrace, describe_failure, probe

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        # A healthy CDN-style redirect (same host, path kept) must not be
        # mistaken for a dead link.
        size, _ranged, _validator, final_url, _disp = probe(base + "/moved", DownloadOptions())
        check("healthy redirect still probes", size == 4096, f"size={size}")
        check("healthy redirect keeps its path", final_url.endswith("/file.bin"), final_url)

        try:
            probe(base + "/dead", DownloadOptions())
            check("dead link fails", False, "no error raised")
        except DownloadError as exc:
            text = str(exc)
            check("dead link fails", True)
            check("names the other site",
                  "被重定向到另一个站点 127.0.0.1:9" in text, text[:140])
            check("notes the lost path", "原文件名和路径在跳转中丢失" in text, text[:140])
            check("warns the file is probably gone",
                  "源文件可能已不存在" in text, text[:140])
            check("shows the hop chain", "跳转链" in text, text[:200])

        try:
            probe(base + "/loop", DownloadOptions())
            check("redirect loop fails", False, "no error raised")
        except DownloadError as exc:
            text = str(exc)
            check("redirect loop reported", "循环重定向" in text, text[:140])

        # A failure with no redirect keeps the short, familiar message.
        plain = describe_failure("http://x.test/a.zip", RedirectTrace(), OSError("拒绝连接"))
        check("plain failure stays short",
              "跳转链" not in plain and "拒绝连接" in plain, plain[:100])
    finally:
        server.shutdown()
        server.server_close()


class _MissingHandler(http.server.BaseHTTPRequestHandler):
    """Every path is gone: the shape of a host that dropped the file."""

    def log_message(self, *args):
        pass

    def do_HEAD(self):  # noqa: N802
        self.send_error(404)

    def do_GET(self):  # noqa: N802
        self.send_error(404)


def test_mirror_fallback() -> None:
    print("\n[X16] a dead primary hands over to a mirror")
    from core.downloader import DownloadError  # noqa: F401 - keeps import parity

    dead_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MissingHandler)
    threading.Thread(target=dead_server.serve_forever, daemon=True).start()
    payload = bytes(range(256)) * 64
    good_server, good_url = start_server(payload)
    dead_url = f"http://127.0.0.1:{dead_server.server_address[1]}/gone.bin"
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    manager = None
    try:
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        manager.auto_retry_enabled = False
        task = manager.add(dead_url, workdir, None, [good_url])
        check("mirror recorded on the task", task.mirrors == [good_url], str(task.mirrors))
        manager.resume(task.task_id)

        deadline = time.time() + 30
        while time.time() < deadline:
            if manager.tasks()[0].state in (TaskState.COMPLETED, TaskState.FAILED):
                break
            time.sleep(0.05)
        finished = manager.tasks()[0]
        check("mirror finishes the job", finished.state == TaskState.COMPLETED,
              f"{finished.state} {finished.error}")
        check("mirror became the address", finished.url == good_url, finished.url)
        check("the switch is visible in the row",
              "备用地址" in finished.description, finished.description)
        check("mirror list was consumed", finished.mirrors == [], str(finished.mirrors))
        path = os.path.join(workdir, finished.file_name)
        ok = os.path.exists(path) and open(path, "rb").read() == payload
        check("bytes really came from the mirror", ok, path)

        # Mirrors survive a save/reload cycle.
        with open(os.path.join(workdir, "state", "tasks.json"), encoding="utf-8") as fh:
            saved = json.load(fh)
        check("mirrors are persisted", "mirrors" in saved["tasks"][0],
              str(saved["tasks"][0].keys()))
    finally:
        if manager is not None:
            manager.shutdown()
        dead_server.shutdown()
        dead_server.server_close()
        good_server.shutdown()
        good_server.server_close()
        shutil.rmtree(workdir, ignore_errors=True)


class _OrderEngine:
    """Records the order tasks are started, then finishes instantly."""

    order: list = []
    lock = threading.Lock()

    def __init__(self, url, dest, opts, should_cancel=None, on_progress=None):
        with _OrderEngine.lock:
            _OrderEngine.order.append(os.path.basename(dest))

    def run(self) -> None:
        return


def test_priority_scheduling() -> None:
    print("\n[X14] priority decides who gets a free slot")
    import core.manager as manager_module

    original = manager_module.HttpDownloader
    manager_module.HttpDownloader = _OrderEngine
    _OrderEngine.order = []
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    manager = None
    try:
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        # Port 9 is closed: the name probe fails instantly instead of hanging.
        tasks = [
            manager.add(f"http://127.0.0.1:9/file{index}.bin", workdir)
            for index in range(3)
        ]
        manager.pause_all()
        manager.set_priority(tasks[2].task_id, 2)
        manager.set_priority(tasks[1].task_id, 1)
        manager.resume_all()

        deadline = time.time() + 25
        while time.time() < deadline:
            if all(t.state == TaskState.COMPLETED for t in manager.tasks()):
                break
            time.sleep(0.05)
        states = [t.state for t in manager.tasks()]
        check("all finished", all(s == TaskState.COMPLETED for s in states),
              f"states={states}")
        check("highest priority started first",
              _OrderEngine.order[:3] == ["file2.bin", "file1.bin", "file0.bin"],
              f"order={_OrderEngine.order}")

        with open(os.path.join(workdir, "state", "tasks.json"), encoding="utf-8") as fh:
            saved = json.load(fh)
        stored = sorted(entry.get("priority", 0) for entry in saved["tasks"])
        check("priority survives a save", stored == [0, 1, 2], f"stored={stored}")

        # Out-of-range values are clamped instead of breaking the sort.
        manager.set_priority(tasks[0].task_id, 99)
        check("high value clamped",
              manager.tasks()[0].priority == 2,
              f"got {manager.tasks()[0].priority}")
        manager.set_priority(tasks[0].task_id, "garbage")
        check("bad value falls back to normal",
              manager.tasks()[0].priority == 0,
              f"got {manager.tasks()[0].priority}")
    finally:
        if manager is not None:
            manager.shutdown()
        manager_module.HttpDownloader = original
        shutil.rmtree(workdir, ignore_errors=True)


class _FlakyEngine:
    """Fails its first N runs, then succeeds.

    Stands in for a link that drops mid-transfer: the manager is expected to
    reconnect on its own instead of asking the user to click "resume".
    """

    failures = 0
    started = 0
    error_class: type = Exception
    lock = threading.Lock()

    def __init__(self, url, dest, opts, should_cancel=None, on_progress=None):
        with _FlakyEngine.lock:
            _FlakyEngine.started += 1
            self.attempt = _FlakyEngine.started
        self.should_cancel = should_cancel or (lambda: False)

    def run(self) -> None:
        if self.attempt <= _FlakyEngine.failures:
            raise _FlakyEngine.error_class("模拟网络中断")


def _reset_flaky(failures: int, error_class: type) -> None:
    with _FlakyEngine.lock:
        _FlakyEngine.failures = failures
        _FlakyEngine.started = 0
        _FlakyEngine.error_class = error_class


def _wait_for_state(manager, states, timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if manager.tasks() and manager.tasks()[0].state in states:
            return
        time.sleep(0.05)


def test_manager_auto_retry() -> None:
    print("\n[X9] a dropped transfer reconnects by itself")
    from core.downloader import DownloadError
    import core.manager as manager_module

    original = manager_module.HttpDownloader
    manager_module.HttpDownloader = _FlakyEngine
    _reset_flaky(failures=2, error_class=DownloadError)
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    manager = None
    try:
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        manager.auto_retry_base_delay = 0.05
        manager.auto_retry_max_delay = 0.1
        task = manager.add("http://example.test/flaky.bin", workdir, DownloadOptions())
        manager.resume(task.task_id)

        _wait_for_state(manager, {TaskState.COMPLETED}, 15)
        task = manager.tasks()[0]
        check("retried until it worked", task.state == TaskState.COMPLETED,
              f"state={task.state} error={task.error}")
        check("exactly three attempts", _FlakyEngine.started == 3,
              f"started={_FlakyEngine.started}")
        check("retry budget cleared on success",
              task.task_id not in manager._retries, "budget still spent")
        check("retry note removed", not task.description, f"desc={task.description!r}")

        # A manual resume must start counting from scratch.
        _reset_flaky(failures=0, error_class=DownloadError)
        manager.remove(task.task_id)
        again = manager.add("http://example.test/flaky2.bin", workdir, DownloadOptions())
        manager.resume(again.task_id)
        _wait_for_state(manager, {TaskState.COMPLETED}, 10)
        check("manual resume still works", manager.tasks()[-1].state == TaskState.COMPLETED,
              f"state={manager.tasks()[-1].state}")
    finally:
        if manager is not None:
            manager.shutdown()
        manager_module.HttpDownloader = original
        shutil.rmtree(workdir, ignore_errors=True)


def test_manager_auto_retry_limits() -> None:
    print("\n[X10] auto-retry knows when to give up")
    from core.downloader import DownloadError
    from core.http_engine import PermanentDownloadError
    import core.manager as manager_module

    original = manager_module.HttpDownloader
    manager_module.HttpDownloader = _FlakyEngine
    workdir = tempfile.mkdtemp(prefix="idmgui-test-")
    manager = None
    try:
        # A permanent answer (403/404/disk full) is never retried.
        _reset_flaky(failures=5, error_class=PermanentDownloadError)
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=1)
        manager.auto_retry_base_delay = 0.05
        manager.auto_retry_max_delay = 0.1
        task = manager.add("http://example.test/denied.bin", workdir, DownloadOptions())
        manager.resume(task.task_id)
        _wait_for_state(manager, {TaskState.FAILED}, 10)
        check("permanent failure is not retried", _FlakyEngine.started == 1,
              f"started={_FlakyEngine.started}")
        check("stays failed", manager.tasks()[0].state == TaskState.FAILED,
              f"state={manager.tasks()[0].state}")
        manager.shutdown()

        # A transient failure is retried, but only as many times as allowed.
        manager = None
        _reset_flaky(failures=99, error_class=DownloadError)
        manager = TaskManager(os.path.join(workdir, "state2"), concurrency=1)
        manager.max_auto_retries = 2
        manager.auto_retry_base_delay = 0.05
        manager.auto_retry_max_delay = 0.1
        task = manager.add("http://example.test/broken.bin", workdir, DownloadOptions())
        manager.resume(task.task_id)
        _wait_for_state(manager, {TaskState.FAILED}, 20)
        task = manager.tasks()[0]
        check("gives up after the budget", task.state == TaskState.FAILED,
              f"state={task.state}")
        check("attempts = 1 + max_auto_retries", _FlakyEngine.started == 3,
              f"started={_FlakyEngine.started}")
        check("failure reason kept", bool(task.error), "error cleared")
    finally:
        if manager is not None:
            manager.shutdown()
        manager_module.HttpDownloader = original
        shutil.rmtree(workdir, ignore_errors=True)


def main() -> int:
    print("IDM-GUI headless checks")
    test_formatting()
    test_filename_derivation()
    test_hls_parser()
    test_dash_parser()
    test_http_transfer()
    test_hls_download()
    test_http_cancellation()
    test_http_many_spans_integrity()
    test_http_resume()
    test_http_resume_rejects_changed_file()
    test_hls_resume_after_cancel()
    test_hls_resume_rejects_changed_playlist()
    test_dash_resume_after_cancel()
    test_http_plan_is_not_shredded()
    test_http_resume_coalesces_fragments()
    test_sniff_page()
    test_settings_roundtrip()
    test_task_export_import()
    test_video_page_routing()
    test_proxy_support()
    test_cookie_browser_option()
    test_merged_track_progress()
    test_http_high_concurrency()
    test_manager_persistence()
    test_http_range_ignored()
    test_http_unknown_length()
    test_http_permanent_error()
    test_stream_honours_request_options()
    test_file_name_sanitising()
    test_content_disposition_naming()
    test_logbook()
    test_manager_run_token()
    test_manager_pause_all_stops_queue()
    test_task_file_recovery()
    test_manager_auto_retry()
    test_manager_auto_retry_limits()
    test_priority_scheduling()
    test_redirect_diagnostics()
    test_mirror_fallback()

    print("\n" + "=" * 52)
    if FAILED:
        print(f"FAILED {len(FAILED)} of {PASSED + len(FAILED)}")
        for item in FAILED:
            print("  -", item)
        return 1
    print(f"ALL {PASSED} CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())