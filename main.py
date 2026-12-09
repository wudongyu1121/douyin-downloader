# -*- coding: utf-8 -*-
"""抖音批量下载工具 - 入口。"""

from __future__ import annotations

import logging
import logging.handlers
import sys
import traceback
from datetime import datetime

from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import QApplication

from core.config import CONFIG_DIR
from gui import MainWindow


def _icon_path() -> str:
    """定位应用图标：打包后从 _MEIPASS 取，开发时取项目根目录。"""
    import sys
    from pathlib import Path

    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS"))
    else:
        base = Path(__file__).resolve().parent
    return str(base / "assets" / "app.ico")


def _set_windows_app_id() -> None:
    """Windows 下设置 AppUserModelID，确保任务栏用本程序图标而非默认图标。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "DouyinDownloader.Desktop.2"
        )
    except Exception:  # noqa: BLE001
        pass

# 日志目录：%APPDATA%\DouyinDownloader\logs
LOG_DIR = CONFIG_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)


def _setup_logging() -> None:
    """完整日志：滚动文件 + 控制台，DEBUG 级别，覆盖未捕获异常。"""
    log_file = LOG_DIR / f"douyin_{datetime.now():%Y%m%d}.log"

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)s | %(filename)s:%(lineno)d | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    fh = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    root.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setLevel(logging.WARNING)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    # 未捕获异常写入日志
    def _hook(exc_type, exc_value, exc_tb):
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        logging.getLogger("uncaught").error("未捕获异常:\n%s", text)
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = _hook
    logging.getLogger(__name__).info("日志已初始化: %s", log_file)


def main() -> int:
    _setup_logging()
    _set_windows_app_id()
    app = QApplication(sys.argv)
    # 应用级图标：所有窗口/对话框默认继承，标题栏、任务栏、Alt-Tab 均显示
    app.setWindowIcon(QIcon(_icon_path()))
    app.setApplicationName("抖音批量下载工具")
    app.setFont(QFont("Microsoft YaHei UI", 9))
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
