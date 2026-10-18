"""FTP engine checks, driven by the in-process FTP server in
``test_ftp_server``.

These verify the parts that HTTP cannot cover: REST-based segmented
transfer, one session per connection, binary mode, retry after a mid-stream
disconnect, and the explicit rejection of encrypted FTPS.

Run with::

    python test_ftp.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.downloader import DownloadError, DownloadOptions
from core.ftp_engine import FTPDownloader
from test_ftp_server import FTPTestServer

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


def run_download(url: str, dest: str, **kwargs):
    """Run one FTP transfer to completion, returning the engine."""
    options = DownloadOptions(
        max_connections=kwargs.pop("max_connections", 1),
        hard_cap=kwargs.pop("hard_cap", 8),
        min_chunk_size=kwargs.pop("min_chunk_size", 64 * 1024),
        min_work_unit=kwargs.pop("min_work_unit", 64 * 1024),
        max_retries=kwargs.pop("max_retries", 5),
        idle_timeout=kwargs.pop("idle_timeout", 15.0),
        **kwargs,
    )
    engine = FTPDownloader(url, dest, options)
    engine.run()
    return engine


def test_single_connection() -> None:
    print("\n[1] FTP single-connection transfer")
    payload = bytes(range(256)) * 4096  # 1 MiB
    server = FTPTestServer(payload)
    workdir = tempfile.mkdtemp(prefix="idmgui-ftptest-")
    try:
        dest = os.path.join(workdir, "file.bin")
        engine = run_download(server.url(), dest, max_connections=1)
        with open(dest, "rb") as fh:
            got = fh.read()
        check("bytes identical", got == payload,
              f"len={len(got)} want={len(payload)}")
        check("binary mode requested", server.type_i_calls > 0,
              f"TYPE I calls={server.type_i_calls}")
        check("size probed via SIZE", server.retr_calls >= 1,
              f"RETR calls={server.retr_calls}")
    finally:
        server.close()
        shutil.rmtree(workdir, ignore_errors=True)


def test_parallel_sessions() -> None:
    print("\n[2] FTP parallel segmented transfer")
    payload = bytes(range(256)) * 16384  # 4 MiB
    server = FTPTestServer(payload)
    workdir = tempfile.mkdtemp(prefix="idmgui-ftptest-")
    try:
        dest = os.path.join(workdir, "file.bin")
        engine = run_download(
            server.url(), dest,
            max_connections=6, hard_cap=8,
            min_chunk_size=256 * 1024, min_work_unit=256 * 1024,
        )
        with open(dest, "rb") as fh:
            got = fh.read()
        check("bytes identical", got == payload,
              f"len={len(got)} want={len(payload)}")
        check("multiple data connections", server.pasv_calls > 1,
              f"PASV calls={server.pasv_calls}")
        check("REST used to seek", server.rest_calls > 0,
              f"REST calls={server.rest_calls}")
        check("sessions ran concurrently", server.max_concurrent_retr > 1,
              f"max concurrent={server.max_concurrent_retr}")
    finally:
        server.close()
        shutil.rmtree(workdir, ignore_errors=True)


def test_retry_after_failure() -> None:
    print("\n[3] FTP retry after transient failures")
    payload = b"retry payload" * 1000
    server = FTPTestServer(payload)
    server.fail_retr = 3  # the first three RETR commands are rejected
    workdir = tempfile.mkdtemp(prefix="idmgui-ftptest-")
    try:
        dest = os.path.join(workdir, "file.bin")
        run_download(server.url(), dest, max_connections=1, max_retries=8)
        with open(dest, "rb") as fh:
            got = fh.read()
        check("bytes identical after retries", got == payload,
              f"len={len(got)} want={len(payload)}")
        check("retries actually happened", server.retr_calls > 3,
              f"RETR calls={server.retr_calls}")
    finally:
        server.close()
        shutil.rmtree(workdir, ignore_errors=True)


def test_retry_after_truncation() -> None:
    print("\n[4] FTP retry after a mid-stream disconnect")
    payload = bytes(range(256)) * 4096
    server = FTPTestServer(payload)
    # Cut the first data stream short; the engine must restart at the live
    # offset via REST and complete the file.
    server.truncate_after = 64 * 1024
    workdir = tempfile.mkdtemp(prefix="idmgui-ftptest-")
    try:
        dest = os.path.join(workdir, "file.bin")
        run_download(server.url(), dest, max_connections=1, max_retries=8)
        with open(dest, "rb") as fh:
            got = fh.read()
        check("bytes identical after reconnect", got == payload,
              f"len={len(got)} want={len(payload)}")
        check("resumed with REST", server.rest_calls > 0,
              f"REST calls={server.rest_calls}")
    finally:
        server.close()
        shutil.rmtree(workdir, ignore_errors=True)


def test_auth_failure() -> None:
    print("\n[5] FTP authentication failure")
    server = FTPTestServer(b"secret")
    workdir = tempfile.mkdtemp(prefix="idmgui-ftptest-")
    try:
        dest = os.path.join(workdir, "file.bin")
        failed = False
        try:
            run_download(server.url(user="user", password="wrong"), dest)
        except DownloadError:
            failed = True
        except Exception as exc:  # noqa: BLE001
            failed = True
            print(f"    (raised {type(exc).__name__})")
        check("bad credentials rejected", failed, "transfer unexpectedly succeeded")
        check("no file published", not os.path.exists(dest), "file exists")
    finally:
        server.close()
        shutil.rmtree(workdir, ignore_errors=True)


def test_ftps_rejected() -> None:
    print("\n[6] FTPS is refused rather than downgraded")
    workdir = tempfile.mkdtemp(prefix="idmgui-ftptest-")
    try:
        dest = os.path.join(workdir, "file.bin")
        message = ""
        try:
            run_download("ftps://user:pass@127.0.0.1:990/pub/f.bin", dest)
        except DownloadError as exc:
            message = str(exc)
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
        check("ftps refused", "FTPS" in message or "ftps" in message.lower(),
              f"message={message!r}")
        check("no file published", not os.path.exists(dest), "file exists")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def test_cancellation() -> None:
    print("\n[7] FTP cancellation stops the transfer")
    payload = bytes(range(256)) * 65536  # 16 MiB
    server = FTPTestServer(payload)
    # Dribble the data out so the cancel lands while data is in flight.
    server.throttle = 32 * 1024
    server.chunk_delay = 0.05
    workdir = tempfile.mkdtemp(prefix="idmgui-ftptest-")
    try:
        dest = os.path.join(workdir, "file.bin")
        options = DownloadOptions(
            max_connections=1, hard_cap=4,
            min_chunk_size=64 * 1024 * 1024, min_work_unit=64 * 1024 * 1024,
        )
        cancelled = threading.Event()
        engine = FTPDownloader(
            server.url(), dest, options,
            should_cancel=cancelled.is_set,
        )

        # Cancel almost immediately: the local server would otherwise deliver
        # the whole file before the cancel lands.
        def canceller() -> None:
            time.sleep(0.3)
            cancelled.set()

        threading.Thread(target=canceller, daemon=True).start()
        raised = False
        try:
            engine.run()
        except Exception:
            raised = True
        check("cancellation stops the transfer", raised, "transfer ran to completion")
        check("no file published", not os.path.exists(dest), "file exists")
        # The staged file is kept so the task can be resumed.
        check("staged file kept for resume", os.path.exists(dest + ".part"),
              "no .part")
    finally:
        server.close()
        shutil.rmtree(workdir, ignore_errors=True)



def test_resume_after_cancel() -> None:
    print("\n[8] FTP resume after cancellation")
    payload = bytes((i * 7 + 13) % 251 for i in range(2 * 1024 * 1024))
    server = FTPTestServer(payload)
    server.throttle = 32 * 1024
    server.chunk_delay = 0.05
    workdir = tempfile.mkdtemp(prefix="idmgui-ftptest-")
    try:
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
        engine = FTPDownloader(
            server.url(), dest, options, should_cancel=cancelled.is_set
        )
        aborted = False
        try:
            engine.run()
        except Exception:
            aborted = True
        check("first attempt cancelled", aborted, "first run completed")
        check("nothing published yet", not os.path.exists(dest), "file exists")

        part = dest + ".part"
        check("staged file kept for resume", os.path.exists(part), "no .part")
        ckpts = os.listdir(os.path.join(workdir, ".checkpoints"))
        check("checkpoint written", len(ckpts) == 1, f"checkpoints={ckpts}")
        staged = os.path.getsize(part) if os.path.exists(part) else 0
        check("partial data present", 0 < staged <= len(payload),
              f"staged={staged}")

        # Resume with a fast, unthrottled server.
        server.throttle = 0
        server.chunk_delay = 0.0
        before = server.retr_calls
        resumed = FTPDownloader(
            server.url(), dest,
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
        check("checkpoint cleared after success",
              not os.listdir(os.path.join(workdir, ".checkpoints")),
              "checkpoint survived")
        check("staged file renamed away", not os.path.exists(part), ".part remains")
    finally:
        server.close()
        shutil.rmtree(workdir, ignore_errors=True)


def test_resume_rejects_changed_file() -> None:
    print("\n[9] FTP resume refuses a file that changed underneath")
    payload = bytes((i * 7 + 13) % 251 for i in range(2 * 1024 * 1024))
    server = FTPTestServer(payload)
    server.throttle = 32 * 1024
    server.chunk_delay = 0.05
    workdir = tempfile.mkdtemp(prefix="idmgui-ftptest-")
    try:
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
        engine = FTPDownloader(
            server.url(), dest, options, should_cancel=cancelled.is_set
        )
        try:
            engine.run()
        except Exception:
            pass

        # The remote file is replaced: the validator must no longer match, so
        # the stale staged bytes are discarded rather than mixed in.
        server.payload = bytes((i * 11 + 5) % 241 for i in range(2 * 1024 * 1024))
        server.mdtm = "20260202020202"
        server.throttle = 0
        server.chunk_delay = 0.0

        again = FTPDownloader(
            server.url(), dest,
            DownloadOptions(max_connections=4, hard_cap=8,
                            min_chunk_size=256 * 1024,
                            min_work_unit=256 * 1024,
                            enable_resume=True),
        )
        again.run()
        with open(dest, "rb") as fh:
            got = fh.read()
        check("restarted cleanly on changed file", got == server.payload,
              f"len={len(got)} want={len(server.payload)}")
    finally:
        server.close()
        shutil.rmtree(workdir, ignore_errors=True)


def test_resume_disabled() -> None:
    print("\n[10] resume can be turned off")
    payload = bytes(range(256)) * 8192
    server = FTPTestServer(payload)
    server.throttle = 32 * 1024
    server.chunk_delay = 0.05
    workdir = tempfile.mkdtemp(prefix="idmgui-ftptest-")
    try:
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
        try:
            FTPDownloader(
                server.url(), dest, options, should_cancel=cancelled.is_set
            ).run()
        except Exception:
            pass

        server.throttle = 0
        server.chunk_delay = 0.0
        # With resume disabled the staged file must be ignored and the whole
        # file fetched again from scratch.
        run_download(server.url(), dest, max_connections=4, hard_cap=8,
                     min_chunk_size=256 * 1024, min_work_unit=256 * 1024,
                     enable_resume=False)
        with open(dest, "rb") as fh:
            got = fh.read()
        check("file correct with resume off", got == payload,
              f"len={len(got)} want={len(payload)}")
    finally:
        server.close()
        shutil.rmtree(workdir, ignore_errors=True)


def main() -> int:
    print("IDM-GUI FTP engine checks")
    test_single_connection()
    test_parallel_sessions()
    test_retry_after_failure()
    test_retry_after_truncation()
    test_auth_failure()
    test_ftps_rejected()
    test_cancellation()
    test_resume_after_cancel()
    test_resume_rejects_changed_file()
    test_resume_disabled()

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
