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

# Allow running as `python idm_gui.py` from anywhere by putting this file's
# directory on the import path, so `core` and `ui` resolve as packages.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qt import (
    QAction,
    QApplication,
    QColor,
    QFileDialog,
    QHeaderView,
    QIcon,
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
    Task,
    TaskState,
    guess_category,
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

        self._build_menu()
        self._build_toolbar()
        self._build_body()
        self._build_statusbar()

        self._refresh_pending = False
        self._current_filter = self.settings.last_filter or "全部任务"
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(800)
        self._restore_geometry()
        self._refresh()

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
        speed = download_menu.addMenu("全局限速")
        for label, kbps in [("不限速", 0), ("500 KB/s", 500), ("1 MB/s", 1024),
                            ("5 MB/s", 5120), ("10 MB/s", 10240)]:
            action = speed.addAction(label)
            action.triggered.connect(lambda _=False, k=kbps: self.set_global_limit(k))

        view_menu = bar.addMenu("查看(&V)")
        view_menu.addAction("刷新", self._refresh)

        help_menu = bar.addMenu("帮助(&H)")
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
        task = self.manager.add(url, save_dir, self._fresh_options())
        if file_name:
            task.file_name = file_name
            task.category = guess_category(file_name)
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
            task.file_name = file_name
            task.category = guess_category(file_name)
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

    def show_options(self) -> None:
        dialog = OptionsDialog(self.options, self)
        if dialog.exec() == dialog.DialogCode.Accepted:
            concurrency = dialog.apply_to(self.options, 4)
            self.manager.concurrency = concurrency
            # Remember engine tuning and concurrency for the next launch.
            self.settings.concurrency = concurrency
            self.settings.max_tasks_default = concurrency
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

    def _refresh(self) -> None:
        tasks = self._visible_tasks()
        selected = self._selected_task_id()
        self.table.setRowCount(len(tasks))
        for row, task in enumerate(tasks):
            self._fill_row(row, task, task.task_id == selected)
        self._update_status()

    def _fill_row(self, row: int, task: Task, selected: bool) -> None:
        name = QTableWidgetItem(task.file_name)
        name.setData(Qt.ItemDataRole.UserRole, task.task_id)
        self.table.setItem(row, 0, name)

        self.table.setItem(row, 1, QTableWidgetItem(task.size_text()))

        status = QTableWidgetItem(STATUS_TEXT.get(task.state, task.state.value))
        color = STATUS_COLOR.get(task.state)
        if color:
            status.setForeground(color)
        if task.state == TaskState.FAILED and task.error:
            status.setToolTip(task.error)
        self.table.setItem(row, 2, status)

        self.table.setItem(row, 3, QTableWidgetItem(task.eta_text()))
        self.table.setItem(row, 4, QTableWidgetItem(task.speed_text()))

        bar = QProgressBar()
        bar.setRange(0, 100)
        bar.setValue(int(task.progress_fraction * 100))
        bar.setTextVisible(True)
        bar.setFormat(f"{int(task.progress_fraction * 100)}%")
        self.table.setCellWidget(row, 5, bar)

        self.table.setItem(row, 6, QTableWidgetItem(task.description or task.error))
        if selected:
            self.table.selectRow(row)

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
        menu.addSeparator()
        menu.addAction("删除任务", self.remove_selected)
        menu.exec(self.table.viewport().mapToGlobal(pos))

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