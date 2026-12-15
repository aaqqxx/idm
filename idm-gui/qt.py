"""Qt binding shim.

The application is written against the PyQt6 API (scoped enums such as
``Qt.Orientation.Horizontal`` and ``QAction`` living in ``QtGui``). PyQt6 does
not load on every Windows install: it needs the WinRT API-set DLLs
(``api-ms-win-core-winrt-*``) which some systems lack. PyQt5 has no such
requirement and is far more widely present.

This module lets the code stay written once, in PyQt6 style, while running on
PyQt5 when PyQt6 is unavailable. Application modules do a single
``from qt import ...`` and are unchanged either way.
"""

from __future__ import annotations

try:  # Prefer PyQt6 when it actually imports.
    from PyQt6 import QtCore, QtGui, QtWidgets

    Qt = QtCore.Qt
    from PyQt6.QtGui import QAction, QColor, QIcon
    from PyQt6.QtWidgets import QStyle

    BINDING = "PyQt6"
except ImportError:  # Fall back to PyQt5 and bridge the API differences.
    from PyQt5 import QtCore, QtGui, QtWidgets

    Qt = QtCore.Qt
    from PyQt5.QtGui import QColor, QIcon
    from PyQt5.QtWidgets import QAction  # QAction moved to QtGui in PyQt6.
    from PyQt5.QtWidgets import QStyle

    # Scoped-enum namespaces introduced in Qt6/PyQt6. Mapping each name to its
    # own parent makes ``Qt.Orientation.Horizontal`` resolve to the same value
    # as PyQt5's flat ``Qt.Horizontal``.
    for _scope in (
        "Orientation", "ItemDataRole", "ContextMenuPolicy", "AlignmentFlag",
        "TextAlignmentFlag", "ToolButtonStyle", "FocusPolicy",
        "ScrollBarPolicy", "SortOrder", "CheckState", "WindowType",
        "MouseButton", "KeyboardModifier",
    ):
        if not hasattr(Qt, _scope):
            setattr(Qt, _scope, Qt)

    QStyle.StandardPixmap = QStyle
    from PyQt5.QtWidgets import QDialogButtonBox

    QDialogButtonBox.StandardButton = QDialogButtonBox
    QtWidgets.QHeaderView.ResizeMode = QtWidgets.QHeaderView
    QtWidgets.QMessageBox.ButtonRole = QtWidgets.QMessageBox
    QtWidgets.QMessageBox.Icon = QtWidgets.QMessageBox

    BINDING = "PyQt5"

# Object names the application imports directly, resolved from QtWidgets/QtCore.
QApplication = QtWidgets.QApplication
QCheckBox = QtWidgets.QCheckBox
QComboBox = QtWidgets.QComboBox
QDialog = QtWidgets.QDialog
QDialogButtonBox = QtWidgets.QDialogButtonBox
QFileDialog = QtWidgets.QFileDialog
QFormLayout = QtWidgets.QFormLayout
QHBoxLayout = QtWidgets.QHBoxLayout
QHeaderView = QtWidgets.QHeaderView
QInputDialog = QtWidgets.QInputDialog
QListWidget = QtWidgets.QListWidget
QListWidgetItem = QtWidgets.QListWidgetItem
QLabel = QtWidgets.QLabel
QLineEdit = QtWidgets.QLineEdit
QMainWindow = QtWidgets.QMainWindow
QMenu = QtWidgets.QMenu
QMessageBox = QtWidgets.QMessageBox
QProgressBar = QtWidgets.QProgressBar
QPushButton = QtWidgets.QPushButton
QSplitter = QtWidgets.QSplitter
QSpinBox = QtWidgets.QSpinBox
QStatusBar = QtWidgets.QStatusBar
QTabWidget = QtWidgets.QTabWidget
QTableWidget = QtWidgets.QTableWidget
QTableWidgetItem = QtWidgets.QTableWidgetItem
QToolBar = QtWidgets.QToolBar
QTreeWidget = QtWidgets.QTreeWidget
QTreeWidgetItem = QtWidgets.QTreeWidgetItem
QVBoxLayout = QtWidgets.QVBoxLayout
QWidget = QtWidgets.QWidget
QTimer = QtCore.QTimer
