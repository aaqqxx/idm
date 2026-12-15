# 打包 IDM-GUI，给别人发一个 exe 需要做的事
#
# 最省心的分发方式是 PyInstaller：把 Python + PyQt + 全部代码打成一个文件夹。
# 收件人解压后双击 exe 就能用，不需要装 Python。
#
# 用法（在 idm-gui 目录下）：
#   pip install pyinstaller
#   python build_dist.py
#
# 产物在 dist/IDM-GUI/ 里：IDM-GUI.exe + 全部依赖。
# 把整个 IDM-GUI 文件夹压缩发给别人即可。

from __future__ import annotations

import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "IDM-GUI"


def main() -> int:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("installing pyinstaller ...")
        rc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "pyinstaller"], check=False
        ).returncode
        if rc != 0:
            print("FAILED: pip install pyinstaller")
            return 1

    # Fresh build so stale bytecode never ships.
    for stale in ("build", "dist"):
        shutil.rmtree(os.path.join(HERE, stale), ignore_errors=True)

    binding = "PyQt5"
    try:
        __import__("PyQt6")
        binding = "PyQt6"
    except ImportError:
        pass

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--name",
        APP_NAME,
        "--onedir",
        "--windowed",
        "--noconfirm",
        # Keep the engine importable as a package layout.
        "--collect-submodules",
        "core",
        "--collect-submodules",
        "ui",
        # Qt plugins (platforms, imageformats) are collected automatically,
        # but the binding's own hooks need the package named explicitly.
        "--hidden-import",
        binding,
        "idm_gui.py",
    ]
    print("running:", " ".join(cmd))
    rc = subprocess.run(cmd, cwd=HERE, check=False).returncode
    if rc != 0:
        print("FAILED: pyinstaller exited", rc)
        return rc
    out = os.path.join(HERE, "dist", APP_NAME)
    print()
    print(f"done. Ship the whole folder: {out}")
    print("The recipient extracts it anywhere and runs IDM-GUI.exe.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
