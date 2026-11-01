"""Dialogs for the IDM-GUI main window: new task, options, and about."""

from __future__ import annotations

import os

from qt import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.downloader import DownloadOptions


def _default_save_dir() -> str:
    return os.path.join(os.path.expanduser("~"), "Downloads")


#: Maps the cookie-source combo index to the browser name yt-dlp expects.
#: The first entry ("") means "do not read cookies".
_COOKIE_BROWSERS = ("", "firefox", "chrome", "edge", "chromium", "brave", "opera", "vivaldi")


class NewTaskDialog(QDialog):
    """Collects a URL, destination folder and file name for a new download."""

    def __init__(self, parent=None, url: str = ""):
        super().__init__(parent)
        self.setWindowTitle("新建下载任务")
        self.setMinimumWidth(480)

        self.url_edit = QLineEdit(url)
        self.url_edit.setPlaceholderText(
            "输入下载地址 (http / https / ftp / m3u8 / mpd / YouTube 等视频页)"
        )
        self.mirror_edit = QLineEdit()
        self.mirror_edit.setPlaceholderText(
            "备用地址，可留空；多个用空格或分号分隔，主地址失败时依次尝试"
        )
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
        layout.addRow("备用地址(&M):", self.mirror_edit)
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

    #-- 解析备用地址框：空格、分号、逗号、换行都当分隔符 --#
    def mirrors(self) -> list:
        raw = self.mirror_edit.text().replace(";", " ").replace(",", " ")
        return [part.strip() for part in raw.split() if part.strip()]


class StreamTaskDialog(QDialog):
    """Sniff a web page for playable stream URLs, then start one.

    Many video pages embed the HLS/DASH address in the HTML itself (video or
    source tags, player configs). The dialog fetches the page, lists every
    candidate it finds, and turns the chosen one into a normal download task.
    Pages that build their stream address only in JavaScript at play time
    cannot be seen this way; when nothing is found the dialog says exactly
    that and points at a direct m3u8/mpd address instead.
    """

    def __init__(self, parent=None, save_dir: str = ""):
        super().__init__(parent)
        self.setWindowTitle("\u65b0\u5efa\u6d41\u5a92\u4f53\u4e0b\u8f7d")
        self.setMinimumWidth(560)

        from core.sniff import fetch_page, find_stream_urls

        self._fetch_page = fetch_page
        self._find = find_stream_urls

        self.page_edit = QLineEdit()
        self.page_edit.setPlaceholderText(
            "\u7f51\u9875\u5730\u5740\uff0c\u4f8b\u5982 https://example.com/watch/1"
        )
        sniff = QPushButton("\u8bc6\u522b\u6d41\u5730\u5740")
        sniff.clicked.connect(self._sniff)

        top = QHBoxLayout()
        top.addWidget(self.page_edit, 1)
        top.addWidget(sniff)

        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda *_: self.accept())

        hint = QLabel(
            "\u627e\u5230\u7684\u53ef\u64ad\u653e\u5730\u5740\u4f1a\u5217\u5728\u8fd9\u91cc\uff0c"
            "\u53cc\u51fb\u5373\u53ef\u4e0b\u8f7d\u3002\u82e5\u627e\u4e0d\u5230\uff0c"
            "\u53ef\u5728\u4e0b\u65b9\u76f4\u63a5\u586b\u5199 m3u8 / mpd \u5730\u5740\u3002\n"
            "YouTube \u7b49\u89c6\u9891\u9875\u65e0\u9700\u5728\u6b64\u55c5\u63a2\uff0c"
            "\u76f4\u63a5\u5728\u201c\u65b0\u5efa\u4e0b\u8f7d\u4efb\u52a1\u201d"
            "\u7c98\u8d34\u9875\u9762\u7f51\u5740\u5373\u53ef\u3002"
        )
        hint.setWordWrap(True)

        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText(
            "\u76f4\u63a5\u8f93\u5165 m3u8 / mpd \u5730\u5740\uff08\u53ef\u7a7a\uff09"
        )
        self.dir_edit = QLineEdit(save_dir or _default_save_dir())
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("\u81ea\u52a8\u8bc6\u522b\uff0c\u53ef\u4fee\u6539")

        browse = QPushButton("\u6d4f\u89c8\u2026")
        browse.clicked.connect(self._browse)
        dir_row = QHBoxLayout()
        dir_row.addWidget(self.dir_edit)
        dir_row.addWidget(browse)

        form = QFormLayout()
        form.addRow("\u4fdd\u5b58\u5230(&S):", dir_row)
        form.addRow("\u6587\u4ef6\u540d(&F):", self.name_edit)

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.list)
        layout.addWidget(hint)
        layout.addWidget(self.url_edit)
        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _sniff(self) -> None:
        page = self.page_edit.text().strip()
        if not page:
            return
        self.list.clear()
        self.list.addItem("\u6b63\u5728\u8bc6\u522b\u2026")
        try:
            from core.downloader import DownloadOptions
            html = self._fetch_page(page, 15.0, DownloadOptions().user_agent)
        except ValueError as exc:
            self.list.clear()
            self.list.addItem(str(exc))
            return
        found = self._find(html, page)
        self.list.clear()
        if not found:
            self.list.addItem(
                "\u6ca1\u6709\u627e\u5230\u53ef\u64ad\u653e\u5730\u5740\u3002"
                "\u8fd9\u4e2a\u9875\u9762\u53ef\u80fd\u5728\u64ad\u653e\u65f6"
                "\u624d\u7528\u811a\u672c\u751f\u6210\u5730\u5740\uff0c"
                "\u8bf7\u76f4\u63a5\u586b\u5199 m3u8 / mpd \u5730\u5740\u3002"
            )
            return
        for url in found:
            self.list.addItem(url)
        # Pre-select the first candidate for one-click download.
        self.list.setCurrentRow(0)
        item = self.list.currentItem()
        if item is not None:
            self.url_edit.setText(item.text())
        self.list.itemClicked.connect(self._fill_from_list)

    def _fill_from_list(self, item) -> None:
        self.url_edit.setText(item.text())

    def _browse(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, "\u9009\u62e9\u4fdd\u5b58\u76ee\u5f55", self.dir_edit.text()
        )
        if directory:
            self.dir_edit.setText(directory)

    def result(self) -> tuple:
        chosen = ""
        item = self.list.currentItem()
        typed = self.url_edit.text().strip()
        if typed:
            chosen = typed
        elif item is not None and "://" in item.text():
            chosen = item.text().strip()
        return (
            chosen,
            self.dir_edit.text().strip() or _default_save_dir(),
            self.name_edit.text().strip(),
        )


class OptionsDialog(QDialog):
    """Edits the engine tuning used for subsequently added tasks."""

    def __init__(
        self,
        options: DownloadOptions,
        parent=None,
        concurrency: int = 4,
        auto_retry: bool = True,
        max_auto_retries: int = 3,
        watch_clipboard: bool = False,
    ):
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
        # Show the value actually in use, not a hardcoded 4 that silently
        # reset the setting every time the dialog was opened.
        self.max_tasks.setValue(max(1, min(int(concurrency), 8)))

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

        self.auto_retry = QCheckBox("下载失败后自动重连")
        self.auto_retry.setChecked(bool(auto_retry))
        self.auto_retry_count = QSpinBox()
        self.auto_retry_count.setRange(0, 20)
        self.auto_retry_count.setValue(max(0, min(int(max_auto_retries), 20)))
        self.auto_retry_count.setSuffix(" 次")
        self.auto_retry_count.setEnabled(bool(auto_retry))
        self.auto_retry.toggled.connect(self.auto_retry_count.setEnabled)

        form.addRow("每任务最大连接数:", self.connections)
        form.addRow("同时下载任务数:", self.max_tasks)
        form.addRow("连接超时:", self.timeout)
        form.addRow("单次请求重试次数:", self.retries)
        form.addRow("全局限速:", self.speed_limit)
        form.addRow(self.auto_retry)
        form.addRow("任务重试次数:", self.auto_retry_count)

        self.watch_clipboard = QCheckBox("监听剪贴板，检测到下载链接时提示")
        self.watch_clipboard.setChecked(bool(watch_clipboard))
        form.addRow(self.watch_clipboard)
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
        self.proxy = QLineEdit(options.proxy)
        self.proxy.setPlaceholderText("如 http://127.0.0.1:7890（Clash 默认），留空直连")
        self.cookie_browser = QComboBox()
        # Order matters: index maps to the value in _COOKIE_BROWSERS below.
        for label in ("不读取", "Firefox", "Chrome", "Edge", "Chromium", "Brave", "Opera", "Vivaldi"):
            self.cookie_browser.addItem(label)
        self.cookie_browser.setCurrentIndex(
            _COOKIE_BROWSERS.index(options.cookies_from_browser)
            if options.cookies_from_browser in _COOKIE_BROWSERS else 0
        )
        net_form.addRow("Referer:", self.referer)
        net_form.addRow("User-Agent:", self.user_agent)
        net_form.addRow("代理:", self.proxy)
        net_form.addRow("从浏览器读取 Cookie:", self.cookie_browser)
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

    #-- 把对话框里的值写回选项对象，返回新的并发任务数 --#
    def apply_to(self, options: DownloadOptions) -> int:
        """Write the dialog values back; returns the new concurrency."""
        options.max_connections = self.connections.value()
        options.idle_timeout = float(self.timeout.value())
        options.max_retries = self.retries.value()
        options.max_bytes_per_second = self.speed_limit.value() * 1024
        options.referer = self.referer.text().strip()
        options.user_agent = self.user_agent.text().strip() or options.user_agent
        options.proxy = self.proxy.text().strip()
        options.cookies_from_browser = _COOKIE_BROWSERS[self.cookie_browser.currentIndex()]
        options.enable_resume = self.resume.isChecked()
        quality = {0: 0, 1: 1080, 2: 720, 3: 480, 4: 360}[self.quality.currentIndex()]
        options.prefer_height = quality
        return self.max_tasks.value()

    #-- 自动重试设置：(是否启用, 整任务最多重试几次) --#
    def retry_settings(self) -> tuple:
        """Return ``(enabled, max_retries)`` for the automatic reconnect."""
        return self.auto_retry.isChecked(), self.auto_retry_count.value()

    #-- 是否监听剪贴板 --#
    def clipboard_value(self) -> bool:
        return self.watch_clipboard.isChecked()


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
            "YouTube 等视频页通过 yt-dlp 解析，并用 ffmpeg 合并音视频。<br>"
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