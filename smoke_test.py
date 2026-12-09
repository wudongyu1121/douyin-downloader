# -*- coding: utf-8 -*-
"""GUI 冒烟测试：离屏启动主窗口并截图。"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "windows")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from gui import MainWindow

OUT = os.path.join(os.environ.get("TEMP", "."), "dy_gui_smoke.png")

app = QApplication(sys.argv)
app.setFont(QFont("Microsoft YaHei UI", 9))
win = MainWindow()
win.show()


def shot():
    win.grab().save(OUT)
    print("SAVED:", OUT)
    app.quit()


QTimer.singleShot(1500, shot)
app.exec()
