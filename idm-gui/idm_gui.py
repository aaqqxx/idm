"""IDM-GUI main window.

Styled after Internet Download Manager 6.43: a menu bar, an action toolbar, a
category tree on the left, and a task table on the right with per-task status,
size, ETA, speed and progress.

Install once (Python 3.10+) then run::

    pip install -r requirements.txt
    python idm_gui.py
"""

from __future__ import annotations

import os
import sys
import json
import urllib.parse

# Allow running as `python idm_gui.py` from anywhere by putting this file's
# directory on the import path, so `core` and `ui` resolve as packages.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qt import (
    QAction,
    QApplication,
    QColor,
    QFileDialog,
    QHeaderView,
    QInputDialog,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QSplitter,
    QStatusBar,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QTimer,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
    Qt,
)

from core.downloader import (
    DownloadOptions,
    PRIORITY_LABELS,
    Task,
    TaskState,
    human_size,
)
from core.manager import TaskManager
from core.settings import Settings, settings_path
from ui.dialogs import (
    AboutDialog,
    NewTaskDialog,
    OptionsDialog,
    SpeedLimitDialog,
    StreamTaskDialog,
)

CATEGORY_TREE = [
    ("全部任务", ["压缩文件", "文档", "音乐", "程序", "视频"]),
    ("未完成", []),
    ("已完成", []),
    ("队列", []),
]

STATUS_TEXT = {
    TaskState.PENDING: "等待",
    TaskState.QUEUED: "排队中",
    TaskState.DOWNLOADING: "下载中",
    TaskState.PAUSED: "已暂停",
    TaskState.COMPLETED: "完成",
    TaskState.FAILED: "失败",
}

STATUS_COLOR = {
    TaskState.DOWNLOADING: QColor(0, 128, 0),
    TaskState.COMPLETED: QColor(0, 90, 200),
    TaskState.FAILED: QColor(200, 0, 0),
    TaskState.PAUSED: QColor(150, 120, 0),
    TaskState.PENDING: QColor(110, 110, 110),
    TaskState.QUEUED: QColor(110, 110, 110),
}

COLUMNS = ["名称", "大小", "状态", "剩余时间", "传输速度", "进度", "描述"]

#: Extensions worth offering when they appear on the clipboard. A web page is
#: not a download; a file, an archive or a stream manifest is.
CLIPBOARD_EXTENSIONS = {
    ".zip", ".rar", ".7z", ".tar", ".gz", ".iso", ".exe", ".msi", ".apk", ".dmg",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".epub",
    ".mp3", ".flac", ".wav", ".m4a", ".aac", ".ogg",
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".ts", ".m3u8", ".mpd",
}

#: Hosts whose links are worth offering even when there is no extension.
CLIPBOARD_HOSTS = (
    "youtube.com", "youtu.be", "bilibili.com", "b23.tv", "vimeo.com",
    "dailymotion.com",
)


#-- 判断剪贴板文本是否值得提示下载：只认文件/流媒体，不打扰普通网页 --#
def looks_like_download_url(text: str) -> str:
    """Return the URL when ``text`` looks like a file or a media page.

    A clipboard watcher is only useful while it stays quiet: offering to
    download every article link copied on the way to a chat window would be
    worse than not watching at all.
    """
    candidate = (text or "").strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return ""
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme not in {"http", "https", "ftp"} or not parsed.netloc:
        return ""
    path = parsed.path.lower()
    if os.path.splitext(path)[1] in CLIPBOARD_EXTENSIONS:
        return candidate
    host = parsed.netloc.lower()
    if any(host == name or host.endswith("." + name) for name in CLIPBOARD_HOSTS):
        return candidate
    if any(token in path for token in ("download", "/get/", "file=", "m3u8", ".mpd")):
        return candidate
    return ""


class DownloadWindow(QMainWindow):
    def __init__(self, data_dir: str | None = None) -> None:
        super().__init__()
        self.setWindowTitle("IDM-GUI 1.0")
        self.resize(1240, 780)

        if data_dir is None:
            data_dir = os.path.join(os.path.expanduser("~"), ".idm-gui")
        self._settings_path = settings_path(data_dir)
        self.settings = Settings.load(self._settings_path)
        self.options = self.settings.options

        self.manager = TaskManager(
            os.path.join(data_dir, "tasks"), on_change=self._schedule_refresh
        )
        self.manager.concurrency = self.settings.concurrency
        self.manager.auto_retry_enabled = self.settings.auto_retry
        self.manager.max_auto_retries = self.settings.max_auto_retries

        self._build_menu()
        self._build_toolbar()
        self._build_body()
        self._build_statusbar()

        self._refresh_pending = False
        self._current_filter = self.settings.last_filter or "全部任务"
        # Row -> task id mapping, so a repaint only rewrites what changed
        # instead of destroying and rebuilding every cell 800 ms.
        self._row_ids: list[int] = []
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(800)
        # Clipboard watcher: off unless the user turns it on, and never able to
        # pop a dialog while the window is in the background.
        self._last_clipboard = ""
        self._pending_clipboard_url = ""
        self._clipboard_timer = QTimer(self)
        self._clipboard_timer.setInterval(1000)
        self._clipboard_timer.timeout.connect(self._check_clipboard)
        self._apply_clipboard_watch()
        self._restore_geometry()
        self._refresh()
        # Report a damaged task list once the window is actually on screen.
        QTimer.singleShot(200, self._warn_if_needed)

    # -- persistence ----------------------------------------------------------

    def _restore_geometry(self) -> None:
        if self.settings.window_geometry:
            self.restoreGeometry(self.settings.window_geometry)
        if self.settings.window_state:
            self.restoreState(self.settings.window_state)

    def _persist_settings(self) -> None:
        self.settings.options = self.options
        self.settings.concurrency = self.manager.concurrency
        self.settings.last_filter = self._current_filter
        try:
            self.settings.save(self._settings_path)
        except (OSError, TypeError, ValueError):
            # Losing settings must never stop the app from closing or opening.
            pass

    # -- chrome ---------------------------------------------------------------

    def _std_icon(self, name: QStyle.StandardPixmap):
        return self.style().standardIcon(name)

    def _build_menu(self) -> None:
        bar = self.menuBar()

        task_menu = bar.addMenu("任务(&T)")
        task_menu.addAction("新建下载任务…", self.add_task)
        task_menu.addAction("新建流媒体下载…", self.add_stream_task)
        task_menu.addSeparator()
        task_menu.addAction("继续", self.resume_selected)
        task_menu.addAction("停止", self.pause_selected)
        task_menu.addAction("全部停止", self.pause_all)
        task_menu.addSeparator()
        task_menu.addAction("删除任务", self.remove_selected)
        task_menu.addAction("删除全部已完成", self.clear_completed)
        task_menu.addSeparator()
        task_menu.addAction("退出", self.close)

        file_menu = bar.addMenu("文件(&F)")
        file_menu.addAction("导入任务列表…", self.import_tasks)
        file_menu.addAction("导出任务列表…", self.export_tasks)
        file_menu.addSeparator()
        file_menu.addAction("打开所在目录", self.open_selected_dir)
        file_menu.addAction("打开文件", self.open_selected_file)

        download_menu = bar.addMenu("下载(&D)")
        download_menu.addAction("限速…", self.limit_selected)
        priority_menu = download_menu.addMenu("优先级")
        for value, label in ((2, "最高"), (1, "高"), (0, "普通"), (-1, "低")):
            action = priority_menu.addAction(label)
            action.triggered.connect(
                lambda _checked=False, v=value: self.set_selected_priority(v)
            )
        download_menu.addSeparator()
        speed = download_menu.addMenu("全局限速")
        for label, kbps in [("不限速", 0), ("500 KB/s", 500), ("1 MB/s", 1024),
                            ("5 MB/s", 5120), ("10 MB/s", 10240)]:
            action = speed.addAction(label)
            action.triggered.connect(lambda _=False, k=kbps: self.set_global_limit(k))

        view_menu = bar.addMenu("查看(&V)")
        view_menu.addAction("刷新", self._refresh)
        self._clipboard_action = view_menu.addAction("监听剪贴板")
        self._clipboard_action.setCheckable(True)
        self._clipboard_action.setChecked(bool(self.settings.watch_clipboard))
        self._clipboard_action.toggled.connect(self._toggle_clipboard_watch)

        help_menu = bar.addMenu("帮助(&H)")
        help_menu.addAction("打开日志文件", self.open_log_file)
        help_menu.addAction("关于 IDM-GUI", self.show_about)

    def _build_toolbar(self) -> None:
        bar = QToolBar("主工具栏", self)
        bar.setMovable(False)
        bar.setIconSize(bar.iconSize() * 1.5)
        self.addToolBar(bar)

        def action(text: str, icon, slot) -> QAction:
            act = QAction(icon, text, self)
            act.triggered.connect(slot)
            bar.addAction(act)
            return act

        action("新建任务", self._std_icon(QStyle.StandardPixmap.SP_FileDialogNewFolder), self.add_task)
        action("流媒体", self._std_icon(QStyle.StandardPixmap.SP_DriveFDIcon), self.add_stream_task)
        action("继续", self._std_icon(QStyle.StandardPixmap.SP_MediaPlay), self.resume_selected)
        action("停止", self._std_icon(QStyle.StandardPixmap.SP_MediaStop), self.pause_selected)
        action("全部停止", self._std_icon(QStyle.StandardPixmap.SP_MediaPause), self.pause_all)
        action("删除任务", self._std_icon(QStyle.StandardPixmap.SP_DialogCancelButton), self.remove_selected)
        action("删除全部", self._std_icon(QStyle.StandardPixmap.SP_TrashIcon), self.clear_completed)
        bar.addSeparator()
        action("选项", self._std_icon(QStyle.StandardPixmap.SP_FileDialogDetailedView), self.show_options)
        action("开始队列", self._std_icon(QStyle.StandardPixmap.SP_ArrowDown), self.resume_all)
        action("停止队列", self._std_icon(QStyle.StandardPixmap.SP_BrowserStop), self.pause_all)

    def _build_body(self) -> None:
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setMinimumWidth(210)
        self.tree.itemClicked.connect(self._on_category)
        for category, children in CATEGORY_TREE:
            item = QTreeWidgetItem([category])
            for child in children:
                item.addChild(QTreeWidgetItem([child]))
            item.setExpanded(True)
            self.tree.addTopLevelItem(item)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3, 4, 6):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(5, 130)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.doubleClicked.connect(lambda *_: self.open_selected_file())

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self.tree)
        splitter.addWidget(self.table)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([220, 1000])

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(splitter)
        self.setCentralWidget(central)

    def _build_statusbar(self) -> None:
        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status.showMessage("就绪")

    # -- task operations ------------------------------------------------------

    def add_task(self) -> None:
        dialog = NewTaskDialog(self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        url, save_dir, file_name = dialog.result()
        if not url:
            QMessageBox.warning(self, "新建任务", "请输入下载地址。")
            return
        task = self.manager.add(url, save_dir, self._fresh_options(), dialog.mirrors())
        if file_name:
            self.manager.rename(task.task_id, file_name)
        self.manager.resume(task.task_id)
        self._refresh()

    def add_stream_task(self) -> None:
        dialog = StreamTaskDialog(self, self.settings.default_save_dir or "")
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        url, save_dir, file_name = dialog.result()
        if not url:
            QMessageBox.warning(self, "流媒体下载", "请选择要下载的媒体地址。")
            return
        task = self.manager.add(url, save_dir, self._fresh_options())
        if file_name:
            self.manager.rename(task.task_id, file_name)
        self.manager.resume(task.task_id)
        self._refresh()

    def export_tasks(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出任务列表", "idm-gui-tasks.json", "任务列表 (*.json)"
        )
        if not path:
            return
        document = self.manager.export_tasks(include_done=True)
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(document, fh, ensure_ascii=False, indent=2)
        except OSError as exc:
            QMessageBox.warning(self, "导出任务", f"写入失败：{exc}")
            return
        count = len(document["tasks"])
        self.status.showMessage(f"已导出 {count} 个任务")
        self._refresh()

    def import_tasks(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "导入任务列表", "", "任务列表 (*.json)"
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                document = json.load(fh)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "导入任务", f"读取失败：{exc}")
            return
        try:
            created = self.manager.import_tasks(document)
        except ValueError as exc:
            QMessageBox.warning(self, "导入任务", str(exc))
            return
        if not created:
            QMessageBox.information(self, "导入任务", "没有可导入的新任务（可能全部已存在）。")
        else:
            self.status.showMessage(
                f"已导入 {len(created)} 个任务（已暂停，点“继续”开始下载）"
            )
        self._refresh()

    def _fresh_options(self) -> DownloadOptions:
        opts = self.options
        return DownloadOptions(
            max_connections=opts.max_connections,
            hard_cap=opts.hard_cap,
            min_chunk_size=opts.min_chunk_size,
            min_work_unit=opts.min_work_unit,
            idle_timeout=opts.idle_timeout,
            max_retries=opts.max_retries,
            buffer_size=opts.buffer_size,
            max_bytes_per_second=opts.max_bytes_per_second,
            prefer_height=opts.prefer_height,
            enable_resume=opts.enable_resume,
            state_directory=opts.state_directory,
            referer=opts.referer,
            headers=dict(opts.headers),
            cookies=list(opts.cookies),
            username=opts.username,
            password=opts.password,
            user_agent=opts.user_agent,
            proxy=opts.proxy,
            cookies_from_browser=opts.cookies_from_browser,
        )

    def selected_task(self) -> Task | None:
        row = self.table.currentRow()
        tasks = self._visible_tasks()
        if 0 <= row < len(tasks):
            return tasks[row]
        return None

    def resume_selected(self) -> None:
        task = self.selected_task()
        if task:
            self.manager.resume(task.task_id)

    def pause_selected(self) -> None:
        task = self.selected_task()
        if task:
            self.manager.pause(task.task_id)

    def pause_all(self) -> None:
        self.manager.pause_all()

    def resume_all(self) -> None:
        self.manager.resume_all()

    def remove_selected(self) -> None:
        task = self.selected_task()
        if task is None:
            return
        if QMessageBox.question(self, "删除任务", f"删除「{task.file_name}」？") != QMessageBox.StandardButton.Yes:
            return
        self.manager.remove(task.task_id)

    def clear_completed(self) -> None:
        self.manager.clear_completed()

    def limit_selected(self) -> None:
        task = self.selected_task()
        if task is None:
            return
        dialog = SpeedLimitDialog(task.options.max_bytes_per_second // 1024, self)
        if dialog.exec() == dialog.DialogCode.Accepted:
            self.manager.set_speed_limit(task.task_id, dialog.value_kbps() * 1024)

    def set_global_limit(self, kbps: int) -> None:
        self.options.max_bytes_per_second = kbps * 1024
        for task in self.manager.tasks():
            self.manager.set_speed_limit(task.task_id, kbps * 1024)
        # Remember the global limit for the next launch.
        self._persist_settings()

    def open_selected_dir(self) -> None:
        import subprocess

        task = self.selected_task()
        if task is None:
            return
        try:
            os.startfile(task.save_dir)  # type: ignore[attr-defined]
        except OSError:
            subprocess.Popen(["xdg-open", task.save_dir])

    def open_selected_file(self) -> None:
        import subprocess

        task = self.selected_task()
        if task is None:
            return
        path = os.path.join(task.save_dir, task.file_name)
        if not os.path.exists(path):
            QMessageBox.information(self, "打开文件", "文件尚未下载完成。")
            return
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except OSError:
            subprocess.Popen(["xdg-open", path])

    #-- 打开日志：出问题时能直接看到每次失败的原始原因 --#
    def open_log_file(self) -> None:
        import subprocess

        path = self.manager.log.path
        if not os.path.exists(path):
            QMessageBox.information(
                self, "日志", f"还没有产生日志。\n下载开始后会写入：\n{path}"
            )
            return
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except OSError:
            subprocess.Popen(["xdg-open", path])

    # -- clipboard watcher ----------------------------------------------------

    #-- 按设置开关剪贴板监听定时器 --#
    def _apply_clipboard_watch(self) -> None:
        if self.settings.watch_clipboard:
            self._clipboard_timer.start()
        else:
            self._clipboard_timer.stop()
            self._last_clipboard = ""
            self._pending_clipboard_url = ""

    #-- 菜单里的“监听剪贴板”开关 --#
    def _toggle_clipboard_watch(self, enabled: bool) -> None:
        self.settings.watch_clipboard = bool(enabled)
        self._apply_clipboard_watch()
        self._persist_settings()
        self.status.showMessage(
            "已开启剪贴板监听：复制下载链接时会提示" if enabled else "已关闭剪贴板监听"
        )

    #-- 每秒看一次剪贴板：只在窗口在前台时才提示，绝不后台弹窗 --#
    def _check_clipboard(self) -> None:
        if not self.settings.watch_clipboard:
            return
        if self._pending_clipboard_url:
            # The link arrived while the window was in the background; offer it
            # once the user is back instead of stealing focus.
            if self.isActiveWindow():
                self._offer_clipboard_url(self._pending_clipboard_url)
            return
        try:
            text = QApplication.clipboard().text()
        except Exception:  # noqa: BLE001 - clipboard access is best effort
            return
        url = looks_like_download_url(text)
        if not url or url == self._last_clipboard:
            return
        self._last_clipboard = url
        if any(task.url == url for task in self.manager.tasks()):
            return
        if not self.isActiveWindow():
            self._pending_clipboard_url = url
            return
        self._offer_clipboard_url(url)

    #-- 弹一次确认；确认后直接加入并开始下载 --#
    def _offer_clipboard_url(self, url: str) -> None:
        self._pending_clipboard_url = ""
        answer = QMessageBox.question(
            self,
            "检测到下载链接",
            f"是否下载这个链接？\n\n{url}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        save_dir = self.settings.default_save_dir or os.path.join(
            os.path.expanduser("~"), "Downloads"
        )
        try:
            task = self.manager.add(url, save_dir, self._fresh_options())
            self.manager.resume(task.task_id)
        except Exception as exc:  # noqa: BLE001 - never break the window
            QMessageBox.warning(self, "加入下载", f"无法创建任务：{exc}")
            return
        self.settings.default_save_dir = save_dir
        self._persist_settings()
        self.status.showMessage(f"已加入下载：{task.file_name}")
        self._refresh()

    #-- 打开选项：读写引擎参数、并发数与自动重试设置，并持久化 --#
    def show_options(self) -> None:
        dialog = OptionsDialog(
            self.options,
            self,
            self.manager.concurrency,
            self.manager.auto_retry_enabled,
            self.manager.max_auto_retries,
            self.settings.watch_clipboard,
        )
        if dialog.exec() == dialog.DialogCode.Accepted:
            concurrency = dialog.apply_to(self.options)
            retry_enabled, retry_count = dialog.retry_settings()
            watch = dialog.clipboard_value()
            self.manager.concurrency = concurrency
            self.manager.auto_retry_enabled = retry_enabled
            self.manager.max_auto_retries = retry_count
            # Remember engine tuning, concurrency, retry policy and the
            # clipboard switch for the next launch.
            self.settings.concurrency = concurrency
            self.settings.max_tasks_default = concurrency
            self.settings.auto_retry = retry_enabled
            self.settings.max_auto_retries = retry_count
            self.settings.watch_clipboard = watch
            self._clipboard_action.setChecked(watch)
            self._apply_clipboard_watch()
            self._persist_settings()

    def show_about(self) -> None:
        AboutDialog(self).exec()

    # -- filtering and refresh ------------------------------------------------

    def _on_category(self, item: QTreeWidgetItem, _col: int) -> None:
        self._current_filter = item.text(0)
        self._refresh()

    def _visible_tasks(self) -> list[Task]:
        tasks = self.manager.tasks()
        filt = self._current_filter
        if filt == "全部任务":
            return tasks
        if filt == "未完成":
            return [t for t in tasks if t.state != TaskState.COMPLETED]
        if filt == "已完成":
            return [t for t in tasks if t.state == TaskState.COMPLETED]
        if filt == "队列":
            return [t for t in tasks if t.state in (TaskState.PENDING, TaskState.QUEUED)]
        return [t for t in tasks if t.category == filt]

    def _schedule_refresh(self) -> None:
        # Called from worker threads; the timer-driven refresh does the work.
        self._refresh_pending = True

    #-- 启动提示：任务列表若读取异常，弹一次窗告诉用户备份在哪 --#
    def _warn_if_needed(self) -> None:
        warning = self.manager.load_warning
        if not warning:
            return
        self.manager.load_warning = ""
        QMessageBox.warning(self, "任务列表", warning)

    #-- 刷新表格：行集合不变时只更新变动的单元格，避免闪烁和丢失选中 --#
    def _refresh(self) -> None:
        tasks = self._visible_tasks()
        selected = self._selected_task_id()
        self._sync_rows(tasks)
        for row, task in enumerate(tasks):
            self._fill_row(row, task, task.task_id == selected)
        self._update_status()

    #-- 按任务 id 同步表格行数：只有可见任务变化时才增删行和进度条控件 --#
    def _sync_rows(self, tasks: list[Task]) -> None:
        ids = [t.task_id for t in tasks]
        if ids == self._row_ids:
            return
        self._row_ids = ids
        if self.table.rowCount() != len(tasks):
            self.table.setRowCount(len(tasks))
        for row in range(len(tasks)):
            for col in (0, 1, 2, 3, 4, 6):
                if self.table.item(row, col) is None:
                    self.table.setItem(row, col, QTableWidgetItem(""))
            if self.table.cellWidget(row, 5) is None:
                bar = QProgressBar()
                bar.setRange(0, 100)
                bar.setTextVisible(True)
                self.table.setCellWidget(row, 5, bar)

    def _fill_row(self, row: int, task: Task, selected: bool) -> None:
        name = self.table.item(row, 0)
        if name is None:
            name = QTableWidgetItem("")
            self.table.setItem(row, 0, name)
        if name.text() != task.file_name:
            name.setText(task.file_name)
        name.setData(Qt.ItemDataRole.UserRole, task.task_id)
        # Priority has no column of its own; surface it without adding chrome.
        name.setToolTip(
            "" if task.priority == 0
            else f"优先级：{PRIORITY_LABELS.get(task.priority, task.priority)}"
        )

        self._set_cell(row, 1, task.size_text())

        status_text = STATUS_TEXT.get(task.state, task.state.value)
        status = self._set_cell(row, 2, status_text)
        color = STATUS_COLOR.get(task.state)
        if color:
            status.setForeground(color)
        status.setToolTip(task.error if task.state == TaskState.FAILED else "")

        self._set_cell(row, 3, task.eta_text())
        self._set_cell(row, 4, task.speed_text())

        bar = self.table.cellWidget(row, 5)
        if bar is not None:
            if task.state == TaskState.DOWNLOADING and task.total <= 0:
                # No length known yet: show a busy bar rather than a demanded
                # percentage that would sit at 0 the whole way.
                bar.setRange(0, 0)
            else:
                bar.setRange(0, 100)
                percent = int(task.progress_fraction * 100)
                if bar.value() != percent:
                    bar.setValue(percent)
                bar.setFormat(f"{percent}%")

        self._set_cell(row, 6, task.description or task.error)
        if selected and self.table.currentRow() != row:
            self.table.selectRow(row)

    #-- 写入单元格文本，内容没变就不碰它，减少重绘 --#
    def _set_cell(self, row: int, col: int, text: str) -> "QTableWidgetItem":
        item = self.table.item(row, col)
        if item is None:
            item = QTableWidgetItem("")
            self.table.setItem(row, col, item)
        if item.text() != text:
            item.setText(text)
        return item

    def _selected_task_id(self) -> int | None:
        item = self.table.item(self.table.currentRow(), 0)
        if item is None:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _update_status(self) -> None:
        tasks = self.manager.tasks()
        active = [t for t in tasks if t.state == TaskState.DOWNLOADING]
        total_speed = sum(t.speed for t in active)
        self.status.showMessage(
            f"任务 {len(tasks)} 个 · 下载中 {len(active)} 个 · "
            f"总速度 {human_size(total_speed) + '/s' if total_speed > 0 else '--'}"
        )

    def _context_menu(self, pos) -> None:
        task = self.selected_task()
        if task is None:
            return
        menu = QMenu(self)
        menu.addAction("继续", self.resume_selected)
        menu.addAction("停止", self.pause_selected)
        menu.addSeparator()
        menu.addAction("打开文件", self.open_selected_file)
        menu.addAction("打开所在目录", self.open_selected_dir)
        menu.addSeparator()
        menu.addAction("限速…", self.limit_selected)
        menu.addAction("备用地址…", self.edit_mirrors)
        priority = menu.addMenu("优先级")
        for value, label in ((2, "最高"), (1, "高"), (0, "普通"), (-1, "低")):
            act = priority.addAction(label)
            act.setCheckable(True)
            act.setChecked(task.priority == value)
            act.triggered.connect(
                lambda _checked=False, v=value: self.set_selected_priority(v)
            )
        menu.addSeparator()
        menu.addAction("删除任务", self.remove_selected)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    #-- 编辑备用地址：主地址挂了自动换用，界面里随时可改 --#
    def edit_mirrors(self) -> None:
        task = self.selected_task()
        if task is None:
            return
        current = " ".join(task.mirrors)
        text, ok = QInputDialog.getText(
            self,
            "备用地址",
            "主地址失败时依次尝试的地址（空格或分号分隔，留空表示不需要）：",
            text=current,
        )
        if not ok:
            return
        parts = [p for p in text.replace(";", " ").replace(",", " ").split() if p]
        self.manager.set_mirrors(task.task_id, parts)
        self.status.showMessage(f"备用地址已更新：{len(parts)} 个")
        self._refresh()

    #-- 设置选中任务的调度优先级（高优先级先占用并发槽位） --#
    def set_selected_priority(self, priority: int) -> None:
        task = self.selected_task()
        if task is None:
            return
        self.manager.set_priority(task.task_id, priority)
        self.status.showMessage(
            f"{task.file_name}：优先级 {PRIORITY_LABELS.get(priority, priority)}"
        )
        self._refresh()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.timer.stop()
        # Capture window geometry/state so the next launch reopens identically.
        self.settings.window_geometry = bytes(self.saveGeometry())
        self.settings.window_state = bytes(self.saveState())
        self._persist_settings()
        self.manager.shutdown()
        event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("IDM-GUI")
    window = DownloadWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())