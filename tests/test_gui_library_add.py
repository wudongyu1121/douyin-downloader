# -*- coding: utf-8 -*-
"""回归测试：视频库勾选后「添加」第一次点击就必须入列。

背景（2026-12-14 用户反馈）：勾选视频后点「添加」，第一次没反应，要点第二次才入列。
根因：`_render_library_page` 把整行 dict 存进 QTableWidgetItem 的 UserRole，
PySide6 会把它转成 QVariantMap，`data()` 读回来是**副本**；勾选处理函数把
`checked` 写进副本，`_library_rows` / `_library_view` 里的真数据仍是 False，
于是「添加」认为一条都没勾选。
修复：另存行号（int，读回不复制），勾选按行号回写原始 dict。

本测试直接构造真实 MainWindow（离屏），逐行点勾选框，然后**只点一次**添加，
断言入列调用发生。运行：
    python tests/test_gui_library_add.py
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Qt                      # noqa: E402
from PySide6.QtWidgets import QApplication         # noqa: E402

from gui import MainWindow                          # noqa: E402


def make_rows(n: int, sec_uid: str) -> list[dict]:
    return [{
        "sec_uid": sec_uid,
        "aweme_id": f"70000000000000000{i}",
        "title": f"测试视频{i}",
        "create_time": 1700000000,
        "author": "测试号",
        "url": "",
        "cover_url": "",
        "duration": 0,
        "is_image_post": False,
        "url_checked": False,
        "checked": False,
        "enqueue": True,
        "status_text": "未下载",
        "file_state": "missing",
        "is_new": True,
        "private_blocked": False,
        "local_state": "",
        "stale_known": False,
        "detect_text": None,
    } for i in range(n)]


def main() -> int:
    app = QApplication(sys.argv)
    win = MainWindow()
    table = win.library_table

    calls: list[tuple[str, int]] = []
    win.manager.download_aweme_list = lambda sec, vids, auto_start=True: calls.append((sec, len(vids)))

    sec_uid = "MS4wLjABAAAAregress0001"
    rows = make_rows(3, sec_uid)
    win._library_sec_uids = [sec_uid]
    win._library_rows = rows
    win._library_view = rows
    win._render_library_page()
    app.processEvents()

    # 1) 逐行点勾选框：数据层必须同步变成 True
    for r in range(table.rowCount()):
        table.item(r, 0).setCheckState(Qt.Checked)
        app.processEvents()
    flags = [d.get("checked") for d in rows]
    assert flags == [True, True, True], f"勾选未写回数据层：{flags}"

    # 2) 只点一次「添加」：必须立刻入列，不需要第二次
    win._add_checked_library()
    app.processEvents()
    assert calls, "第一次点「添加」没有任何入列调用（就是用户反馈的 bug）"
    assert calls[0] == (sec_uid, 3), f"入列参数不符：{calls}"

    # 3) 取消勾选也必须生效（反向路径同样不能被副本吞掉）
    for r in range(table.rowCount()):
        table.item(r, 0).setCheckState(Qt.Unchecked)
        app.processEvents()
    assert [d.get("checked") for d in rows] == [False, False, False], "取消勾选未写回"

    print("[GUI] 视频库勾选→添加 一次点击入列 OK")
    win.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
