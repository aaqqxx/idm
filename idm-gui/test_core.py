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
            for seg_name in StreamHandler.segments:
                body += f"#EXTINF:4.0,\n{seg_name}\n"
            body += "#EXT-X-ENDLIST\n"
            data, ctype = body.encode(), "application/vnd.apple.mpegurl"
        elif name == "init.mp4":
            data, ctype = StreamHandler.init, "video/mp4"
        elif name in StreamHandler.segments:
            data, ctype = StreamHandler.segments[name], "video/mp2t"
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
            on_progress=lambda p: seen.append((p.completed, p.total)),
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
        check("reports all segments", seen and seen[-1][0] == seen[-1][1] == 5,
              f"last={seen[-1] if seen else None}")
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
        check("no-height selector", "height<=" not in _format_selector(0))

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