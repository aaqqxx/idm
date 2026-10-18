"""GUI smoke checks that run on whichever Qt binding is available.

The window is built offscreen and its structure inspected, so wiring mistakes
(missing columns, wrong enum scopes, a toolbar action pointed at a dead slot)
fail here instead of at first click. It uses the same ``qt`` shim the app uses,
so it exercises whichever binding (PyQt5 or PyQt6) the machine actually has.

Skip the Qt-construction section if no binding imports at all.
"""

from __future__ import annotations

import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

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


def main() -> int:
    print("IDM-GUI window smoke checks")
    try:
        import qt
        from qt import QApplication
    except Exception as exc:  # noqa: BLE001
        print(f"  SKIP  no Qt binding importable: {exc}")
        return 0

    print(f"\n[1] binding = {qt.BINDING}")
    app = QApplication.instance() or QApplication([])

    import idm_gui
    from core.downloader import DownloadOptions
    from ui.dialogs import AboutDialog, NewTaskDialog, OptionsDialog, StreamTaskDialog

    work = tempfile.mkdtemp(prefix="idmgui-gui-")

    print("\n[2] main window builds")
    # Isolate the task store so the window never touches the real ~/.idm-gui.
    w = idm_gui.DownloadWindow(data_dir=os.path.join(work, "state"))
    check("title set", bool(w.windowTitle()), "empty title")
    check("seven columns", w.table.columnCount() == 7,
          f"columns={w.table.columnCount()}")
    headers = [w.table.horizontalHeaderItem(i).text() for i in range(w.table.columnCount())]
    check("expected headers", headers[:3] == ["\u540d\u79f0", "\u5927\u5c0f", "\u72b6\u6001"],
          f"headers={headers}")
    roots = [w.tree.topLevelItem(i).text(0) for i in range(w.tree.topLevelItemCount())]
    check("four category roots", len(roots) == 4, f"roots={roots}")
    check("all-tasks root first", roots and roots[0] == "\u5168\u90e8\u4efb\u52a1",
          f"roots={roots}")

    print("\n[3] menu and toolbar wired")
    menus = [a.text() for a in w.menuBar().actions()]
    check("five menus", len(menus) == 5, f"menus={menus}")
    from qt import QToolBar
    toolbar = w.findChild(QToolBar)
    actions = [a.text() for a in toolbar.actions() if a.text()]
    check("toolbar has actions", len(actions) >= 8, f"actions={actions}")

    print("\n[4] dialogs construct")
    try:
        NewTaskDialog(None, "https://x.test/a.zip")
        check("NewTaskDialog", True)
    except Exception as exc:  # noqa: BLE001
        check("NewTaskDialog", False, str(exc))
    try:
        OptionsDialog(DownloadOptions())
        check("OptionsDialog", True)
    except Exception as exc:  # noqa: BLE001
        check("OptionsDialog", False, str(exc))
    try:
        AboutDialog(None)
        check("AboutDialog", True)
    except Exception as exc:  # noqa: BLE001
        check("AboutDialog", False, str(exc))
    try:
        StreamTaskDialog(None, "")
        check("StreamTaskDialog", True)
    except Exception as exc:  # noqa: BLE001
        check("StreamTaskDialog", False, str(exc))

    print("\n[5] table reflects the manager and its filters")
    download_dir = os.path.join(work, "downloads")
    w.manager.add("https://x.test/video.mp4", download_dir)
    w.manager.add("https://x.test/a.zip", download_dir)
    w.manager.add("ftp://x.test/f.bin", download_dir)
    w.manager.pause_all()
    w._refresh()
    check("three rows", w.table.rowCount() == 3, f"rows={w.table.rowCount()}")
    w._current_filter = "\u89c6\u9891"
    w._refresh()
    check("video filter narrows", w.table.rowCount() == 1,
          f"rows={w.table.rowCount()}")
    w.manager.shutdown()
    w.close()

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
