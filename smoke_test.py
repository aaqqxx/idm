"""Real-world smoke test against live servers.

Run with:  python smoke_test.py
Needs network access. Downloads ~10 MB from proof.ovh, a ~3 MB zip from
GitHub and a short HLS stream from Apple, then checks byte-identical resume,
Content-Disposition naming, no-overwrite and the log file.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# The script lives in the repo root; the engine is under idm-gui/.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "idm-gui"))

from core.downloader import DownloadOptions
from core.http_engine import HttpDownloader
from core.manager import TaskManager
from core.stream_engine import StreamDownloader

PASS = []
FAIL = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(("  PASS  " if ok else "  FAIL  ") + name + ("  " + detail if detail else ""))


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_reference(url: str, path: str) -> str:
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=60) as r:
        with open(path, "wb") as fh:
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                fh.write(b)
    return sha256_file(path)


def wait_for(manager, predicate, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()


def main() -> int:
    workdir = tempfile.mkdtemp(prefix="idmgui-smoke-")
    print(f"workdir: {workdir}")
    try:
        # ---------------------------------------------------------------- 1
        print("\n[1] real ranged download (proof.ovh 10 MB)")
        url = "https://proof.ovh.net/files/10Mb.dat"
        ref = os.path.join(workdir, "reference.bin")
        print("  fetching reference ...")
        ref_hash = download_reference(url, ref)
        print("  reference sha256", ref_hash[:16], "size", os.path.getsize(ref))

        save = os.path.join(workdir, "dl")
        os.makedirs(save, exist_ok=True)
        manager = TaskManager(os.path.join(workdir, "state"), concurrency=8)
        manager.auto_retry_base_delay = 2.0
        manager.auto_retry_max_delay = 8.0
        task = manager.add(url, save)
        manager.resume(task.task_id)
        ok = wait_for(manager, lambda: manager.tasks()[0].state.name in ("COMPLETED", "FAILED"), 120)
        t = manager.tasks()[0]
        print(f"  state={t.state.value} completed={t.completed} total={t.total} speed={t.speed:.0f}")
        check("ranged download completes", t.state.name == "COMPLETED", t.error)
        if os.path.exists(os.path.join(save, "10Mb.dat")):
            got = sha256_file(os.path.join(save, "10Mb.dat"))
            check("bytes match reference (sha256)", got == ref_hash, f"{got[:16]} vs {ref_hash[:16]}")
        else:
            check("file on disk", False, "missing")
        manager.shutdown()

        # --------------------------------------------------------------- 2
        print("\n[2] pause at ~40% then resume")
        manager = TaskManager(os.path.join(workdir, "state2"), concurrency=8)
        task = manager.add(url, save)
        manager.resume(task.task_id)
        # Wait until ~40% then pause.
        deadline = time.time() + 60
        paused_at = 0
        while time.time() < deadline:
            t = manager.tasks()[0]
            if t.completed >= 0.4 * max(t.total, 1):
                paused_at = t.completed
                manager.pause(task.task_id)
                break
            if t.state.name in ("COMPLETED", "FAILED"):
                break
            time.sleep(0.05)
        print(f"  paused at {paused_at} / {manager.tasks()[0].total}")
        check("pause actually happened mid-run", paused_at > 0, f"paused_at={paused_at}")
        # Give the engine time to unwind.
        time.sleep(2)
        # Resume.
        manager.resume(task.task_id)
        ok = wait_for(manager, lambda: manager.tasks()[0].state.name in ("COMPLETED", "FAILED"), 120)
        t = manager.tasks()[0]
        print(f"  state={t.state.value} completed={t.completed} total={t.total}")
        check("resume completes", t.state.name == "COMPLETED", t.error)
        if os.path.exists(os.path.join(save, "10Mb.dat")):
            got = sha256_file(os.path.join(save, "10Mb.dat"))
            check("resumed bytes match reference", got == ref_hash, f"{got[:16]}")
        manager.shutdown()

        # --------------------------------------------------------------- 3
        print("\n[3] no Content-Length path (GitHub zipball)")
        zurl = "https://api.github.com/repos/psf/requests/zipball"
        manager = TaskManager(os.path.join(workdir, "state3"), concurrency=4)
        task = manager.add(zurl, save)
        # Name should start as a guess; CD will rename it during the run.
        print("  initial name:", task.file_name)
        manager.resume(task.task_id)
        ok = wait_for(manager, lambda: manager.tasks()[0].state.name in ("COMPLETED", "FAILED"), 300)
        t = manager.tasks()[0]
        print(f"  state={t.state.value} name={t.file_name} size={t.total} error={t.error!r}")
        check("no-length download completes", t.state.name == "COMPLETED", t.error)
        check("named from Content-Disposition",
              t.file_name.startswith("psf-requests-") and t.file_name.endswith(".zip"),
              t.file_name)
        if os.path.exists(os.path.join(save, t.file_name)):
            sz = os.path.getsize(os.path.join(save, t.file_name))
            check("zip is non-trivial", sz > 1_000_000, f"size={sz}")
        # No-overwrite: download the same URL again.
        second = manager.add(zurl, save)
        manager.resume(second.task_id)
        ok = wait_for(manager, lambda: len([x for x in manager.tasks() if x.state.name in ("COMPLETED", "FAILED")]) == 2, 180)
        names = sorted(x.file_name for x in manager.tasks())
        print("  names:", names)
        check("second copy did not overwrite", any("(1)" in n for n in names), str(names))
        manager.shutdown()

        # --------------------------------------------------------------- 4
        print("\n[4] real HLS stream (Apple bipbop)")
        hls_url = "https://devstreaming-cdn.apple.com/videos/streaming/examples/img_bipbop_adv_example_fmp4/master.m3u8"
        opts = DownloadOptions(max_connections=4, prefer_height=360)
        manager = TaskManager(os.path.join(workdir, "state4"), concurrency=4)
        task = manager.add(hls_url, save, opts)
        manager.resume(task.task_id)
        ok = wait_for(manager, lambda: manager.tasks()[0].state.name in ("COMPLETED", "FAILED"), 300)
        t = manager.tasks()[0]
        print(f"  state={t.state.value} name={t.file_name} size={t.total} error={t.error!r}")
        check("HLS download completes", t.state.name == "COMPLETED", t.error)
        if os.path.exists(os.path.join(save, t.file_name)):
            sz = os.path.getsize(os.path.join(save, t.file_name))
            check("HLS file non-trivial", sz > 200_000, f"size={sz}")
        # Log must mention the completion.
        log_path = os.path.join(workdir, "idm-gui.log")
        check("log file written", os.path.exists(log_path), log_path)
        if os.path.exists(log_path):
            log = open(log_path, encoding="utf-8").read()
            check("log records completion", "完成" in log, "")
            check("log records the failure reason field shape", "任务 #" in log, "")
        manager.shutdown()

    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    print("\n" + "=" * 52)
    print(f"PASSED {len(PASS)}  FAILED {len(FAIL)}")
    for f in FAIL:
        print("  -", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
