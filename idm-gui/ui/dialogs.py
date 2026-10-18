"""Dialogs for the IDM-GUI main window: new task, options, and about."""

from __future__ import annotations

import os

from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.downloader import DownloadOptions


def _default_save_dir() -> str:
    return os.path.join(os.path.expanduser("~"), "Downloads")


class NewTaskDialog(QDialog):
    """Collects a URL, destination folder and file name for a new download."""

    def __init__(self, parent=None, url: str = ""):
        super().__init__(parent)
        self.setWindowTitle("新建下载任务")
        self.setMinimumWidth(480)

        self.url_edit = QLineEdit(url)
        self.url_edit.setPlaceholderText("输入下载地址 (http / https / ftp / m3u8 / mpd)")
        self.dir_edit = QLineEdit(_default_save_dir())
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("自动从地址识别，可修改")

        browse = QPushButton("浏览…")
        browse.clicked.connect(self._browse)

        dir_row = QHBoxLayout()
        dir_row.addWidget(self.dir_edit)
        dir_row.addWidget(browse)

        layout = QFormLayout(self)
        layout.addRow("地址(&U):", self.url_edit)
        layout.addRow("保存到(&S):", dir_row)
        layout.addRow("文件名(&F):", self.name_edit)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def _browse(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "选择保存目录", self.dir_edit.text())
        if directory:
            self.dir_edit.setText(directory)

    def result(self) -> tuple[str, str, str]:
        return (
            self.url_edit.text().strip(),
            self.dir_edit.text().strip() or _default_save_dir(),
            self.name_edit.text().strip(),
        )


class OptionsDialog(QDialog):
    """Edits the engine tuning used for subsequently added tasks."""

    def __init__(self, options: DownloadOptions, parent=None):
        super().__init__(parent)
        self.setWindowTitle("选项")
        self.setMinimumWidth(460)

        tabs = QTabWidget(self)
        connection = QWidget()
        form = QFormLayout(connection)

        self.connections = QSpinBox()
        self.connections.setRange(1, 32)
        self.connections.setValue(options.max_connections)

        self.max_tasks = QSpinBox()
        self.max_tasks.setRange(1, 8)
        self.max_tasks.setValue(4)

        self.timeout = QSpinBox()
        self.timeout.setRange(5, 300)
        self.timeout.setValue(int(options.idle_timeout))
        self.timeout.setSuffix(" 秒")

        self.retries = QSpinBox()
        self.retries.setRange(0, 20)
        self.retries.setValue(options.max_retries)

        self.speed_limit = QSpinBox()
        self.speed_limit.setRange(0, 1_000_000)
        self.speed_limit.setValue(options.max_bytes_per_second // 1024)
        self.speed_limit.setSuffix(" KB/s (0=不限)")

        form.addRow("每任务最大连接数:", self.connections)
        form.addRow("同时下载任务数:", self.max_tasks)
        form.addRow("连接超时:", self.timeout)
        form.addRow("重试次数:", self.retries)
        form.addRow("全局限速:", self.speed_limit)
        tabs.addTab(connection, "连接")

        stream = QWidget()
        stream_form = QFormLayout(stream)
        self.quality = QComboBox()
        self.quality.addItems(["最高画质", "1080p", "720p", "480p", "360p"])
        current = options.prefer_height
        index = {0: 0, 1080: 1, 720: 2, 480: 3, 360: 4}.get(current, 0)
        self.quality.setCurrentIndex(index)
        stream_form.addRow("流媒体清晰度:", self.quality)
        tabs.addTab(stream, "流媒体")

        network = QWidget()
        net_form = QFormLayout(network)
        self.referer = QLineEdit(options.referer)
        self.referer.setPlaceholderText("部分 CDN 要求 Referer")
        self.user_agent = QLineEdit(options.user_agent)
        net_form.addRow("Referer:", self.referer)
        net_form.addRow("User-Agent:", self.user_agent)
        self.resume = QCheckBox("启用断点续传")
        self.resume.setChecked(options.enable_resume)
        net_form.addRow(self.resume)
        tabs.addTab(network, "网络")

        layout = QVBoxLayout(self)
        layout.addWidget(tabs)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def apply_to(self, options: DownloadOptions, max_tasks: int) -> int:
        """Write the dialog values back; returns the new concurrency."""
        options.max_connections = self.connections.value()
        options.idle_timeout = float(self.timeout.value())
        options.max_retries = self.retries.value()
        options.max_bytes_per_second = self.speed_limit.value() * 1024
        options.referer = self.referer.text().strip()
        options.user_agent = self.user_agent.text().strip() or options.user_agent
        options.enable_resume = self.resume.isChecked()
        quality = {0: 0, 1: 1080, 2: 720, 3: 480, 4: 360}[self.quality.currentIndex()]
        options.prefer_height = quality
        return self.max_tasks.value()


class AboutDialog(QDialog):
    """Short about box describing the app and its engine choices."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("关于")
        layout = QVBoxLayout(self)
        title = QLabel("<b>IDM-GUI 1.0</b>")
        body = QLabel(
            "风格参考 Internet Download Manager 的桌面下载管理器。<br><br>"
            "HTTP/HTTPS 走 Range 分段，FTP 走 REST 分段，"
            "HLS/DASH 按清单逐段拉取后合并。<br>"
            "任务列表保存在 <code>~/.idm-gui/tasks.json</code>。"
        )
        body.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(body)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)


class SpeedLimitDialog(QDialog):
    """Per-task rate limit in KB/s; 0 means unlimited."""

    def __init__(self, current_kbps: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("限速")
        layout = QFormLayout(self)
        self.spin = QSpinBox()
        self.spin.setRange(0, 1_000_000)
        self.spin.setValue(current_kbps)
        self.spin.setSuffix(" KB/s (0=不限)")
        layout.addRow("下载速度上限:", self.spin)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def value_kbps(self) -> int:
        return self.spin.value()