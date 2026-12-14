# -*- coding: utf-8 -*-
"""PySide6 GUI：主窗口实现（v2：账号库 + 视频库 + 增量下载）。"""

from __future__ import annotations

import datetime
import json
import logging
import os
import random
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.config import CONFIG_DIR, config
from core.cookiejar import has_uifid, parse_cookie
from core.data_transfer import export_backup, import_backup, inspect_backup, relink_local_videos
from core.models import ItemType, TaskStatus, VideoItem, is_non_video
from core.task_manager import TaskEvent, TaskManager

logger = logging.getLogger("douyin.downloader")

# 视频库一次加载最多联网核对多少个账号。
# 全选 200+ 账号时逐个拉主页 = 一台机器连刷 200 个主页，是最典型的脚本特征；
# 请求量应该跟着用户的注意力走（他在看的账号才值得对着网端核对），
# 其余账号先用本地已下载记录显示，等下次加载或后台自动检测再补。
_NET_CHECK_PER_LOAD = 12

_ICON = r"""
        ┌─────────────────────────┐
        │   抖音批量下载工具 v2.0   │
        └─────────────────────────┘
"""


class _SortableItem(QTableWidgetItem):
    """按 UserRole 里的排序键排序，DisplayRole 保持友好显示文本。

    账号库的「作品总数/网端视频/网端图文/网端失效/本地视频/新作品/上次检查」列
    需要按数值/时间戳排序，直接按显示字符串排会把 "10" 排在 "2" 前面、跨年时间也会错序。
    """

    def __lt__(self, other: QTableWidgetItem) -> bool:
        a = self.data(Qt.UserRole)
        b = other.data(Qt.UserRole) if other is not None else None
        if a is not None and b is not None:
            try:
                return a < b
            except TypeError:
                pass
        return super().__lt__(other)


# 三张表的默认列宽；用户拖动后写入 column_widths.ini，下次启动恢复
_COLUMN_WIDTHS = {
    "download": [60, 140, 90, 360, 80, 120],
    # 顺序：选择|昵称|抖音号|短数字号|注销重置|作品总数|网端作品|网端图文|
    #       网端失效|本地视频|新作品|粉丝|获赞|上次检查
    "accounts": [50, 155, 92, 86, 84, 74, 92, 64, 64, 64, 58, 70, 78, 96],
    # 顺序：下载 | 标题 | 发布时间 | 大小 | 状态 | 本地 | 保存路径
    "library": [60, 320, 130, 90, 90, 80, 340],
}

# Windows 11 原生样式对"选中行"的绘制是**逐单元格**的：每个格子画一个圆角
# 高亮块，块左缘再叠一条 2px 的选中指示竖线。整行选中时，这些竖线在每列左侧
# 连成一排，看起来像"多出来的细竖线"（2026-12-13 用户反馈 + 真实窗口抓图复现：
# x=55/255/345/430/515/600，2px 宽、15px 高，位置正好是各列文字起点）。
# 给 ::item:selected 上样式后，选中项改由样式表代理绘制：竖线消失，高亮变成
# 整格矩形；颜色写死浅灰蓝，焦点进/出、主/非活动窗口都是同一个样子，不闪。
_TABLE_SELECTION_QSS = (
    "QTableWidget::item:selected { background: #E8F0FE; color: #1F2329; }"
)


def apply_table_style(table: QTableWidget) -> None:
    """统一三张表的外观（目前只有选中项绘制，见 _TABLE_SELECTION_QSS）。"""
    table.setStyleSheet(_TABLE_SELECTION_QSS)


def _split_ids(acc: dict) -> tuple[str, str]:
    """把账号记录拆成（自定义抖音号, 数字短ID）。

    主页上的「抖音号」有两种：博主自设的 unique_id（可含字母）与平台分配的
    short_id（纯数字）。拆分前入库的老数据把短ID 塞在 unique_id 里并标
    unique_id_kind=short，这里就地还原，保证显示与排序用同一套口径。
    """
    kind = (acc.get("unique_id_kind") or "").strip()
    merged = (acc.get("unique_id") or "").strip()
    short_id = (acc.get("short_id") or "").strip()
    if kind == "short" and not short_id:
        short_id, merged = merged, ""
    return ("" if kind == "short" else merged), short_id


def _column_settings() -> QSettings:
    """列宽配置放在便携数据目录，随程序/数据一起迁移。"""
    return QSettings(str(CONFIG_DIR / "column_widths.ini"), QSettings.IniFormat)


def _ui_settings() -> QSettings:
    """界面开关状态（自动下载等）持久化，重启后保持上次选择。"""
    return QSettings(str(CONFIG_DIR / "ui_state.ini"), QSettings.IniFormat)


# 加列后的旧配置兼容：长度对不上时，按「旧列 → 新列」的位置映射塞回去，
# 而不是整组丢弃——用户拖过的标题/路径宽度不该因为多了一列就白丢。
# None 表示新增列，取默认宽度。
_LEGACY_COLUMN_MAP: dict[str, dict[int, tuple]] = {
    # 视频库 6 列（下载|标题|发布时间|大小|状态|保存路径）→ 7 列，新增「本地」在状态后
    "library": {6: (0, 1, 2, 3, 4, None, 5)},
    # 账号库 9 列 → 10 列，新增「抖音号」在昵称后
    "accounts": {
        9: (0, 1, None, 2, 3, 4, 5, 6, 7, 8),
        # 10 列 → 12 列：新增「粉丝」「获赞」在「新作品」后，「上次检查」顺延到末列
        10: (0, 1, 2, 3, 4, 5, 6, 7, 8, None, None, 9),
        # 12 列 → 14 列：抖音号后插入「短数字号」，其后再插入「注销/平台重置」
        12: (0, 1, 2, None, None, 3, 4, 5, 6, 7, 8, 9, 10, 11),
    },
}


def _migrate_widths(key: str, widths, target: int) -> list | None:
    """把旧版列宽数组按语义迁移到新列数；无法迁移返回 None。"""
    if not isinstance(widths, list):
        return None
    rule = _LEGACY_COLUMN_MAP.get(key, {}).get(len(widths))
    if not rule or len(rule) != target:
        return None
    defaults = _COLUMN_WIDTHS[key]
    if len(defaults) != target:
        return None
    out: list[int] = []
    for old_idx in rule:
        if old_idx is None:
            out.append(int(defaults[len(out)]))
            continue
        try:
            out.append(max(30, int(widths[old_idx])))
        except (IndexError, TypeError, ValueError):
            out.append(int(defaults[len(out)]))
    return out


def restore_column_widths(table: QTableWidget, key: str) -> None:
    """恢复自定义列宽；所有列设为 Interactive（可拖动），首次运行用默认值。"""
    header = table.horizontalHeader()
    header.blockSignals(True)
    try:
        defaults = _COLUMN_WIDTHS[key]
        raw = _column_settings().value(f"widths/{key}", "")
        try:
            widths = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            widths = None
        if not isinstance(widths, list) or len(widths) != table.columnCount():
            # 列数变过（加了「本地」列）：先尝试按语义迁移旧宽度，迁不动才回退默认
            widths = _migrate_widths(key, widths, table.columnCount()) or defaults
        for col in range(table.columnCount()):
            header.setSectionResizeMode(col, QHeaderView.Interactive)
            try:
                width = max(30, int(widths[col]))
            except (IndexError, TypeError, ValueError):
                width = int(defaults[col])
            table.setColumnWidth(col, width)
    finally:
        header.blockSignals(False)
    header.sectionResized.connect(lambda *_: save_column_widths(table, key))


def save_column_widths(table: QTableWidget, key: str) -> None:
    """任一列被拖动后立即落盘，下次启动保持用户的自定义宽度。"""
    settings = _column_settings()
    settings.setValue(
        f"widths/{key}",
        json.dumps([table.columnWidth(c) for c in range(table.columnCount())]),
    )
    settings.sync()


class Bridge(QObject):
    """跨线程事件桥（把工作线程事件转发到 Qt 信号）。"""

    event = Signal(object)


class TransferWorker(QObject):
    """数据导出/导入后台执行器：避免在 GUI 线程里读写 14 MB 库与数万个视频。"""

    progress = Signal(str)
    finished = Signal(bool, str, object)

    def __init__(self, task_fn) -> None:
        super().__init__()
        self._task_fn = task_fn

    def run(self) -> None:
        try:
            message, info = self._task_fn(self.progress.emit)
            self.finished.emit(True, message, info)
        except Exception as exc:  # noqa: BLE001
            self.finished.emit(False, str(exc), {})


def _resource_path(name: str) -> str:
    """定位资源文件：PyInstaller 打包后从 _MEIPASS 取，开发时取项目根目录。"""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS"))
    else:
        base = Path(__file__).resolve().parent.parent
    return str(base / name)


def _read_cache_count(path: Path) -> dict:
    """只读取主页缓存的顶层键数量，不依赖 TaskManager 内存状态。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _fmt_size(size: float) -> str:
    """字节数 -> 可读字符串。"""
    size = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("抖音批量下载工具 v2.0")
        self.setWindowIcon(QIcon(_resource_path("assets/app.ico")))
        self.resize(1180, 760)

        self.bridge = Bridge()
        self.manager = TaskManager()
        self.manager.set_event_handler(self.bridge.event.emit)
        self.bridge.event.connect(self._on_task_event)
        # 升级前已存在于视频库的图文红行：启动时从主页缓存补持久标记，
        # 渲染阶段即隐藏，不必等用户再次勾选加入。
        self.manager.migrate_cached_non_videos()

        # 行索引: (task_id, aweme_id) -> row
        self._row_index: dict[tuple[str, str], int] = {}
        self._task_rows: dict[str, list[int]] = {}
        # 账号库行索引: sec_uid -> row
        self._accounts_rows: dict[str, int] = {}
        # 视频库当前账号视图行数据: 列表下标 == 表格行号
        self._library_rows: list[dict] = []
        # 最近解析的主页任务 (sec_uid, nickname)
        self._last_home: tuple[str, str] | None = None
        # 视频库当前选中加载的账号集合（行选中顺序即加载顺序）
        self._library_sec_uids: list[str] = []
        # 视频库分页：_library_rows 是全量数据，_library_view 是过滤+排序后的可见行，
        # 表格只画 _library_page 这一页的控件（10 万条也不会堆出 70 万个单元格）。
        self._library_view: list[dict] = []
        self._library_page: int = 0
        self._library_page_size: int = 200
        self._library_kw: str = ""
        self._library_sort_col: int = 2
        self._library_sort_desc: bool = True
        self._library_rendering: bool = False
        # 账号库复选框勾选集合（仅供「检查勾选/下载新作品」，不控制视频库）
        self._account_checked: list[str] = []
        # 数据导入导出后台线程（同时只允许一个任务）
        self._transfer_thread: QThread | None = None
        self._transfer_worker: TransferWorker | None = None
        self._transfer_action: str = ""

        self._build_ui()
        self._restore_auto_download()
        self._log("就绪。粘贴抖音链接（支持多条，每行一条）后点击「解析」")
        self._refresh_accounts_table()
        self._refresh_library_table()

        # 安全策略：启动时不自动检查账号（避免每次启动立即批量拉取多个主页，最易触发风控）。
        # 需要时在「账号库」页点击「检查全部」手动触发。
        # 原自动逻辑：QTimer.singleShot(1500, self.manager.check_all_accounts)
        self._last_parse_at = 0.0
        self._last_add_library_at = 0.0

        # 空闲自动检测：软件空闲时按 2~5 分钟随机间隔串行检测账号库新作品（防风控节流）
        self.manager.start_auto_check()

    # ---------------- UI 构建 ----------------

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        # 顶部：链接输入 + 解析
        top = QHBoxLayout()
        self.link_edit = QPlainTextEdit()
        self.link_edit.setPlaceholderText(
            "粘贴抖音分享链接，支持多条（每行一条）\n"
            "支持：主页链接 / 单个视频 / 合集 / v.douyin.com 短链 / 分享口令文本"
        )
        self.link_edit.setFixedHeight(80)
        top.addWidget(self.link_edit, 1)

        btn_col = QVBoxLayout()
        self.parse_btn = QPushButton("解析")
        self.parse_btn.setFixedWidth(100)
        self.parse_btn.clicked.connect(self._on_parse)
        btn_col.addWidget(self.parse_btn)

        # 登录入口：点击打开内置浏览器扫码登录（未登录时解析易被 403 风控）
        self.cookie_btn = QPushButton("扫码登录")
        self.cookie_btn.setFixedWidth(100)
        self.cookie_btn.clicked.connect(self._open_cookie_tab)
        btn_col.addWidget(self.cookie_btn)
        btn_col.addStretch(1)
        top.addLayout(btn_col)
        root.addLayout(top)

        # 主体：主标签页 + 右侧设置
        splitter = QSplitter(Qt.Horizontal)

        main_tabs = QTabWidget()
        main_tabs.addTab(self._build_download_tab(), "下载")
        main_tabs.addTab(self._build_accounts_tab(), "账号库")
        main_tabs.addTab(self._build_library_tab(), "视频库")
        splitter.addWidget(main_tabs)

        # 右侧设置面板
        self.settings_tab = QTabWidget()
        self.settings_tab.setFixedWidth(300)
        self.settings_tab.addTab(self._build_basic_tab(), "基础")
        self.settings_tab.addTab(self._build_cookie_tab(), "Cookie")
        self.settings_tab.addTab(self._build_data_tab(), "数据管理")
        self.settings_tab.addTab(self._build_about_tab(), "关于")
        splitter.addWidget(self.settings_tab)
        splitter.setSizes([880, 300])
        root.addWidget(splitter, 3)

        # 底部：控制按钮 + 日志
        bottom = QVBoxLayout()
        controls = QHBoxLayout()
        self.start_btn = QPushButton("开始下载")
        self.pause_btn = QPushButton("暂停")
        self.resume_btn = QPushButton("继续")
        self.stop_btn = QPushButton("停止")
        self.start_btn.clicked.connect(self._on_start)
        self.pause_btn.clicked.connect(self.manager.pause)
        self.resume_btn.clicked.connect(self.manager.resume)
        self.stop_btn.clicked.connect(self.manager.stop)
        for b in (self.start_btn, self.pause_btn, self.resume_btn, self.stop_btn):
            controls.addWidget(b)
        # 自动下载开关放在下载控制按钮最后：检查发现新作品 → 拉详情 → 直接开始下载
        self.auto_dl_btn = QPushButton("自动下载：关")
        self.auto_dl_btn.setCheckable(True)
        self.auto_dl_btn.setToolTip(
            "开启后：自动检测或「检查全部/检查勾选」发现新作品时，自动拉取详情、"
            "加入下载列表并立即开始下载。\n"
            "已注销/被平台重置的账号不参与检测，需复查请勾选后手动检查。"
        )
        self.auto_dl_btn.toggled.connect(self._on_auto_download_toggled)
        controls.addWidget(self.auto_dl_btn)
        controls.addStretch(1)
        bottom.addLayout(controls)

        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(150)
        font = QFont("Microsoft YaHei UI", 9)
        self.log_view.setFont(font)
        bottom.addWidget(self.log_view)
        root.addLayout(bottom, 2)

    # ---------------- 下载标签页 ----------------

    def _build_download_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["下载", "账号", "类型", "标题", "状态", "进度"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        apply_table_style(self.table)
        restore_column_widths(self.table, "download")  # 列宽可拖动，自动持久化
        lay.addWidget(self.table)

        op = QHBoxLayout()
        self.check_all_btn = QPushButton("全选")
        self.uncheck_btn = QPushButton("全不选")
        self.clear_btn = QPushButton("清空列表")
        self.open_dir_btn = QPushButton("打开下载目录")
        self.check_all_btn.clicked.connect(lambda: self._set_all_checked(True))
        self.uncheck_btn.clicked.connect(lambda: self._set_all_checked(False))
        self.clear_btn.clicked.connect(self._clear_table)
        self.open_dir_btn.clicked.connect(self._open_download_dir)
        for b in (self.check_all_btn, self.uncheck_btn, self.clear_btn, self.open_dir_btn):
            op.addWidget(b)
        op.addStretch(1)
        lay.addLayout(op)
        return w

    # ---------------- 账号库标签页 ----------------

    def _build_accounts_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        tip = QLabel("收藏关注的主页账号后，启动时自动检查新作品；解析主页链接后可直接「收藏当前账号」。\n选中账号行（支持 Ctrl/Shift 多选），「视频库」立即显示该账号已下载的 U 盘视频；双击账号行在浏览器打开其抖音主页。\n「单视频（本地）」双击打开本地单视频文件夹；复选框仅用于「检查勾选 / 下载新作品」的范围，不影响视频库显示。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color: #666; font-size: 12px;")
        lay.addWidget(tip)

        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("搜索："))
        self.accounts_search = QLineEdit()
        self.accounts_search.setPlaceholderText("搜索昵称 / 抖音号 / 短数字号 / 注销重置 / 作品总数 / 已拉条数 / 网端图文 / 网端失效 / 本地视频 / 新作品 / 粉丝 / 获赞 / 检查时间 / 账号ID…")
        self.accounts_search.textChanged.connect(self._apply_account_filter)
        search_row.addWidget(self.accounts_search, 1)
        lay.addLayout(search_row)

        self.accounts_table = QTableWidget(0, 14)
        self.accounts_table.setHorizontalHeaderLabels([
            "选择", "昵称", "抖音号", "短数字号", "注销/平台重置", "作品总数",
            "网端作品", "网端图文", "网端失效", "本地视频", "新作品", "粉丝",
            "获赞", "上次检查",
        ])
        self.accounts_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.accounts_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        apply_table_style(self.accounts_table)
        # 账号库排序自己接管：Qt 内置排序无法把某一行固定在末尾，
        # 而「单视频（本地）」需要永远置底。点击表头 → 记录列/方向 → 重建表格。
        self._account_sort_col = -1          # -1 = 不排序，保持库内顺序
        self._account_sort_order = Qt.AscendingOrder
        self.accounts_table.verticalHeader().setVisible(False)
        header = self.accounts_table.horizontalHeader()
        restore_column_widths(self.accounts_table, "accounts")  # 列宽可拖动，自动持久化
        header.setSortIndicatorShown(True)
        header.setSortIndicator(-1, Qt.AscendingOrder)
        header.sectionClicked.connect(self._on_account_header_clicked)
        self.accounts_table.itemChanged.connect(self._on_account_check_changed)
        self.accounts_table.itemSelectionChanged.connect(self._on_account_selection_changed)
        self.accounts_table.cellDoubleClicked.connect(self._on_account_double_clicked)
        lay.addWidget(self.accounts_table)

        row = QHBoxLayout()
        self.fav_btn = QPushButton("收藏当前账号")
        self.check_accounts_btn = QPushButton("检查全部")
        check_checked_btn = QPushButton("检查勾选")
        backfill_uid_btn = QPushButton("补全资料")
        self.dl_new_btn = QPushButton("下载新作品")
        self.del_account_btn = QPushButton("删除账号")
        check_all_acc_btn = QPushButton("勾选全部")
        uncheck_all_acc_btn = QPushButton("清空勾选")
        self.fav_btn.clicked.connect(self._fav_current_account)
        self.check_accounts_btn.clicked.connect(self._check_all_accounts)
        check_checked_btn.clicked.connect(self._check_checked_accounts)
        backfill_uid_btn.setToolTip(
            "补全账号资料：抖音号、粉丝、获赞、IP 属地。\n"
            "每个账号只发 1 次轻量资料请求（不拉主页），已齐全的会自动跳过，可随时中断再点。"
        )
        backfill_uid_btn.clicked.connect(self.manager.backfill_unique_ids)
        self.dl_new_btn.clicked.connect(self._download_selected_new)
        self.del_account_btn.clicked.connect(self._delete_selected_account)
        check_all_acc_btn.clicked.connect(self._check_all_account_rows)
        uncheck_all_acc_btn.clicked.connect(self._uncheck_all_account_rows)
        for b in (self.fav_btn, self.check_accounts_btn, check_checked_btn, backfill_uid_btn,
                  self.dl_new_btn, self.del_account_btn, check_all_acc_btn, uncheck_all_acc_btn):
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)

        self.accounts_stat = QLabel()
        lay.addWidget(self.accounts_stat)
        return w

    # ---------------- 视频库标签页 ----------------

    def _build_library_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("搜索："))
        self.library_search = QLineEdit()
        self.library_search.setPlaceholderText("搜索标题 / 状态 / 本地 / 保存路径 / 作者…")
        self.library_search.textChanged.connect(self._apply_library_filter)
        search_row.addWidget(self.library_search, 1)
        lay.addLayout(search_row)

        self.library_table = QTableWidget(0, 7)
        self.library_table.setHorizontalHeaderLabels([
            "下载", "标题", "发布时间", "大小", "状态", "本地", "保存路径",
        ])
        self.library_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.library_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        apply_table_style(self.library_table)
        # 分页渲染：排序放在数据层做（表格自排会打乱分页），表头点击由我们接管
        self.library_table.setSortingEnabled(False)
        self.library_table.verticalHeader().setVisible(False)
        header = self.library_table.horizontalHeader()
        restore_column_widths(self.library_table, "library")  # 列宽可拖动，自动持久化
        header.setSortIndicatorShown(True)
        header.sectionClicked.connect(self._on_library_header_clicked)
        self.library_table.itemChanged.connect(self._on_library_item_changed)
        self.library_table.cellDoubleClicked.connect(self._on_library_double_clicked)
        lay.addWidget(self.library_table)

        # 翻页条：控件数量恒定，库再大也只画一页
        page_row = QHBoxLayout()
        self.library_prev_btn = QPushButton("上一页")
        self.library_next_btn = QPushButton("下一页")
        self.library_page_label = QLabel("—")
        self.library_page_size = QComboBox()
        for n in (100, 200, 500, 1000):
            self.library_page_size.addItem(f"每页 {n} 条", n)
        self.library_page_size.setCurrentIndex(1)
        self.library_prev_btn.clicked.connect(
            lambda: self._goto_library_page(self._library_page - 1)
        )
        self.library_next_btn.clicked.connect(
            lambda: self._goto_library_page(self._library_page + 1)
        )
        self.library_page_size.currentIndexChanged.connect(self._on_library_page_size_changed)
        page_row.addWidget(self.library_prev_btn)
        page_row.addWidget(self.library_next_btn)
        page_row.addWidget(self.library_page_label, 1)
        page_row.addWidget(self.library_page_size)
        lay.addLayout(page_row)

        # 搜索防抖：10 万条重排一次约 0.2 秒，输入期间不逐键重算，停手 220ms 再跑
        self._library_filter_timer = QTimer(self)
        self._library_filter_timer.setSingleShot(True)
        self._library_filter_timer.timeout.connect(self._apply_library_filter_now)

        row = QHBoxLayout()
        dl_checked_btn = QPushButton("添加")
        open_btn = QPushButton("打开所在文件夹")
        del_btn = QPushButton("删除文件+记录")
        miss_btn = QPushButton("检测缺失")
        refresh_btn = QPushButton("刷新")
        dl_checked_btn.clicked.connect(self._add_checked_library)
        select_all_btn = QPushButton("全选")
        unselect_all_btn = QPushButton("全不选")
        select_all_btn.clicked.connect(self._select_all_library)
        unselect_all_btn.clicked.connect(self._unselect_all_library)
        open_btn.clicked.connect(self._open_selected_library)
        del_btn.clicked.connect(self._delete_selected_library)
        miss_btn.clicked.connect(self._detect_missing)
        refresh_btn.clicked.connect(self._refresh_library_table)
        for b in (dl_checked_btn, select_all_btn, unselect_all_btn, open_btn, del_btn, miss_btn, refresh_btn):
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)

        self.library_stat = QLabel()
        lay.addWidget(self.library_stat)
        return w

    # ---------------- 设置标签页 ----------------

    def _build_basic_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        lay.addWidget(QLabel("数据目录（便携，随程序移动）"))
        data_dir = QLabel(str(CONFIG_DIR))
        data_dir.setWordWrap(True)
        data_dir.setStyleSheet("color: #666; font-size: 11px;")
        lay.addWidget(data_dir)

        lay.addSpacing(8)
        lay.addWidget(QLabel("下载目录"))
        dir_row = QHBoxLayout()
        self.dir_edit = QLineEdit(str(config.get("download_dir")))
        browse = QPushButton("浏览")
        browse.clicked.connect(self._choose_dir)
        dir_row.addWidget(self.dir_edit, 1)
        dir_row.addWidget(browse)
        lay.addLayout(dir_row)

        lay.addWidget(QLabel("并发下载数"))
        self.concurrency_spin = QSpinBox()
        self.concurrency_spin.setRange(1, 5)
        self.concurrency_spin.setValue(int(config.get("concurrency") or 3))
        lay.addWidget(self.concurrency_spin)

        self.watermark_check = QCheckBox("保留水印（默认去水印）")
        self.watermark_check.setChecked(bool(config.get("use_watermark")))
        lay.addWidget(self.watermark_check)

        self.retry_spin_box = QSpinBox()
        self.retry_spin_box.setRange(0, 5)
        self.retry_spin_box.setValue(int(config.get("max_retry") or 3))
        retry_row = QHBoxLayout()
        retry_row.addWidget(QLabel("失败重试次数"))
        retry_row.addWidget(self.retry_spin_box)
        lay.addLayout(retry_row)

        save = QPushButton("保存设置")
        save.clicked.connect(self._save_settings)
        lay.addWidget(save)
        lay.addStretch(1)
        return w

    def _build_cookie_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        # 登录状态提示：未登录时醒目提示（解析易被 403 风控）
        self.cookie_status = QLabel()
        self.cookie_status.setWordWrap(True)
        lay.addWidget(self.cookie_status)

        tip = QLabel(
            "获取方式：电脑浏览器登录抖音网页版后，按 F12 打开开发者工具 → "
            "网络面板 → 刷新页面 → 任选一个 douyin.com 请求 → "
            "复制请求头中的 Cookie 完整值，粘贴到下方并保存。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color: #666; font-size: 12px;")
        lay.addWidget(tip)

        self.cookie_edit = QPlainTextEdit()
        self.cookie_edit.setPlaceholderText("粘贴 Cookie ...")
        self.cookie_edit.setPlainText(config.load_cookie())
        lay.addWidget(self.cookie_edit, 1)

        row = QHBoxLayout()
        save_btn = QPushButton("保存 Cookie")
        clear_btn = QPushButton("清空")
        save_btn.clicked.connect(self._save_cookie)
        clear_btn.clicked.connect(self._clear_cookie)
        row.addWidget(save_btn)
        row.addWidget(clear_btn)
        lay.addLayout(row)
        self._refresh_cookie_status()
        return w

    def _refresh_cookie_status(self) -> None:
        """刷新 Cookie 登录状态提示。"""
        cookie = config.load_cookie()
        if cookie:
            if not has_uifid(parse_cookie(cookie)):
                # 登录窗口旧版只存了 sessionid 等少量字段，缺 UIFID 时接口签名直接失败，
                # 表现是「所有链接都解析不出来」，必须点出来让人重登一次。
                self.cookie_status.setText(
                    "状态：Cookie 不完整（缺少 UIFID 签名凭据），解析会失败。请点「扫码登录」重新登录。"
                )
                self.cookie_status.setStyleSheet("color: #d93025; font-size: 12px; font-weight: bold;")
                return
            self.cookie_status.setText("状态：已配置 Cookie，可正常解析（若仍 403 请重新导入最新 Cookie）")
            self.cookie_status.setStyleSheet("color: #188038; font-size: 12px; font-weight: bold;")
        else:
            self.cookie_status.setText("状态：未登录。不导入 Cookie 解析时极易触发风控（HTTP 403），强烈建议先导入。")
            self.cookie_status.setStyleSheet("color: #d93025; font-size: 12px; font-weight: bold;")

    def _build_data_tab(self) -> QWidget:
        """数据管理页：账号库 / 视频库 / 缓存 / 设置 的导出与恢复。"""
        w = QWidget()
        lay = QVBoxLayout(w)

        lay.addWidget(QLabel("全部数据备份 / 恢复"))
        self.data_stat = QLabel()
        self.data_stat.setWordWrap(True)
        self.data_stat.setStyleSheet("color: #666; font-size: 11px;")
        lay.addWidget(self.data_stat)

        stat_row = QHBoxLayout()
        refresh_stat = QPushButton("刷新统计")
        refresh_stat.clicked.connect(self._refresh_data_stat)
        open_backups = QPushButton("打开备份目录")
        open_backups.clicked.connect(self._open_backup_dir)
        stat_row.addWidget(refresh_stat)
        stat_row.addWidget(open_backups)
        lay.addLayout(stat_row)

        lay.addSpacing(6)
        lay.addWidget(QLabel("导出内容"))
        self.backup_cookie_check = QCheckBox("包含 Cookie（登录凭证）")
        self.backup_cookie_check.setChecked(True)
        self.backup_videos_check = QCheckBox("包含视频文件本体（88 GB，耗时很长）")
        lay.addWidget(self.backup_cookie_check)
        lay.addWidget(self.backup_videos_check)

        self.export_data_btn = QPushButton("导出全部数据…")
        self.export_data_btn.clicked.connect(self._on_export_data)
        self.import_data_btn = QPushButton("从备份导入…")
        self.import_data_btn.clicked.connect(self._on_import_data)
        lay.addWidget(self.export_data_btn)
        lay.addWidget(self.import_data_btn)

        lay.addSpacing(6)
        lay.addWidget(QLabel("导入时恢复"))
        self.restore_config_check = QCheckBox("软件设置")
        self.restore_config_check.setChecked(True)
        self.restore_cookie_check = QCheckBox("Cookie")
        self.restore_cookie_check.setChecked(True)
        self.restore_videos_check = QCheckBox("备份内的视频文件")
        self.restore_videos_check.setChecked(True)
        self.relink_after_import_check = QCheckBox("导入后重连本地视频 / 补全账号归属")
        self.relink_after_import_check.setChecked(True)
        lay.addWidget(self.restore_config_check)
        lay.addWidget(self.restore_cookie_check)
        lay.addWidget(self.restore_videos_check)
        lay.addWidget(self.relink_after_import_check)

        tip = QLabel(
            "备份包含：账号库、视频库全部下载记录、主页缓存、设置、视频库索引。\n"
            "视频文件本体默认不打包；导入后会自动扫描本地视频库，把记录重新关联到实际文件。\n"
            "导入前自动生成当前数据的回滚备份，出问题可用回滚包再导回来。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color: #888; font-size: 11px;")
        lay.addWidget(tip)
        lay.addStretch(1)
        self._refresh_data_stat()
        return w

    def _refresh_data_stat(self) -> None:
        """刷新数据概览（只读库文件，不扫描磁盘）。"""
        lib = self.manager.library
        cache_count = len(_read_cache_count(CONFIG_DIR / "home_cache.json"))
        backup_dir = Path(CONFIG_DIR) / "backups"
        backups = len(list(backup_dir.glob("*.zip"))) if backup_dir.is_dir() else 0
        self.data_stat.setText(
            f"账号 {lib.account_count()} 个 · 视频记录 {lib.downloaded_count()} 条\n"
            f"主页缓存 {cache_count} 个账号 · 现有备份 {backups} 个"
        )

    def _open_backup_dir(self) -> None:
        target = Path(CONFIG_DIR) / "backups"
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))

    # ---------------- 数据导入导出 ----------------

    def _start_transfer(self, task_fn, action: str) -> None:
        """在后台线程执行导出/导入，期间禁用按钮防止并发写库。"""
        if self._transfer_thread is not None and self._transfer_thread.isRunning():
            QMessageBox.information(self, "请稍候", "上一个数据操作还在进行中。")
            return
        self._transfer_action = action
        self.export_data_btn.setEnabled(False)
        self.import_data_btn.setEnabled(False)

        thread = QThread(self)
        worker = TransferWorker(task_fn)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_transfer_progress)
        worker.finished.connect(self._on_transfer_done)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        self._transfer_thread = thread
        self._transfer_worker = worker
        thread.start()

    def _on_transfer_progress(self, message: str) -> None:
        self._log(message)
        self.data_stat.setText(message[:70])

    def _on_transfer_done(self, ok: bool, message: str, info: dict) -> None:
        self.export_data_btn.setEnabled(True)
        self.import_data_btn.setEnabled(True)
        self._log(message)
        if not ok:
            QMessageBox.critical(self, f"{self._transfer_action}失败", message)
            if self._transfer_action == "导入":
                self.manager.start_auto_check()
            return

        if self._transfer_action == "导入":
            # 磁盘库已换，内存里的单例必须同步重载，否则界面和磁盘不一致
            self.manager.reload_data()
            self.dir_edit.setText(str(config.get("download_dir")))
            self.concurrency_spin.setValue(int(config.get("concurrency") or 3))
            self.watermark_check.setChecked(bool(config.get("use_watermark")))
            self.retry_spin_box.setValue(int(config.get("max_retry") or 3))
            if self.restore_cookie_check.isChecked():
                self.cookie_edit.setPlainText(config.load_cookie())
            self._refresh_cookie_status()
            self._library_rows = []
            self._library_sec_uids = []
            self._clear_table()
            self._refresh_accounts_table()
            self._refresh_library_table()
            self._log("账号库 / 视频库已切换到备份数据；请重新选中账号加载视频库")
            self.manager.start_auto_check()
        self._refresh_data_stat()
        QMessageBox.information(self, f"{self._transfer_action}完成", message)

    def _on_export_data(self) -> None:
        include_videos = self.backup_videos_check.isChecked()
        if include_videos:
            reply = QMessageBox.question(
                self, "确认包含视频文件",
                "当前视频库约 3.7 万个文件、88 GB。连同视频文件一起导出会非常慢，"
                "且压缩包体积接近原大小。\n\n一般迁移只需要数据库（视频文件直接拷贝硬盘即可）。"
                "确定要包含视频文件吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        default = str(Path(CONFIG_DIR) / "backups" / f"数据备份_{time.strftime('%Y%m%d_%H%M%S')}.zip")
        path, _ = QFileDialog.getSaveFileName(self, "导出全部数据", default, "zip 备份文件 (*.zip)")
        if not path:
            return
        include_cookie = self.backup_cookie_check.isChecked()

        def task(progress):
            result = export_backup(
                path,
                include_cookie=include_cookie,
                include_videos=include_videos,
                progress=progress,
                note="从软件界面导出",
            )
            counts = result["counts"]
            message = (
                f"已导出：账号 {counts['accounts']} 个、视频记录 {counts['downloaded']} 条、"
                f"视频文件 {counts['video_files']} 个\n"
                f"文件：{result['path']}\n"
                f"大小：{_fmt_size(result['size'])}，耗时 {result['elapsed']} 秒"
            )
            return message, result

        self._start_transfer(task, "导出")

    def _on_import_data(self) -> None:
        if self.manager.is_busy():
            QMessageBox.warning(self, "任务进行中", "正在下载 / 解析 / 检查账号，请等任务结束后再导入数据。")
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "选择备份文件", str(Path(CONFIG_DIR) / "backups"), "zip 备份文件 (*.zip)"
        )
        if not path:
            return
        try:
            summary = inspect_backup(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "备份文件无效", str(exc))
            return

        counts = summary.get("counts") or {}
        includes = summary.get("includes") or {}
        detail = (
            f"备份时间：{summary.get('exported_at', '未知')}\n"
            f"账号 {counts.get('accounts', 0)} 个 · 视频记录 {counts.get('downloaded', 0)} 条\n"
            f"包含 Cookie：{'是' if includes.get('cookie') else '否'} · "
            f"包含视频文件：{'是' if summary.get('has_videos') else '否'}\n"
            f"文件大小：{_fmt_size(summary.get('size', 0))}\n\n"
            "导入会覆盖当前账号库、视频库记录、主页缓存和设置（按右侧勾选恢复）。\n"
            "覆盖前会自动生成当前数据的回滚备份，可随时再导回来。\n"
            f"导入后{'会' if self.relink_after_import_check.isChecked() else '不会'}"
            "扫描本地视频库，重连视频文件并补全账号归属。\n\n"
            "确定继续吗？"
        )
        reply = QMessageBox.warning(
            self, "导入数据确认", detail, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return
        self.manager.stop_auto_check()

        restore_config = self.restore_config_check.isChecked()
        restore_cookie = self.restore_cookie_check.isChecked()
        restore_videos = self.restore_videos_check.isChecked()
        relink_after = self.relink_after_import_check.isChecked()

        def task(progress):
            result = import_backup(
                path,
                restore_config=restore_config,
                restore_cookie=restore_cookie,
                restore_videos=restore_videos,
                progress=progress,
            )
            message = (
                f"导入完成：恢复 {len(result['restored'])} 个数据文件，"
                f"视频新增 {result['videos_restored']} 个 / 跳过 {result['videos_skipped']} 个\n"
                f"回滚备份：{result['rollback']}\n耗时 {result['elapsed']} 秒"
            )
            if relink_after:
                progress("正在扫描本地视频库，重新关联视频与账号…")
                relink = relink_local_videos(progress=progress)
                result["relink"] = relink
                message += (
                    f"\n本地关联：扫描 {relink['scanned']} 个视频，"
                    f"重连 {relink['relinked']} 条失效记录，"
                    f"补全 {relink['aliases_added']} 个作者归属"
                )
            return message, result

        self._start_transfer(task, "导入")

    def _build_about_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        info = QLabel(
            "抖音批量下载工具 v2.0\n\n"
            "· 纯 Python 自研解析（requests + A-Bogus + x-secsdk 双签名）\n"
            "· 支持主页作品 / 视频合集 / 单个视频 / 任意分享链接\n"
            "· 内置浏览器扫码登录，自动保存 Cookie\n"
            "· 默认去水印下载（playwm → play）\n"
            "· 多线程并发 + 断点续传 + 失败重试\n"
            "· 账号库：收藏账号、启动检查新作品、增量下载零重下\n"
            "· 视频库：已下载视频集中维护、缺失检测\n\n"
            "数据目录：exe 旁 DouyinDownloader_Data\\（config/cookie/日志/账号库）\n"
            "保存结构：下载目录/账号名/标题.mp4（主页作品直接放账号目录下；\n"
            "合集、单视频各带一层子目录）\n\n"
            "仅供个人学习研究使用。"
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #444; font-size: 12px;")
        lay.addWidget(info)
        lay.addStretch(1)
        return w

    # ---------------- 事件处理 ----------------

    def _on_task_event(self, event: TaskEvent) -> None:
        if event.type == "log":
            self._log(event.message)
        elif event.type == "task_added":
            self._append_task_rows(event.payload)
        elif event.type == "item_updated":
            self._update_item(event.payload)
        elif event.type == "task_updated":
            pass
        elif event.type == "parse_failed":
            self._log(f"解析失败: {event.message}")
        elif event.type == "accounts_updated":
            self._refresh_accounts_table()
        elif event.type == "videos_updated":
            # 下载进行中挂起视频库自动刷新：避免翻页请求与下载并发触发 HTTP 444 风控，
            # 等 download_finished 统一刷新一次
            if not self.manager.is_downloading():
                self._refresh_library_table()
        elif event.type == "library_loaded":
            self._render_library_videos(event.payload or {})
        elif event.type == "library_non_video_marked":
            # 图文/无直链作品已持久标记：立即刷新视频库让该行消失，
            # 以后任何刷新/缓存重建都会继续过滤，不会再次出现。
            self._log("已跳过的图文/无视频直链作品已持久标记，视频库同步刷新")
            self._refresh_library_table()
        elif event.type == "download_finished":
            payload = event.payload or {}
            succ = payload.get("success", 0)
            fail = payload.get("failed", 0)
            incomplete_ids = payload.get("incomplete_ids") or []
            # 只清除"本次已处理完"的条目行：用户刚从视频库勾选加入、还没点
            # 「开始下载」的任务必须保留（旧实现 setRowCount(0) 全局清空，出现过
            # "日志说已添加 8 条、下载列表却空白"）。也不能按任务整批保留——
            # 任务解析未拉完时，已成功的行必须照样清掉，否则下载全成功列表仍在。
            finished = {
                (str(tid), str(aid))
                for tid, aid in (payload.get("finished_items") or [])
            }
            if finished:
                removed = self._remove_item_rows(finished)
            else:
                # 没有条目级信息时退回按任务清除已完成任务的整批行
                done_ids = set(payload.get("task_ids") or []) - set(incomplete_ids)
                removed = self._remove_task_rows(done_ids)
            remaining = sum(len(rows) for rows in self._task_rows.values())
            if incomplete_ids:
                self._log(
                    f"⚠️ {len(incomplete_ids)} 个任务解析未拉完：本次只处理了已拉取到的作品，"
                    "还有剩余作品未拉取，可稍后重新解析同一链接继续。"
                )
            if remaining:
                self._log(
                    f"下载已结束：成功 {succ} 条，失败 {fail} 条；"
                    f"已清除本次完成的 {removed} 条，下载列表保留 {remaining} 条待下载任务"
                )
            else:
                self._log(f"下载任务全部完成：成功 {succ} 条，失败 {fail} 条；下载列表已自动清空")
            # 失败原因汇总：让用户一眼看出是直链过期还是网络/磁盘问题
            for reason, count in (payload.get("fail_reasons") or {}).items():
                self._log(f"失败原因：{reason} × {count} 条")
            # 列表清空后再提示：账号本来就在账号库，本次没有可下的新作品，
            # 作品都已在视频库，避免用户以为"清空了却什么都没下"是出错。
            for name in payload.get("existing_account_skips") or []:
                self._log(f"{name}：已存在账号，本次下载跳过，请在视频库检查新作品")
            self._refresh_library_table()
        elif event.type == "check_done":
            self._log(event.message)
        elif event.type == "unique_id_backfill_done":
            self._log(event.message)
            self._refresh_accounts_table()

    def _append_task_rows(self, task) -> None:
        """任务解析完成后把视频条目插入表格。"""
        rows: list[int] = []
        for item in task.items:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self._row_index[(item.task_id, item.aweme_id)] = row
            rows.append(row)

            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            check.setCheckState(Qt.Checked)
            # 携带任务归属，下载完成后据此精确删行、重建索引
            check.setData(Qt.UserRole, (task.task_id, item.aweme_id))
            self.table.setItem(row, 0, check)

            type_name = task.parse_result.item_type.value
            self.table.setItem(row, 1, QTableWidgetItem(item.author or task.parse_result.group_name))
            self.table.setItem(row, 2, QTableWidgetItem(type_name))
            self.table.setItem(row, 3, QTableWidgetItem(item.title))
            self.table.setItem(row, 4, QTableWidgetItem(item.status.value))
            progress = QProgressBar()
            progress.setRange(0, 100)
            progress.setValue(0)
            self.table.setCellWidget(row, 5, progress)
        self._task_rows[task.task_id] = rows

        # 解析主页成功后自动加入账号库（幂等：已在库则不重复添加）
        if task.parse_result.item_type == ItemType.HOME_POSTS and task.parse_result.key:
            sec_uid, nickname = task.parse_result.key, task.parse_result.nickname
            self._last_home = (sec_uid, nickname)
            if self.manager.library.add_account(sec_uid, nickname):
                self._log(f"账号库已自动添加: {nickname}")
                self._refresh_accounts_table()
        self._log(f"已加入表格 {len(rows)} 条: {task.parse_result.group_name}")

    def _remove_item_rows(self, keys: set[tuple[str, str]]) -> int:
        """按 (task_id, aweme_id) 精确移除本次已处理完的行。

        比按任务整批删除更细：解析未拉完的任务里，成功/失败/跳过的行要清掉，
        未处理的行（暂停/停止时仍是"等待/下载中"）保留，供下次继续下载。
        全部条目都处理完时列表自然清空，不会出现"下载结束列表还留着旧行"。
        """
        if not keys:
            return 0
        rows_to_remove = [self._row_index[k] for k in keys if k in self._row_index]
        for row in sorted(set(rows_to_remove), reverse=True):
            if 0 <= row < self.table.rowCount():
                self.table.removeRow(row)
        # 行号变化后重建两个索引
        self._row_index.clear()
        self._task_rows.clear()
        for row in range(self.table.rowCount()):
            check = self.table.item(row, 0)
            key = check.data(Qt.UserRole) if check else None
            if isinstance(key, tuple) and len(key) == 2:
                tid, aid = key
                self._row_index[(tid, aid)] = row
                self._task_rows.setdefault(tid, []).append(row)
        return len(set(rows_to_remove))

    def _remove_task_rows(self, task_ids: set[str]) -> int:
        """只移除指定任务的行，保留其他任务（含刚加入尚未开始的任务）。

        下载完成时按 task_ids 精确清除，不再 setRowCount(0) 全表清空。
        """
        if not task_ids:
            return 0
        rows_to_remove = [
            row for tid, rows in self._task_rows.items() if tid in task_ids for row in rows
        ]
        for row in sorted(set(rows_to_remove), reverse=True):
            if 0 <= row < self.table.rowCount():
                self.table.removeRow(row)
        # 行号变化后重建两个索引
        self._row_index.clear()
        self._task_rows.clear()
        for row in range(self.table.rowCount()):
            check = self.table.item(row, 0)
            key = check.data(Qt.UserRole) if check else None
            if isinstance(key, tuple) and len(key) == 2:
                tid, aid = key
                self._row_index[(tid, aid)] = row
                self._task_rows.setdefault(tid, []).append(row)
        return len(set(rows_to_remove))

    def _update_item(self, item: VideoItem) -> None:
        key = (item.task_id, item.aweme_id)
        row = self._row_index.get(key)
        if row is None:
            return
        status_item = self.table.item(row, 4)
        if status_item:
            status_item.setText(item.status.value)
            if item.status == TaskStatus.SKIPPED:
                status_item.setForeground(Qt.gray)
        progress = self.table.cellWidget(row, 5)
        if isinstance(progress, QProgressBar):
            progress.setValue(int(item.progress))

    # ---------------- 账号库操作 ----------------

    def _refresh_accounts_table(self) -> None:
        """重建账号库表格：恢复复选框与行选中状态；选中集合变化时联动刷新视频库。"""
        # 表头可排序，排序会重排行号：复选框状态必须按行内 sec_uid 读取，
        # 不能用旧的 sec_uid->row 映射，否则重建后勾选会错位。
        prev_checked: dict[str, object] = {}
        for row in range(self.accounts_table.rowCount()):
            cell = self.accounts_table.item(row, 0)
            if cell is None:
                continue
            uid = cell.data(Qt.UserRole)
            if uid:
                prev_checked[uid] = cell.checkState()
        prev_selected = set(self._library_sec_uids)
        self.accounts_table.blockSignals(True)
        self.accounts_table.setRowCount(0)
        self._accounts_rows.clear()
        # 自行排序：「单视频（本地）」恒置底，其余按当前表头列/方向。
        accounts = self._sort_accounts(self.manager.library.all_accounts())
        nick_counts = self.manager.library.nickname_counts()
        # 一次性算出所有账号的本地作品：逐账号调 downloaded_for_account 是 O(账号×记录)，
        # 实测 207 账号 × 3.5 万条要 20 多秒，这里降到一次全表扫描（约 0.1 秒）。
        # 取 ID 列表而不只是数量：账号库「网端失效」要和视频库橙色行按 ID 去重对齐。
        ownership = self.manager.library.ownership_index()
        for sec_uid, acc in accounts:
            row = self.accounts_table.rowCount()
            self.accounts_table.insertRow(row)
            self._accounts_rows[sec_uid] = row
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            check.setCheckState(prev_checked.get(sec_uid, Qt.Unchecked))
            check.setData(Qt.UserRole, sec_uid)
            self.accounts_table.setItem(row, 0, check)
            nick = (self.manager.library.display_name(sec_uid, nick_counts)
                    or f"用户_{sec_uid[-8:]}")
            nick_item = QTableWidgetItem(nick)
            if nick != (acc.get("nickname") or ""):
                # 昵称重名（两个不同账号改成同一个名字）：显示名追加目录名区分，
                # 悬停可看 sec_uid 与真实昵称，避免误以为是同一个号。
                nick_item.setToolTip(
                    f"网端昵称：{acc.get('nickname') or ''}\n"
                    f"本地目录：{acc.get('dir_name') or acc.get('nickname') or ''}\n"
                    f"sec_uid：{sec_uid}"
                )
            self.accounts_table.setItem(row, 1, nick_item)
            # 列2 抖音号（自定义 unique_id）/ 列3 短数字号（short_id）
            # 主页上的「抖音号」其实有两种：博主自设的（可含字母）与平台分配的
            # 纯数字短ID。设了自设号时主页只显示自设号，短ID 依然存在。旧版把
            # 两者合并成"主页显示的那个"，导致数字短ID 被误当成"号主未设置"。
            local_ids = set(ownership.get(sec_uid) or [])
            vals = self._account_counts(acc, len(local_ids), local_ids)
            orange = QColor("#FF8C00")
            state = (acc.get("profile_state") or "").strip()
            custom_id, short_id = _split_ids(acc)

            uid_item = _SortableItem(custom_id or "未设置")
            uid_item.setData(Qt.UserRole, custom_id)
            if not custom_id:
                uid_item.setForeground(QColor("#999999"))
                if state in ("deleted", "reset"):
                    uid_item.setToolTip(
                        f"该号没有自定义抖音号，且已{'注销' if state == 'deleted' else '被平台重置'}；"
                        "不需再补全。"
                    )
                elif short_id:
                    uid_item.setToolTip(
                        f"该号未设自定义抖音号，主页显示的是数字短ID {short_id}（见「短数字号」列）"
                    )
                else:
                    uid_item.setToolTip(
                        "尚未取到自定义抖音号。点一次「检查账号」会自动补上，"
                        "或点「补全资料」批量补齐"
                    )
            else:
                uid_item.setToolTip(
                    f"抖音号：{custom_id}（博主自设，可修改）\n"
                    f"唯一的永久标识仍是 sec_uid：{sec_uid}"
                )
            self.accounts_table.setItem(row, 2, uid_item)

            short_item = _SortableItem(short_id or "-")
            short_item.setData(Qt.UserRole, short_id)
            if not short_id:
                short_item.setForeground(QColor("#999999"))
                short_item.setToolTip(
                    "尚未取到短数字号。这是平台分配的纯数字 ID，与自设抖音号并存，"
                    "点「补全资料」可补齐全部账号"
                )
            else:
                short_item.setToolTip(
                    f"短数字号：{short_id}（平台分配，不可修改）\n"
                    f"与自设抖音号互不冲突，为空表示该号未分配"
                )
            self.accounts_table.setItem(row, 3, short_item)

            # 列4 注销/平台重置：已确认的号直接打标记，不再进入自动检测与补全
            state_text = {"deleted": "注销", "reset": "重置"}.get(state, "")
            state_item = _SortableItem(state_text or "-")
            state_item.setData(Qt.UserRole, state_text)
            if state_text:
                state_item.setForeground(
                    QColor("#D93026") if state == "deleted" else orange
                )
                _msg = (acc.get("profile_state_msg") or "").strip() or (
                    "账号已注销" if state == "deleted" else "账号已被平台重置（昵称变数字ID、作品清零）")
                state_item.setToolTip(
                    f"{_msg}\n已标记：自动检测与「补全资料」会跳过该号。\n"
                    f"如需强制复查，勾选该行后点「检查勾选」。\n"
                    f"本地已下载作品仍保留，可正常查看。"
                )
            else:
                state_item.setForeground(QColor("#999999"))
                state_item.setToolTip(
                    "正常账号。若网端确认已注销或被平台重置，检查时会自动打上标记"
                )
            self.accounts_table.setItem(row, 4, state_item)

            # 列5 作品总数：网端 + 失效 + 本地去重（放最前，先看总量再看拆分）
            total_item = _SortableItem(str(vals["total"]))
            total_item.setData(Qt.UserRole, vals["total"])
            total_item.setToolTip(
                f"去重合计：网端 {vals['remote']}（视频 {vals['remote_video']} + 图文 "
                f"{vals['remote_image'] or 0}）与本地 {vals['local']} 重叠只计一次，"
                f"再加「本地从未下载过」的失效作品 {vals['stale_only']} 条 = {vals['total']}"
            )
            self.accounts_table.setItem(row, 5, total_item)

            # 列6 网端作品：「本次实际拉到的条数 / 主页作品总数」
            # 只显示一个总数看不出漏拉，拼成 60/159 才能一眼发现覆盖率不足。
            fetched_raw = acc.get("last_fetched")
            fetched_n = (int(fetched_raw) if isinstance(fetched_raw, (int, float))
                         else None)
            cov_text = (f"{fetched_n}/{vals['remote']}" if fetched_n is not None
                        else str(vals["remote_video"]))
            video_item = _SortableItem(cov_text)
            video_item.setData(
                Qt.UserRole,
                fetched_n if fetched_n is not None else vals["remote_video"],
            )
            cover_short = (fetched_n is not None and vals["remote"] >= 20
                           and fetched_n < vals["remote"] * 0.95)
            if cover_short:
                video_item.setForeground(orange)
            if float(acc.get("remote_empty_at") or 0) > 0:
                video_item.setToolTip("网端已确认无公开作品（删除/私密），本地副本见「本地视频」列")
            elif fetched_n is None:
                video_item.setToolTip(
                    "尚未做过网端核对，这里显示的是已知作品数。\n"
                    "点开该账号的视频库会拉一次主页，之后显示「已拉到 / 主页总数」"
                )
            elif cover_short:
                video_item.setToolTip(
                    f"本次核对只拉到 {fetched_n} 条，主页作品总数为 {vals['remote']} 条。\n"
                    f"差额 {vals['remote'] - fetched_n} 条多为不可见作品或平台限流，"
                    "可稍后重新核对；橙色即表示覆盖不足"
                )
            else:
                video_item.setToolTip(
                    f"已拉到 {fetched_n} 条 / 主页作品总数 {vals['remote']} 条"
                    f"（视频 {vals['remote_video']}、图文 {vals['remote_image'] or 0}）"
                )
            self.accounts_table.setItem(row, 6, video_item)

            # 列7 网端图文：抖音作品总数里图片集的数量（这类不下载，仅为让统计更准）
            if vals["remote_image"] is None:
                # 升级前没统计过：显示"-"，不凭空造 0（否则会误以为这个号没图文）
                img_item = _SortableItem("-")
                img_item.setData(Qt.UserRole, 0)
                img_item.setToolTip("尚未统计图文数：对该账号点一次「检查账号」后会按主页全量作品统计")
            else:
                img_item = _SortableItem(str(vals["remote_image"]))
                img_item.setData(Qt.UserRole, vals["remote_image"])
                img_item.setToolTip(
                    f"网端作品中有 {vals['remote_image']} 条图文（图片集），不参与下载；"
                    f"与「网端视频」相加 = 网端作品总数 {vals['remote']}"
                )
            self.accounts_table.setItem(row, 7, img_item)

            # 列8 网端失效：网端删除/隐藏的作品数，橙色
            stale_item = _SortableItem(str(vals["stale"]))
            stale_item.setData(Qt.UserRole, vals["stale"])
            if vals["stale"]:
                stale_item.setForeground(orange)
                stale_item.setToolTip("网端已删除或转为不可见的作品数；本地若留有副本仍可播放")
            self.accounts_table.setItem(row, 8, stale_item)

            # 列9 本地视频：本地实际保存数（含网端已删的历史副本）
            local_item = _SortableItem(str(vals["local"]))
            local_item.setData(Qt.UserRole, vals["local"])
            local_item.setToolTip(f"本地实际保存的 {vals['local']} 条作品（含网端已删的副本）")
            self.accounts_table.setItem(row, 9, local_item)

            # 列10 新作品：待下载数，红色
            new_item = _SortableItem(str(vals["new"]))
            new_item.setData(Qt.UserRole, vals["new"])
            if vals["new"]:
                new_item.setForeground(Qt.red)
            self.accounts_table.setItem(row, 10, new_item)

            # 列11 粉丝 / 列12 获赞：主页资料接口随作品数一起返回，用于挑号与看涨跌
            for col, key, label in ((11, "follower_count", "粉丝"),
                                    (12, "total_favorited", "获赞")):
                raw = acc.get(key)
                num = int(raw) if isinstance(raw, (int, float)) else None
                item = _SortableItem(self._fmt_count(num) if num is not None else "-")
                item.setData(Qt.UserRole, num if num is not None else -1)
                if num is None:
                    item.setForeground(QColor("#999999"))
                    item.setToolTip(
                        f"尚未取到{label}数。对该账号点一次「检查账号」，"
                        "或点「补全资料」批量补齐（每个账号 1 次轻量请求）"
                    )
                else:
                    item.setToolTip(f"{label}：{num:,}（主页资料接口返回值）")
                self.accounts_table.setItem(row, col, item)

            # 列13 上次检查
            last = int(acc.get("last_check_at") or 0)
            last_item = _SortableItem(
                datetime.datetime.fromtimestamp(last).strftime("%m-%d %H:%M")
                if last else "未检查"
            )
            last_item.setData(Qt.UserRole, last)  # 时间戳排序；未检查=0 恒排末尾（升序时）
            self.accounts_table.setItem(row, 13, last_item)
        # 恢复行选中状态（视频库按选中账号加载，重建表格后必须还原）
        self.accounts_table.clearSelection()
        for sec_uid in self._library_sec_uids:
            r = self._accounts_rows.get(sec_uid)
            if r is not None:
                for c in range(self.accounts_table.columnCount()):
                    item = self.accounts_table.item(r, c)
                    if item:
                        item.setSelected(True)
        self.accounts_table.blockSignals(False)
        self._apply_account_filter()
        # 选中集合剔除已删除账号；若集合发生变化则联动刷新视频库
        alive = {sec_uid for sec_uid, _acc in accounts}
        self._library_sec_uids = [s for s in self._library_sec_uids if s in alive]
        if set(self._library_sec_uids) != prev_selected:
            self._load_library_checked()
        self.accounts_stat.setText(
            f"账号库：共 {len(accounts)} 个账号（选中行即显示其视频；双击打开抖音主页，"
            "「单视频（本地）」双击打开文件夹；复选框用于批量检查）"
        )

    def _on_account_header_clicked(self, col: int) -> None:
        """账号库表头点击：同一列切换升/降序，换列则从升序开始；「选择」列不排序。"""
        if col <= 0:
            return
        if self._account_sort_col == col:
            self._account_sort_order = (
                Qt.DescendingOrder
                if self._account_sort_order == Qt.AscendingOrder
                else Qt.AscendingOrder
            )
        else:
            self._account_sort_col = col
            self._account_sort_order = Qt.AscendingOrder
        self.accounts_table.horizontalHeader().setSortIndicator(col, self._account_sort_order)
        self._refresh_accounts_table()

    def _sort_accounts(self, accounts: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
        """按当前表头列排序，并把「单视频（本地）」等本地账号恒置底。

        昵称按文本、六个数量列按整数、上次检查按时间戳比较；
        本地账号单独成段追加在最后，因此升序、降序都不会把它挤到中间。
        """
        local: list[tuple[str, dict]] = []
        normal: list[tuple[str, dict]] = []
        for sec_uid, acc in accounts:
            if (sec_uid.startswith("local:") or acc.get("local_only")
                    or acc.get("nickname") == "单视频（本地）"):
                local.append((sec_uid, acc))
            else:
                normal.append((sec_uid, acc))
        col = getattr(self, "_account_sort_col", -1)
        if col > 0:
            # 排序键要在循环里反复取本地作品，先批量建一次索引（不能逐行扫全表）；
            # 同时要 ID 集合，保证排序口径与显示（含网端失效去重）完全同一套。
            ownership = (
                self.manager.library.ownership_index()
                if col in (5, 6, 7, 8, 9, 10) else {}
            )

            def key(pair: tuple[str, dict]):
                uid, acc = pair
                if col == 1:
                    return (acc.get("nickname") or uid).lower()
                # 抖音号 / 短数字号按文本排序，未取到的排最前（空串）
                if col == 2:
                    return _split_ids(acc)[0].lower()
                if col == 3:
                    return _split_ids(acc)[1].lower()
                if col == 4:
                    return (acc.get("profile_state") or "").strip()
                # 六个数量列与显示值同源，都走 _account_counts，避免排序与显示分叉
                if col in (5, 7, 8, 9, 10):
                    local_ids = set(ownership.get(uid) or [])
                    vals = self._account_counts(acc, len(local_ids), local_ids)
                    # 网端图文未统计时（值为 None）按 0 参与排序，与显示 "-" 一致
                    val = vals[{5: "total", 7: "remote_image",
                                8: "stale", 9: "local", 10: "new"}[col]]
                    return 0 if val is None else val
                # 「已拉/主页」按实际拉到条数排序；没核对过的回落成数据显示的那个数，
                # 保证排序与肉眼看到的小数一致
                if col == 6:
                    fetched_raw = acc.get("last_fetched")
                    if isinstance(fetched_raw, (int, float)):
                        return int(fetched_raw)
                    local_ids = set(ownership.get(uid) or [])
                    return self._account_counts(acc, len(local_ids), local_ids)["remote_video"]
                # 粉丝 / 获赞：没取到按 -1，永远排在 0 粉之后（区分"没取到"与"真的 0"）
                if col in (11, 12):
                    raw = acc.get("follower_count" if col == 11 else "total_favorited")
                    return int(raw) if isinstance(raw, (int, float)) else -1
                return int(acc.get("last_check_at") or 0)

            normal.sort(key=key, reverse=self._account_sort_order == Qt.DescendingOrder)
        return normal + local

    def _apply_account_filter(self) -> None:
        """账号库搜索：只隐藏不匹配的行，不改勾选/选中/排序。"""
        if not hasattr(self, "accounts_search"):
            return
        kw = (self.accounts_search.text() or "").strip().lower()
        for row in range(self.accounts_table.rowCount()):
            parts: list[str] = []
            for col in range(self.accounts_table.columnCount()):
                cell = self.accounts_table.item(row, col)
                if cell is None:
                    continue
                parts.append(cell.text())
                uid = cell.data(Qt.UserRole)
                if isinstance(uid, str) and uid:
                    parts.append(uid)  # 支持按账号 ID 搜索
                elif isinstance(uid, (int, float)):
                    # 数量列的精确值（粉丝 388267 / 获赞 5502965 / 时间戳），
                    # 显示的是 38.8万，但用户直接敲精确数字也该能搜到
                    parts.append(str(int(uid)))
            hay = " ".join(parts).lower()
            self.accounts_table.setRowHidden(row, bool(kw) and kw not in hay)

    def _selected_account(self) -> tuple[str, dict] | None:
        rows = self.accounts_table.selectionModel().selectedRows()
        if not rows:
            return None
        # 排序后行号会变，按行内 sec_uid 取，不能依赖 _accounts_rows 映射
        cell = self.accounts_table.item(rows[0].row(), 0)
        sec_uid = cell.data(Qt.UserRole) if cell else None
        if not sec_uid:
            return None
        return sec_uid, self.manager.library.get_account(sec_uid) or {}

    def _fav_current_account(self) -> None:
        if not self._last_home:
            QMessageBox.information(self, "提示", "请先在「下载」页解析一个主页链接，再收藏该账号")
            return
        sec_uid, nickname = self._last_home
        if self.manager.library.add_account(sec_uid, nickname):
            self._log(f"已收藏账号: {nickname}，可在「账号库」页手动点击「检查全部」")
            self._refresh_accounts_table()
            # 收藏后不自动批量检查：避免新账号立即触发一轮主页拉取
        else:
            QMessageBox.information(self, "提示", "该账号已在账号库中")

    def _on_account_double_clicked(self, row: int, _col: int) -> None:
        """双击账号行：用默认浏览器打开该账号的抖音主页。"""
        cell = self.accounts_table.item(row, 0)
        sec_uid = cell.data(Qt.UserRole) if cell else None
        if not sec_uid:
            return
        acc = self.manager.library.get_account(sec_uid) or {}
        nickname = acc.get("nickname") or f"用户_{sec_uid[-8:]}"
        if sec_uid.startswith("local:") or acc.get("local_only"):
            # 「单视频（本地）」不是主页账号，双击直接打开本地单视频文件夹
            if sec_uid == "local:单视频" or nickname == "单视频（本地）":
                self._open_single_video_folder(sec_uid, nickname)
                return
            # 其余路径作者目录补建的本地账号没有 sec_uid，无法打开主页
            QMessageBox.information(
                self, "打开主页",
                f"「{nickname}」是按 U 盘历史视频路径补建的本地账号，"
                "没有抖音 sec_uid，无法打开主页。\n可在账号库添加该账号的抖音主页后使用。",
            )
            return
        url = f"https://www.douyin.com/user/{sec_uid}"
        try:
            if webbrowser.open(url):
                self._log(f"已打开抖音主页: {nickname} -> {url}")
            else:
                QMessageBox.information(
                    self, "打开主页", f"未能自动调用浏览器，请手动复制地址：\n{url}"
                )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self, "打开主页失败", f"无法调用默认浏览器：{exc}\n\n请手动复制地址：\n{url}"
            )

    def _open_single_video_folder(self, sec_uid: str, nickname: str) -> None:
        """「单视频（本地）」双击：打开视频实际所在的本地文件夹，而不是浏览器主页。"""
        folder = ""
        for _aid, rec in self.manager.library.downloaded_for_account(sec_uid):
            path = str(rec.get("path") or "")
            if path and Path(path).parent.is_dir():
                folder = str(Path(path).parent)
                break
        if not folder:
            base = str(config.get("download_dir") or "").strip()
            if base:
                for candidate in (Path(base) / "单视频" / "单视频", Path(base) / "单视频"):
                    if candidate.is_dir():
                        folder = str(candidate)
                        break
        if not folder:
            QMessageBox.information(
                self, "打开文件夹",
                f"未找到「{nickname}」对应的本地单视频文件夹，请检查下载目录设置。",
            )
            return
        try:
            os.startfile(folder)  # noqa: S606 - Windows 资源管理器打开目录
            self._log(f"已打开单视频文件夹: {nickname} -> {folder}")
        except Exception as exc:  # noqa: BLE001
            try:
                subprocess.Popen(["explorer", folder])
                self._log(f"已打开单视频文件夹: {nickname} -> {folder}")
            except Exception:  # noqa: BLE001
                QMessageBox.warning(
                    self, "打开文件夹失败", f"无法打开文件夹：\n{folder}\n\n{exc}"
                )

    def _download_selected_new(self) -> None:
        sel = self._selected_account()
        if not sel:
            QMessageBox.information(self, "提示", "请先在账号库选中一个账号")
            return
        sec_uid, acc = sel
        self.manager.download_new_videos(sec_uid)
        self._log(f"开始拉取 [{acc.get('nickname', '')}] 的新作品并加入下载列表（不自动下载）")

    def _delete_selected_account(self) -> None:
        """删除账号：优先取复选框勾选的账号，其次兼容当前选中行。"""
        checked: list[str] = []
        for row in range(self.accounts_table.rowCount()):
            item = self.accounts_table.item(row, 0)
            if item and item.checkState() == Qt.Checked:
                sec_uid = item.data(Qt.UserRole)
                if sec_uid and sec_uid not in checked:
                    checked.append(sec_uid)
        if not checked:
            checked = list(self._library_sec_uids)
        if not checked:
            sel = self._selected_account()
            if not sel:
                QMessageBox.information(self, "提示", "请先在账号库勾选（或选中）要删除的账号")
                return
            checked = [sel[0]]
        names = []
        for sec_uid in checked:
            acc = self.manager.library.get_account(sec_uid) or {}
            names.append(acc.get("nickname") or f"用户_{sec_uid[-8:]}")
        ret = QMessageBox.question(
            self, "删除账号",
            f"确定从账号库删除以下 {len(checked)} 个账号吗？\n"
            + "\n".join(f"- {n}" for n in names)
            + "\n（不影响已下载的视频文件）",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ret == QMessageBox.Yes:
            for sec_uid in checked:
                self.manager.library.remove_account(sec_uid)
            self._log(f"已删除账号: {', '.join(names)}")
            self._refresh_accounts_table()

    # ---------------- 视频库操作 ----------------

    def _on_account_check_changed(self, item: QTableWidgetItem) -> None:
        """复选框变化：只维护批量检查/下载范围，不再联动视频库。"""
        if item is None or item.column() != 0:
            return
        sec_uid = item.data(Qt.UserRole)
        if not sec_uid:
            return
        if item.checkState() == Qt.Checked:
            if sec_uid not in self._account_checked:
                self._account_checked.append(sec_uid)
        else:
            if sec_uid in self._account_checked:
                self._account_checked.remove(sec_uid)

    def _on_account_selection_changed(self) -> None:
        """账号库行选中变化：视频库按选中账号加载，无需勾选复选框。"""
        sec_uids: list[str] = []
        for index in self.accounts_table.selectionModel().selectedRows():
            item = self.accounts_table.item(index.row(), 0)
            sec_uid = item.data(Qt.UserRole) if item else None
            if sec_uid and sec_uid not in sec_uids:
                sec_uids.append(sec_uid)
        if sec_uids == self._library_sec_uids:
            return
        self._library_sec_uids = sec_uids
        self._load_library_checked()

    def _check_checked_accounts(self) -> None:
        """只检查账号库中复选框勾选的账号（复用勾选集合，无勾选则提示）。"""
        checked: list[str] = []
        for row in range(self.accounts_table.rowCount()):
            item = self.accounts_table.item(row, 0)
            if item and item.checkState() == Qt.Checked:
                sec_uid = item.data(Qt.UserRole)
                if sec_uid and sec_uid not in checked:
                    checked.append(sec_uid)
        if not checked:
            checked = list(self._account_checked)
        if not checked:
            QMessageBox.information(self, "提示", "请先勾选要检查的账号")
            return
        self.manager.check_selected_accounts(checked)

    def _check_all_account_rows(self) -> None:
        """勾选全部账号（仅影响批量检查/下载范围，不改变视频库选中）。"""
        checked = []
        self.accounts_table.blockSignals(True)
        for row in range(self.accounts_table.rowCount()):
            item = self.accounts_table.item(row, 0)
            if item:
                item.setCheckState(Qt.Checked)
                sec_uid = item.data(Qt.UserRole)
                if sec_uid and sec_uid not in checked:
                    checked.append(sec_uid)
        self.accounts_table.blockSignals(False)
        self._account_checked = checked

    def _uncheck_all_account_rows(self) -> None:
        """清空全部勾选（不影响视频库显示）。"""
        self.accounts_table.blockSignals(True)
        for row in range(self.accounts_table.rowCount()):
            item = self.accounts_table.item(row, 0)
            if item:
                item.setCheckState(Qt.Unchecked)
        self.accounts_table.blockSignals(False)
        self._account_checked = []

    def _load_library_checked(self) -> None:
        """按账号库选中账号加载视频库：优先本地已下载记录秒开，再后台异步刷新。"""
        sec_uids = list(self._library_sec_uids)
        if not sec_uids:
            self._library_rows = []
            self._library_view = []
            self._render_library_page()
            self.library_stat.setText("视频库：请在账号库选中账号查看")
            return
        names = []
        for s in sec_uids:
            acc = self.manager.library.get_account(s) or {}
            names.append(acc.get("nickname", "") or f"用户_{s[-8:]}")
        label = "、".join(names[:3]) + ("…" if len(names) > 3 else "")

        # 第一步：本地视频库优先秒开。已下载记录（含路径作者目录归属）是主数据源，
        # 主页缓存只补本地没有的新作品；两者合并，避免缓存只有 0～19 条时把
        # 本地几百条已下载视频挤掉，导致"数量偏少"。
        first: list[dict] = []
        # 归属索引只建一次（一次全表扫描），多账号秒开不再逐账号重扫
        ownership = self.manager.library.ownership_index()
        for s in sec_uids:
            local = self._fallback_library_videos(s, ownership)
            cached = self.manager.cached_account_videos(s)
            # 账号库有"网端确认空"的硬证据时秒开即标橙色「网端失效」，
            # 不必等后台核对（风控空页时后台核对可能永远给不出可信结论）。
            acc = self.manager.library.get_account(s) or {}
            has_remote_empty_evidence = bool(float(acc.get("remote_empty_at") or 0))
            for v in self._merge_library_videos(local, cached):
                first.append({
                    "sec_uid": s, "item": v,
                    "on_remote": False, "remote_checked": has_remote_empty_evidence,
                    # 只在逐条失效证据里的作品：首屏就要标橙色，不能等后台核对
                    "stale_known": bool(getattr(v, "stale_known", False)),
                })
        if first:
            self._render_library_videos(
                {
                    "sec_uids": sec_uids,
                    "videos": first,
                    "error": "",
                    "from_cache": True,
                    "local_only": True,
                }
            )
        else:
            self._library_rows = []
            self._library_view = []
            self._render_library_page()
            self.library_stat.setText(f"正在加载 [{label}] 的视频…")

        # 第二步：后台异步刷新最新主页（不阻塞界面；下载走 CDN 与列表刷新互不影响）
        threading.Thread(target=self._load_library_videos, args=(sec_uids,), daemon=True).start()

    @staticmethod
    def _fmt_count(n: int | None) -> str:
        """数量缩写：388267 → 38.8万、5502965 → 550.3万、1.2亿。

        与主页显示同一量级，窄列才放得下；精确值保留在 tooltip 与排序键里。
        None 返回 "-"（没取到 ≠ 0）。
        """
        if n is None:
            return "-"
        n = int(n)
        if n >= 100000000:
            return f"{n / 100000000:.1f}亿"
        if n >= 10000:
            return f"{n / 10000:.1f}万"
        return str(n)

    @staticmethod
    def _account_counts(acc: dict, local_count: int,
                        local_ids: set[str] | None = None) -> dict:
        """账号库各数量列口径（纯函数，便于离线验证）。

        列顺序：作品总数 | 网端视频 | 网端图文 | 网端失效 | 本地视频 | 新作品。

        - 网端视频 / 网端图文：网端当前主页作品数按类型拆开，两列相加恒等于
          acc.last_count。抖音的 aweme_count 是"视频+图文"的总数，不区分类型；
          程序在主页拉全时统计 is_image_post 得到图文数，记进 remote_image_count。
          remote_image_count 为空（升级前没统计过）时，图文列显示 "-"、视频列
          回落成整个 last_count，避免凭空造一个 0。
        - 网端失效：视频库里显示成橙色行的那些作品数。两类来源，去重合并：
          ① 逐条失效证据 stale_videos（含"没下载就消失"的作品，视频库也列出来）；
          ② 整号确认失效（remote_empty_at）时，本地已下载的副本全部算失效。
          给了 local_ids 就按 ID 去重（数字必须等于视频库橙色行数）；只给数量时
          退回 max(证据数, 本地数) 的近似口径。
        - 本地视频：本地已下载记录数（含网端已删的历史副本）。
        - 新作品：new_videos 待下载数（图文已在入库时剔除，本就是纯视频）。
        - 作品总数：网端 ∪ 本地 ∪ 失效证据，去重。网端视频/图文互斥；本地基本是
          网端子集，故先取 max(网端, 本地)，再加「本地从来没有过的失效作品」
          （证据里有、下载记录里没有，绝不与本地重复）。
          迷你腰精 169/168 → 169；秦姨 0/763 本地 + 12 条从未下载的证据 → 775；
          婷婷 网端 68 / 本地 93 / 证据 14 → 107（= 视频库 107 行）。
        """
        remote = int(acc.get("last_count") or 0)
        local = int(local_count)
        raw_image = acc.get("remote_image_count")
        if raw_image is None:
            # 未统计过：不猜，图文列留空，视频列显示全部
            remote_image = None
            remote_video = remote
        else:
            remote_image = max(0, min(int(raw_image), remote))
            remote_video = remote - remote_image
        # stale_videos 正常是 [{aweme_id, title, ...}]，旧数据/测试里也可能是纯 ID 字符串
        stale_ids = {
            (str(v.get("aweme_id") or "") if isinstance(v, dict) else str(v or ""))
            for v in (acc.get("stale_videos") or [])
        }
        stale_ids.discard("")
        empty_at = float(acc.get("remote_empty_at") or 0) > 0
        if local_ids is None:
            stale = len(stale_ids)
            if empty_at and local > stale:
                stale = local
            total = max(remote + stale, local)
            stale_only = 0   # 只给了数量，无法区分"本地有没有"，按 0 处理
        else:
            known = set(local_ids)
            stale_only = len(stale_ids - known)   # 没下载过、只在失效证据里的
            stale = (stale_only + len(known)) if empty_at else len(stale_ids)
            # 作品总数：网端与本地先去重取大（本地基本是网端子集），再加上
            # 「本地从来没有过的失效作品」——它们只在失效证据里，不会重复计数。
            # 婷婷：网端 68 / 本地 93 / 证据 14 → 93+14=107，与视频库 107 行一致。
            total = max(remote, len(known)) + stale_only
        new = len(acc.get("new_videos") or [])
        return {"local": local, "remote": remote,
                "remote_video": remote_video, "remote_image": remote_image,
                "stale": stale, "stale_only": stale_only,
                "new": new, "total": total}

    @staticmethod
    def _local_state_for_row(*, private_blocked: bool, is_new: bool,
                             stale_known: bool, file_state: str) -> str:
        """视频库「本地」列：只讲本机文件，不掺网端（纯函数，便于离线验证）。

        「状态」列仍然是对外的一行总结（可能含网端失效），「本地」列回答的是
        「我这台电脑上有没有能播的文件」——两件事分开，才不会出现"本地明明
        有视频、状态却写着失效"这种让人误以为文件坏了的观感。

        - 正常：有下载记录且文件在（含网端已删除、只剩历史副本的情况）。
        - 缺失：有下载记录但文件不在（可能被移动/清理），记录保留、不重复下载。
        - 无文件：没下载过（未下载 / 私密不可下 / 只在失效证据里的行）。
        """
        if private_blocked or is_new or stale_known:
            return "无文件"
        if file_state == "missing":
            return "缺失"
        if file_state == "ok":
            return "正常"
        # file_state 为空（没有下载记录）时按"无文件"处理，不猜"正常"
        return "无文件"

    @staticmethod
    def _status_for_row(*, private_blocked: bool, is_new: bool, file_state: str,
                        remote_checked: bool, on_remote: bool) -> str:
        """视频库单行状态文字（纯函数，便于离线验证）。

        优先级：私密不可下 > 文件缺失 > 网端失效 > 未下载/正常。
        网端失效对已下载作品（历史副本）和未下载的新作品（网端已删）一视同仁；
        但 is_new 保持调用方原值，账号库「新作品」计数不受显示影响。
        """
        if private_blocked:
            return "私密不可下"
        if not is_new and file_state == "missing":
            return "文件缺失"
        if remote_checked and not on_remote:
            return "网端失效"
        return "未下载" if is_new else "正常"

    @staticmethod
    def _download_action_for_row(*, private_blocked: bool, is_new: bool,
                                 file_state: str, remote_checked: bool,
                                 on_remote: bool) -> dict:
        """视频库单行的状态 + 勾选 + 入列动作（纯函数，便于离线验证）。

        用户口径（2026-12-08）：失效作品在网端恢复公开后
        - 本地已有（有下载记录）→ 显示「正常」、取消勾选、跳过下载；
        - 本地没有（只是 new_videos 里挂着）→ 转红「未下载」、勾选、可下载。

        三条判定收拢在这里，避免状态文字 / checkbox / 入列三处日后分叉：
        - status  走 _status_for_row（恢复后 on_remote=True 自然撤销失效）；
        - checked 只认 is_new：本地有下载记录（is_new=False）一律不勾选；
        - enqueue 复用 _add_checked_library 的原口径 is_new 或文件缺失，
          即"已下载且文件完好"永远不重复下载。
        """
        status = MainWindow._status_for_row(
            private_blocked=private_blocked, is_new=is_new, file_state=file_state,
            remote_checked=remote_checked, on_remote=on_remote,
        )
        # 私密不可下：不可勾选；否则只有未下载默认勾选。
        checked = (not private_blocked) and is_new
        # 入列：未下载，或已下载但物理文件缺失（needs redownload）。私密排除。
        enqueue = (not private_blocked) and (is_new or file_state == "missing")
        return {"status": status, "checked": checked, "enqueue": enqueue}

    @staticmethod
    def _remote_gone_checkable(sec_uid: str, net_ok: bool,
                               remote_videos: list, remote_empty_at: float) -> bool:
        """是否允许把本地作品标成橙色「网端失效」。两条独立证据任一成立即可：

        1. 本轮网端拉取可信（net_ok），返回列表里没有就是没有；
        2. 账号库留有「网端明确确认空」的硬证据（remote_empty_at），且本轮
           网端也没返回作品。账号真删光时主页常返回空页被判 incomplete，
           net_ok=False，只靠第 1 条会永远不标失效（用户反馈的问题）。

        网端本轮返回了作品就一律不标——11-25 小敏 109 条被整批误标失效的
        保护必须保留；local: 本地账号没有主页，同样不核对。
        """
        if sec_uid.startswith("local:"):
            return False
        return bool(net_ok) or (bool(remote_empty_at) and not remote_videos)

    def _load_library_videos(self, sec_uids: list[str]) -> None:
        """后台拉取主页并与本地已下载视频合并，通过 bridge 回 UI 线程渲染。

        关键点：主页翻页提前终止（第二页返回空）时 fetch_account_videos 只返回部分
        视频，绝不能用它整体替换本地列表，否则 U 盘已下载视频会被"覆盖丢失"。
        """
        merged: list[dict] = []
        errors: list[str] = []   # 真正的异常（拉取抛错等）
        notes: list[str] = []    # 核对结论：只有网端可信时才可能标失效
        skipped: list[str] = []  # 未核对：下载/补链/解析/检查中，或账号无主页
        ownership = self.manager.library.ownership_index()
        # 每轮只核对一小撮账号，且随机抽：固定顺序 + 全量遍历，等于把"我在批量爬"
        # 写在请求日志里。没抽到的账号本地记录照样完整显示，只是暂不判"网端失效"。
        shuffled = list(sec_uids)
        random.shuffle(shuffled)
        check_set = set(shuffled[:_NET_CHECK_PER_LOAD])
        deferred = len(sec_uids) - len(check_set)
        if deferred > 0:
            skipped.append(
                f"本轮随机核对 {len(check_set)} 个账号，其余 {deferred} 个按本地记录显示"
                f"（联网核对分批进行，避免短时间连刷多个主页）"
            )
        for idx, sec_uid in enumerate(sec_uids):
            local_videos = self._fallback_library_videos(sec_uid, ownership)
            acc = self.manager.library.get_account(sec_uid) or {}
            # 日志里显示账号名而不是 sec_uid 前 8 位：所有 sec_uid 都以 MS4wLjAB 开头，
            # 前缀完全相同、看不出是哪个账号，核对多条时全是重复的同一串字符。
            disp = (acc.get("nickname") or "").strip() or f"用户_{sec_uid[-8:]}"
            # 网端曾明确确认"账号已无作品"的硬证据（profile=0 且主页完整为空）。
            # 它不依赖本次请求，风控/忙碌时依然可用；但本次网端返回了作品就不会
            # 拿它误标，避免重现 11-25 小敏 109 条被整批标失效的 bug。
            remote_empty_at = float(acc.get("remote_empty_at") or 0)
            # 下载/后台补链/解析时不再并发拉主页：浏览器会话叠加最容易触发风控，
            # 风控后拿到空列表会把本地已下载作品整批误标"已失效"。
            if sec_uid not in check_set:
                # 本轮未抽中：本地记录完整显示，remote_checked 只认旧硬证据，
                # 避免把"没核对"误当成"网端没有"而整批标失效。
                merged.extend(
                    {"sec_uid": sec_uid, "item": v, "on_remote": False,
                     "remote_checked": bool(remote_empty_at),
                     "stale_known": bool(getattr(v, "stale_known", False))}
                    for v in local_videos
                )
                continue
            if self.manager.is_library_check_busy():
                skipped.append(f"[{disp}]: 其他任务进行中，暂不联网核对")
                merged.extend(
                    {"sec_uid": sec_uid, "item": v, "on_remote": False,
                     "remote_checked": bool(remote_empty_at),
                     "stale_known": bool(getattr(v, "stale_known", False))}
                    for v in local_videos
                )
                continue
            remote_videos: list[VideoItem] = []
            net_ok = False
            try:
                remote_videos, net_ok = self.manager.fetch_account_videos(sec_uid)
                # 双保险：接口自称拉到底却只回一小段（实测 14 条 vs 本地 169 条）。
                # 用本地已下载数当硬证据——它不会被主页接口的假成功带偏。
                # 账号真删光时 remote_videos 为空，走下面的 remote_empty_at 硬证据，
                # 不受这里影响。
                severe_gap = bool(
                    net_ok and remote_videos and len(local_videos) >= 20
                    and len(remote_videos) < len(local_videos) * 0.6
                )
                if severe_gap:
                    net_ok = False
                    logger.warning(
                        "账号 %s 网端 %d 条远少于本地 %d 条（疑似假成功/截断），本次不判失效",
                        sec_uid[:12], len(remote_videos), len(local_videos),
                    )
                    notes.append(
                        f"[{disp}]: 网端 {len(remote_videos)} 条远少于本地 "
                        f"{len(local_videos)} 条，疑似接口截断，本次不判定失效"
                    )
                elif not net_ok:
                    # 风控/未拉完/空尾/冷却命中：网端结论不可信，本次不判失效。
                    notes.append(f"[{disp}]: 网端未拉完/空尾/风控，本次不判定失效，按本地记录显示")
                elif not remote_videos:
                    notes.append(f"[{disp}]: 网端确认无作品，本地视频标注已失效")
                elif len(remote_videos) < len(local_videos):
                    notes.append(
                        f"[{disp}]: 网端 {len(remote_videos)} 条 < 本地 {len(local_videos)} 条，"
                        f"网端没有的标注已失效"
                    )
            except Exception as exc:  # noqa: BLE001
                # 工作线程内禁止直接调用任何 UI 方法（跨线程访问 Qt 控件会导致
                # Qt6Core 0xc0000005 崩溃闪退），错误信息随事件送回 UI 线程处理。
                errors.append(str(exc))
            # 判定口径：本地有下载记录就一律显示；网端"拉取成功且列表可信"时，
            # 列表里没有的本地作品标"网端失效"。另外，账号库里留有"网端明确确认空"
            # 的硬证据（remote_empty_at）且本次网端确实没返回作品时，即使风控
            # net_ok=False 也标失效——这正是网端删光作品的账号此前永远不显示的
            # 原因。网端本次返回了作品就绝不拿旧证据误标（11-25 小敏 109 条保护）。
            # local: 账号无对应抖音主页，同样不核对。
            checked_phase = self._remote_gone_checkable(
                sec_uid, net_ok, remote_videos, remote_empty_at
            )
            remote_ids = {v.aweme_id for v in remote_videos if v.aweme_id}
            combined = self._merge_library_videos(local_videos, remote_videos)
            merged.extend(
                {
                    "sec_uid": sec_uid,
                    "item": v,
                    "on_remote": v.aweme_id in remote_ids,
                    "remote_checked": checked_phase,
                    "stale_known": bool(getattr(v, "stale_known", False)),
                }
                for v in combined
            )
            # 账号间随机间隔：多账号连续翻页最容易触发风控，真人不会秒切多个主页
            if idx < len(sec_uids) - 1:
                time.sleep(random.uniform(1.5, 3.0))
        payload = {
            "sec_uids": sec_uids, "videos": merged,
            "error": "；".join(errors), "notes": "；".join(notes),
            "skipped_notes": "；".join(skipped),
        }
        self.bridge.event.emit(TaskEvent(type="library_loaded", payload=payload))

    @staticmethod
    def _merge_library_videos(local: list[VideoItem], remote: list[VideoItem]) -> list[VideoItem]:
        """按 aweme_id 合并：本地记录优先（带下载路径/大小），网络只补本地没有的新作品。"""
        seen: dict[str, VideoItem] = {}
        for v in local:
            if v.aweme_id:
                seen.setdefault(v.aweme_id, v)
        for v in remote:
            if not v.aweme_id:
                continue
            hit = seen.get(v.aweme_id)
            if hit is None:
                seen[v.aweme_id] = v
                continue
            # 本地记录优先（带下载路径/大小），但发布时间以网端为准补全：
            # 老记录只存了下载时间，没有真实发布时间的用网端 create_time 补上。
            if not hit.create_time and v.create_time:
                hit.create_time = v.create_time
            # 本地行是从下载记录/标记反查出来的，没有播放直链；网端这次给了就补上，
            # 一是加入下载列表可直接复用（少打一次详情接口），二是私密恢复判断
            # 需要"有直链"这个硬条件，否则恢复后仍会被当成无直链。
            if not hit.url and v.url:
                hit.url = v.url
            if not hit.cover_url and v.cover_url:
                hit.cover_url = v.cover_url
            if not hit.duration and v.duration:
                hit.duration = v.duration
        return list(seen.values())

    def _fallback_library_videos(self, sec_uid: str,
                                 ownership: dict[str, list[str]] | None = None) -> list:
        """本地视频库：账号 new_videos + 归属该账号的已下载记录。

        归属优先用路径作者目录/作者名映射（author_aliases），兼容账号改名；
        没有映射时退回昵称精确匹配。这是视频库的主数据源，不依赖网络。

        ownership：可传入预先建好的 ownership_index()（多账号循环时只建一次）。
        原实现每账号都全表扫 10 万条记录做归属比对，选中多个账号时会把界面卡住；
        倒排索引口径与 downloaded_for_account 完全一致，结果不变。
        """
        acc = self.manager.library.get_account(sec_uid) or {}
        nickname = acc.get("nickname", "")
        # 显示名：昵称重名时带目录名区分（置顶👀私密内容（琪宝））；
        # 归属匹配仍用真实昵称，这里只影响表格「作者」列的文字。
        shown = self.manager.library.display_name(sec_uid) or nickname
        videos: list[VideoItem] = []

        def apply_non_video_mark(aid: str, item: VideoItem) -> None:
            """图文/无直链作品：本地列表阶段就带标记，渲染时由 is_non_video() 直接隐藏。
            私密（private）不在这里打标——它要留在视频库灰显，不能当作图文隐藏。"""
            if self.manager.library.is_hidden_mark(aid):
                item.is_image_post = True
                item.url_checked = True

        for v in acc.get("new_videos") or []:
            item = VideoItem(
                aweme_id=str(v.get("aweme_id", "")),
                title=v.get("title", ""),
                author=shown,
                create_time=int(v.get("create_time") or 0),
            )
            apply_non_video_mark(item.aweme_id, item)
            videos.append(item)
        index = ownership if ownership is not None else self.manager.library.ownership_index()
        for aid in index.get(sec_uid) or []:
            rec = self.manager.library.get_downloaded(aid) or {}
            item = VideoItem(
                aweme_id=aid,
                title=rec.get("title") or aid,
                author=shown,
                # 真实发布时间（网端 create_time）；老记录没有则留 0，显示「—」，
                # 绝不拿「下载时间 ts」冒充发布时间。
                create_time=int(rec.get("create_time") or 0),
            )
            item.local_path = rec.get("path", "")
            item.size = int(rec.get("size") or 0)
            apply_non_video_mark(aid, item)
            videos.append(item)
        # 私密/已删除标记的作品：已从 new_videos 剔除、又没有下载记录，
        # 只从标记反查补回，否则视频库里完全看不到它，用户无法判断作品是否还在。
        seen = {v.aweme_id for v in videos}
        for aid, mark in self.manager.library.private_marks_for_account(sec_uid):
            if aid in seen:
                continue
            videos.append(
                VideoItem(
                    aweme_id=aid,
                    title=str(mark.get("title") or aid),
                    author=shown,
                    create_time=int(mark.get("create_time") or 0),
                )
            )
            seen.add(aid)
        # 网端已确认失效、本地也没有副本的作品（曾经在主页出现过、还没下载就消失）：
        # 账号库「网端失效」列把它们算进了数量，视频库必须同样列出橙色行，
        # 否则就是"账号库说有 14 条失效，视频库里一条都看不到"（用户反馈）。
        for aid, stale in self.manager.library.stale_videos_for_account(sec_uid):
            if aid in seen:
                continue
            item = VideoItem(
                aweme_id=aid,
                title=str(stale.get("title") or aid),
                author=shown,
                create_time=int(stale.get("create_time") or 0),
            )
            item.stale_known = True
            apply_non_video_mark(aid, item)
            videos.append(item)
            seen.add(aid)
        return videos

    def _render_library_videos(self, payload: dict) -> None:
        """渲染选中账号合并后的视频列表：默认发布时间倒序；未下载标题红、缺失标题橙。"""
        if payload.get("sec_uids") != self._library_sec_uids:
            return  # 选中账号已变化，丢弃过期结果
        error = payload.get("error") or ""
        notes = payload.get("notes") or ""
        skipped = payload.get("skipped_notes") or ""
        if error:
            self._log(f"视频库核对异常，已显示完整本地列表: {error}")
        if notes:
            # 本次核对结论（可信才可能判失效），不是加载失败；
            # 表格里始终是本地+网端合并后的完整列表。
            self._log(f"视频库核对完成: {notes}")
        if skipped:
            self._log(f"视频库：{skipped}，当前按本地记录显示（本次未判定失效）")
        videos = list(payload.get("videos") or [])
        # 慢盘（U: 网络盘/机械盘）上逐条 Path.stat() 每条 1ms 量级，上千行就是几十秒——
        # 这是视频库「加载越来越慢」的真正大头。先按目录一次性 scandir 成内存表，
        # 之后 file_state() 直接查表，逐个 stat 的成本就没了。
        prefetch_ids = []
        for entry in videos:
            one = entry.get("item") if isinstance(entry, dict) else entry
            aid0 = getattr(one, "aweme_id", "") if one is not None else ""
            if aid0:
                prefetch_ids.append(aid0)
        self.manager.library.prefetch_file_states(prefetch_ids)
        orange = QColor("#FF8C00")

        # 数据层重建；控件行由 _render_library_page 按当前页画
        self.library_table.setRowCount(0)
        self._library_rows = []
        self._library_view = []
        total_size = 0
        missing = 0
        new_count = 0
        stale_new_count = 0   # 账号库新作品里网端已失效的条数（仅显示，不改计数）
        filtered_non_video = 0
        private_count = 0
        recovered_private = 0
        recovered_stale = 0
        dropped_stale: dict[str, set[str]] = {}
        for entry in videos:
            sec_uid = entry.get("sec_uid", "") if isinstance(entry, dict) else ""
            on_remote = bool(entry.get("on_remote", False)) if isinstance(entry, dict) else False
            # remote_checked 表示已进入后台网端核对阶段（秒开阶段 False，不判失效）
            remote_checked = bool(entry.get("remote_checked", True)) if isinstance(entry, dict) else True
            # stale_known：只在账号库失效证据里、本地没有副本的作品（视频库补列的行）
            stale_known = bool(entry.get("stale_known", False)) if isinstance(entry, dict) else False
            item = entry.get("item") if isinstance(entry, dict) else entry
            aid = item.aweme_id
            # 网端已恢复可见（重新出现在主页且拿到直链）：撤销私密标记，补回新作品列表，
            # 于是它自然回到红色「未下载」。不这么做的话，标记是只在本地的一张死标签，
            # 作品就算重新公开了也会永远灰着、永远不能再下。
            if (self.manager.library.is_private_mark(aid) and remote_checked and on_remote
                    and item.url and not is_non_video(item)):
                if self.manager.library.clear_private_mark(aid):
                    self.manager.library.add_new_video(
                        sec_uid, aid, item.title or aid, int(item.create_time or 0)
                    )
                    recovered_private += 1
                    self._log(
                        f"{str(item.title or aid)[:18]}：网端已恢复可见，"
                        f"已取消私密标记，重新计入未下载"
                    )
            # 静态照片配音频（图文）/ 已确认无视频直链 / 用户删除过：不显示、不进下载列表。
            # 私密/已删除例外：留在视频库灰显「私密不可下」，等网端恢复后自动转红。
            if is_non_video(item) or self.manager.library.is_hidden_mark(aid):
                filtered_non_video += 1
                continue
            private_blocked = self.manager.library.is_private_mark(aid)
            # 网端这次又把这条失效作品返回了（重新公开）：撤销逐条失效证据，
            # 让它按真实情况回到红色「未下载」，否则橙色会永远粘在它身上。
            if stale_known and on_remote:
                stale_known = False
                dropped_stale.setdefault(sec_uid, set()).add(aid)
            # "是否已下载"以有无下载记录为准：有记录的视频一律不算未下载，
            # 避免本地文件被移走后标红、触发重复下载与新作品误报。
            # stale_known 的行本地本来就没有副本，不算「新作品」（不能破
            # 账号库新作品数 == 视频库红行数 的口径），只作为失效行展示。
            is_new = ((not private_blocked) and (not stale_known)
                      and (not self.manager.library.is_downloaded(aid)))
            if stale_known:
                # 失效证据本身就是"网端没有它"，直接按已核对处理，不必等后台核对
                remote_checked = True
            file_state = "" if private_blocked else self.manager.library.file_state(aid)
            rec = None if (is_new or private_blocked) else (self.manager.library.get_downloaded(aid) or {})
            if is_new:
                new_count += 1
            if private_blocked:
                private_count += 1
            # 状态 / 勾选 / 入列统一由纯函数给出，避免三处判定日后分叉。
            action = self._download_action_for_row(
                private_blocked=private_blocked, is_new=is_new, file_state=file_state,
                remote_checked=remote_checked, on_remote=on_remote,
            )
            status_text = action["status"]
            # 新作品（账号库 new_videos 里挂着、本地还没下的作品）在网端已删除/不可见：
            # is_new 保持 True——账号库新作品数 == 视频库未下载行数不能破；这里只计数供日志。
            if is_new and status_text == "网端失效":
                stale_new_count += 1
            # 本地列：只回答「这台电脑上有没有能播的文件」，与网端是否失效无关。
            # 网端失效但本地副本在的行 → 本地「正常」+ 状态橙色 + 标题橙色，
            # 一眼能分清"文件好好的，只是网端没了"。
            local_state = self._local_state_for_row(
                private_blocked=private_blocked, is_new=is_new,
                stale_known=stale_known, file_state=file_state,
            )
            # 数据行是唯一真源：颜色 / 提示 / 文本都在 _library_row_items 里由这些字段推导，
            # 避免"渲染一份判定、别处另一份"日后分叉。
            data = {
                "sec_uid": sec_uid,
                "aweme_id": aid,
                "title": item.title or aid,
                "create_time": int(item.create_time or 0),
                "author": item.author,
                # 视频库加载时已从主页接口拿到无水印直链，随行保存，
                # 加入下载列表时直接复用，避免再逐条请求详情接口触发风控。
                "url": item.url or "",
                "cover_url": item.cover_url or "",
                "duration": int(item.duration or 0),
                "is_image_post": bool(item.is_image_post),
                "url_checked": bool(item.url_checked),
                "is_new": is_new,
                "private_blocked": private_blocked,
                # 只在账号库失效证据里、本地无副本：统计和文案都要与「已下载」区分
                "stale_known": stale_known,
                "file_state": file_state,
                "on_remote": on_remote,
                "remote_checked": remote_checked,
                "status_text": status_text,
                # 「本地」列显示值：只讲本机文件（正常/缺失/无文件），与网端无关
                "local_state": local_state,
                "path": rec.get("path", "") if rec else "",
                "size": int(rec.get("size") or 0) if rec else 0,
                # 私密不可下：既不是「已下载」也不是「可补下」，勾选入列要排除。
                "exists": None if (is_new or private_blocked) else (file_state == "ok"),
                # 是否允许入下载队列（纯函数口径）：恢复后本地有 → False 跳过下载。
                "enqueue": action["enqueue"],
                # 勾选状态存在数据里：翻页 / 筛选 / 重排都不丢
                "checked": bool(action["checked"]) and not private_blocked,
            }
            if not private_blocked and not is_new:
                if file_state == "ok":
                    total_size += int(data["size"])
                elif not stale_known:
                    # stale_known 的行本来就没有本地副本，不能算进「文件缺失」
                    missing += 1
            self._library_rows.append(data)
        # 默认按发布时间倒序（最新在上），再按当前搜索词过滤、画出第 1 页
        self._library_sort_col = 2
        self._library_sort_desc = True
        self._library_page = 0
        self._sync_library_sort_indicator()
        self._rebuild_library_view()
        if filtered_non_video:
            self._log(f"视频库：已过滤 {filtered_non_video} 条图文/无视频直链作品（本地文件与下载记录保留）")
        if private_count:
            self._log(
                f"视频库：{private_count} 条作品在平台侧私密/已删除，已灰显标注「私密不可下」；"
                f"作品重新公开后会自动变回未下载"
            )
        if recovered_private:
            self._log(f"视频库：{recovered_private} 条私密作品已恢复可见，已转回「未下载」")
        if stale_new_count:
            self._log(
                f"视频库：账号库新作品里有 {stale_new_count} 条网端已失效，"
                f"已标橙色「网端失效」（仍计入未下载数，作品若恢复公开会自动转红）"
            )
        # 网端重新出现的失效作品：撤销逐条证据（每账号一次 save，事件很少不卡界面）
        for uid, ids in dropped_stale.items():
            cleared = self.manager.library.drop_stale_videos(uid, ids)
            recovered_stale += cleared
        if recovered_stale:
            self._log(
                f"视频库：{recovered_stale} 条此前失效的作品在网端重新出现，"
                f"已撤销失效标记并按当前状态重算"
            )
        self._update_library_stat(error=error)
        if payload.get("local_only"):
            self.library_stat.setText(
                self.library_stat.text() + "（本地已下载视频；联网刷新中…）"
            )

    def _update_library_stat(self, error: str = "") -> None:
        """按选中账号集合与行数据统计视频库（含缺失/占用，从行数据实时计算）。"""
        sec_uids = list(self._library_sec_uids)
        names = []
        for s in sec_uids:
            acc = self.manager.library.get_account(s) or {}
            names.append(acc.get("nickname", "") or f"用户_{s[-8:]}")
        label = "、".join(names[:3]) + ("…" if len(names) > 3 else "")
        if not sec_uids:
            label = "未选中账号"
        total = len(self._library_rows)
        new_count = sum(1 for r in self._library_rows if r.get("is_new"))
        private = sum(1 for r in self._library_rows if r.get("private_blocked"))
        # 只在失效证据里、本地无副本的行：既不是「已下载」也不是「未下载」
        stale_only = sum(1 for r in self._library_rows if r.get("stale_known"))
        downloaded = total - new_count - private - stale_only
        total_size = sum(int(r.get("size") or 0) for r in self._library_rows if r.get("exists"))
        missing = sum(1 for r in self._library_rows if r.get("file_state") == "missing" and not r.get("is_new"))
        # 网端失效含三类：已下载的历史副本（file_state=ok）、账号库新作品里
        # 网端已删、本地还没下的那条（is_new=True），以及只在失效证据里的行。
        expired = sum(
            1 for r in self._library_rows
            if r.get("remote_checked") and not r.get("on_remote")
            and (r.get("is_new") or r.get("file_state") == "ok" or r.get("stale_known"))
        )
        stat = f"选中[{label}]：共 {total} 条（已下载 {downloaded}，未下载 {new_count}）"
        if total_size:
            stat += f"，占用 {_fmt_size(total_size)}"
        if expired:
            stat += f"，网端失效 {expired}"
            if stale_only:
                stat += f"（其中 {stale_only} 条本地无副本）"
        if missing:
            stat += f"，文件缺失 {missing}（保留记录，不重复下载）"
        if private:
            stat += f"，私密不可下 {private}（网端恢复后自动转未下载）"
        if error:
            stat += f"（加载异常: {error}，显示本地缓存）"
        self.library_stat.setText(stat)

    # ---------------- 视频库分页渲染 ----------------
    # 数据全量留在 self._library_rows（统计 / 勾选 / 排序都在数据上做），
    # 表格只保留当前页的控件行：库涨到 10 万条也不会堆出几十万个单元格。

    @staticmethod
    def _library_search_blob(data: dict) -> str:
        parts = [
            data.get("title"), data.get("author"), data.get("path"),
            data.get("status_text"), data.get("local_state"),
            data.get("aweme_id"), data.get("sec_uid"),
        ]
        return " ".join(str(p) for p in parts if p).lower()

    @staticmethod
    def _library_sort_key(col: int):
        """列 -> 排序键函数；数据里都是原始值，比按显示文本排更准。"""
        if col == 1:
            return lambda d: (d.get("title") or "").casefold()
        if col == 2:
            return lambda d: int(d.get("create_time") or 0)
        if col == 3:
            return lambda d: int(d.get("size") or 0)
        if col == 4:
            return lambda d: (d.get("status_text") or "")
        if col == 5:
            return lambda d: (d.get("local_state") or "")
        if col == 6:
            return lambda d: (d.get("path") or "").casefold()
        return None

    def _rebuild_library_view(self) -> None:
        """按当前搜索词与排序重建可见行，并重画当前页（过滤/排序都在数据层）。"""
        rows = self._library_rows
        kw = (self._library_kw or "").strip().lower()
        if kw:
            rows = [r for r in rows if kw in self._library_search_blob(r)]
        key = self._library_sort_key(self._library_sort_col)
        if key is not None:
            rows = sorted(rows, key=key, reverse=self._library_sort_desc)
        self._library_view = list(rows)
        pages = max(1, (len(rows) + self._library_page_size - 1) // self._library_page_size)
        self._library_page = min(max(self._library_page, 0), pages - 1)
        self._render_library_page()

    def _render_library_page(self) -> None:
        """只画当前页的控件行（唯一创建 QTableWidgetItem 的地方）。"""
        table = self.library_table
        self._library_rendering = True
        try:
            table.setUpdatesEnabled(False)
            table.setRowCount(0)
            start = self._library_page * self._library_page_size
            page = self._library_view[start:start + self._library_page_size]
            table.setRowCount(len(page))
            for i, data in enumerate(page):
                for col, item in enumerate(self._library_row_items(data)):
                    item.setData(Qt.UserRole, data)
                    # 行号另存一份：PySide6 把 dict 当 QVariantMap 存，data() 读回来
                    # 是**副本**，改它对 _library_view 里的真数据毫无影响（这就是
                    # 「勾了却没加进下载列表、要再点一次添加」的根因）。行号是 int，
                    # 读回来还是同一个值，用它回写才能真正落到数据层。
                    item.setData(Qt.UserRole + 1, start + i)
                    table.setItem(i, col, item)
        finally:
            table.setUpdatesEnabled(True)
            self._library_rendering = False
        self._update_library_page_bar()

    def _update_library_page_bar(self) -> None:
        total = len(self._library_view)
        size = max(1, self._library_page_size)
        pages = max(1, (total + size - 1) // size)
        start = self._library_page * size
        end = min(start + size, total)
        shown = f"第 {start + 1}–{end} 条" if total else "0 条"
        extra = ""
        if (self._library_kw or "").strip():
            extra = f"（筛选中，库内共 {len(self._library_rows)} 条）"
        self.library_page_label.setText(
            f"第 {self._library_page + 1}/{pages} 页 · 共 {total} 条，当前显示 {shown}{extra}"
        )
        self.library_prev_btn.setEnabled(self._library_page > 0)
        self.library_next_btn.setEnabled(self._library_page + 1 < pages)

    def _goto_library_page(self, page: int) -> None:
        pages = max(1, (len(self._library_view) + self._library_page_size - 1) // self._library_page_size)
        page = min(max(int(page), 0), pages - 1)
        if page == self._library_page:
            return
        self._library_page = page
        self._render_library_page()
        self.library_table.scrollToTop()

    def _on_library_page_size_changed(self) -> None:
        size = int(self.library_page_size.currentData() or 200)
        if size == self._library_page_size:
            return
        self._library_page_size = size
        self._library_page = 0
        self._rebuild_library_view()

    def _on_library_header_clicked(self, col: int) -> None:
        """点表头排序：文本列默认升序，时间/大小默认倒序。"""
        if col == 0:
            return
        if col == self._library_sort_col:
            self._library_sort_desc = not self._library_sort_desc
        else:
            self._library_sort_col = col
            self._library_sort_desc = col in (2, 3)
        self._library_page = 0
        self._sync_library_sort_indicator()
        self._rebuild_library_view()

    def _sync_library_sort_indicator(self) -> None:
        order = Qt.DescendingOrder if self._library_sort_desc else Qt.AscendingOrder
        self.library_table.horizontalHeader().setSortIndicator(self._library_sort_col, order)

    def _on_library_item_changed(self, item: QTableWidgetItem) -> None:
        """勾选列变动只回写数据行，不触发重排/重画。"""
        if self._library_rendering or item is None or item.column() != 0:
            return
        checked = item.checkState() == Qt.Checked
        # 按行号回写 _library_view 里的原始 dict。
        # 不能用 item.data(Qt.UserRole)：PySide6 存取 dict 会转成 QVariantMap，
        # 读回来是副本，写进副本等于没写（勾选框看起来已勾，添加时却读不到）。
        idx = item.data(Qt.UserRole + 1)
        if isinstance(idx, int) and 0 <= idx < len(self._library_view):
            self._library_view[idx]["checked"] = checked
            return
        data = item.data(Qt.UserRole)
        if isinstance(data, dict):      # 兜底：极老路径没有行号的情况
            data["checked"] = checked

    def _library_row_items(self, data: dict) -> list[QTableWidgetItem]:
        """一条视频数据 -> 7 个单元格；颜色 / 提示只在这里推导。"""
        orange = QColor("#FF8C00")
        grey = QColor("#909090")
        aid = data.get("aweme_id") or ""
        private_blocked = bool(data.get("private_blocked"))
        is_new = bool(data.get("is_new"))
        stale_known = bool(data.get("stale_known"))
        file_state = data.get("file_state") or ""
        status_text = data.get("status_text") or ""
        local_state = data.get("local_state") or ""
        detect_text = data.get("detect_text")

        # 0) 勾选：私密不可下不可勾，避免勾了也下不来还白跑一遍请求
        check = QTableWidgetItem()
        if private_blocked:
            check.setFlags(Qt.ItemIsEnabled)
        else:
            check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            check.setCheckState(Qt.Checked if data.get("checked") else Qt.Unchecked)

        # 1) 标题
        title_item = QTableWidgetItem(data.get("title") or aid)
        # 2) 发布时间
        if data.get("create_time"):
            time_item = QTableWidgetItem(
                datetime.datetime.fromtimestamp(
                    int(data["create_time"])
                ).strftime("%Y-%m-%d %H:%M")
            )
        else:
            # 老记录没有保存真实发布时间：宁可显示「—」，也不用下载时间冒充
            time_item = QTableWidgetItem("—")
            time_item.setToolTip(
                "这条是旧版本下载的记录，当时没有保存作品的真实发布时间。\n"
                "点「检查账号」或重新打开本页联网核对后会自动补全。"
            )
        # 3) 大小 / 状态 / 路径
        status_color = None
        if private_blocked:
            # 私密/已删除：灰显保留，明确标出"不可下载"，不占未下载计数。
            status_color = grey
            size_text = "-"
            path_text = "-"
            title_item.setForeground(grey)
            title_item.setToolTip(
                "这条作品在平台侧是「仅自己可见/私密」或已删除，拿不到播放地址，暂时无法下载。\n"
                "作品重新公开后，点「检查账号」或重新打开本页会自动变回红色「未下载」。"
            )
        elif is_new:
            size_text = "-"
            path_text = "-"
            if status_text == "网端失效":
                # 新作品在网端已删除/不可见：与已下载作品同一套机制，橙色「网端失效」。
                # is_new 保持 True——账号库新作品数 == 视频库未下载行数不能破。
                status_color = orange
                title_item.setForeground(orange)
            else:
                title_item.setForeground(Qt.red)  # 未下载：标题红色
        else:
            size = int(data.get("size") or 0)
            size_text = _fmt_size(size) if size else "-"
            path_text = data.get("path") or "-"
            if stale_known:
                # 只在账号库失效证据里的作品：本地没有副本可播放，橙色标注
                title_item.setForeground(orange)
                title_item.setToolTip(
                    "这条作品当年在网端出现过，还没下载就消失（删除/隐藏/转私密），"
                    "本地没有副本。账号库的「网端失效」把它算在内。"
                )
                status_color = orange
            elif status_text == "文件缺失":
                # 有下载记录但本地文件缺失：正常显示，状态标注，不标红、不重新下载。
                title_item.setForeground(orange)
                status_color = orange
            elif status_text == "网端失效":
                # 网端确实没有这条作品（本次可信核对，或账号库留有"网端确认空"的硬证据）：
                # 标题与状态列橙色，本地文件照常保留可播放。
                status_color = orange
                title_item.setForeground(orange)
        size_item = QTableWidgetItem(size_text)
        # 「检测缺失」后状态列临时覆盖为 正常/缺失（刷新后复位）
        status_item = QTableWidgetItem(detect_text or status_text)
        if detect_text:
            default_color = self.library_table.palette().color(
                self.library_table.foregroundRole()
            )
            title_item.setForeground(orange if detect_text == "缺失" else default_color)
            status_color = orange if detect_text == "缺失" else None
        if status_color is not None:
            status_item.setForeground(status_color)
        if status_text == "网端失效" and not detect_text:
            if stale_known:
                status_item.setToolTip(
                    "这条作品网端已删除或转为不可见，本地也没有下载过（当年还没下就消失了）。\n"
                    "账号库「网端失效」把它算在内；作品若重新公开，下次核对会自动转回红色「未下载」。"
                )
            elif is_new:
                status_item.setToolTip(
                    "这条作品还在账号库「新作品」里，但网端已删除或转为不可见，"
                    "本地也没有下载，无法再下载。作品若重新公开，下次核对会自动变回红色「未下载」。"
                )
            else:
                status_item.setToolTip(
                    "该作品已从抖音删除或转为不可见，本地文件仍保留、可正常播放。"
                    "这是历史本地副本，网端已无法重新下载。"
                )
        # 本地列：只回答「这台电脑上有没有能播的文件」，与网端是否失效无关。
        local_item = QTableWidgetItem(local_state)
        if local_state == "正常":
            local_item.setToolTip(
                "本地副本在，可正常播放"
                + ("（网端已失效，见「状态」列）" if status_text == "网端失效" else "")
            )
        elif local_state == "缺失":
            local_item.setForeground(orange)
            local_item.setToolTip(
                "有下载记录但文件不在了（可能被移动或清理）。记录保留、不会重复下载，"
                "可先按「保存路径」找一下。"
            )
        else:
            local_item.setForeground(grey)
            local_item.setToolTip(
                "本地没有副本：未下载 / 私密不可下 / 当年没下就消失（只在失效证据里）。"
            )
        path_item = QTableWidgetItem(path_text)
        return [check, title_item, time_item, size_item, status_item, local_item, path_item]

    def _apply_library_filter(self) -> None:
        """搜索框变动：记下关键词，防抖后重算（不在逐键里重排 10 万条）。"""
        if not hasattr(self, "library_search"):
            return
        self._library_kw = self.library_search.text() or ""
        timer = getattr(self, "_library_filter_timer", None)
        if timer is not None:
            timer.start(220)
            return
        self._apply_library_filter_now()

    def _apply_library_filter_now(self) -> None:
        self._library_page = 0
        self._rebuild_library_view()

    def _refresh_library_table(self) -> None:
        """刷新视频库：按当前选中账号重新加载，无选中则清空提示。"""
        self._load_library_checked()

    def _selected_library_row(self) -> dict | None:
        rows = self.library_table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        item = self.library_table.item(row, 1)
        if item is None:
            return None
        data = item.data(Qt.UserRole)
        return data if isinstance(data, dict) else None

    def _on_library_double_clicked(self, row: int, col: int) -> None:
        """双击视频行：用系统默认播放器播放已下载视频（勾选列不触发播放）。"""
        if col == 0:
            return
        item = self.library_table.item(row, 1)
        data = item.data(Qt.UserRole) if item else None
        if not isinstance(data, dict):
            return
        if data.get("stale_known"):
            QMessageBox.information(
                self, "提示",
                "这条作品网端已删除或转为不可见，本地也没有下载过，没有文件可播放。\n"
                "它只是保留在列表里说明「账号库的网端失效」包含它。"
            )
            return
        if data.get("is_new") or not data.get("path"):
            QMessageBox.information(self, "提示", "该视频尚未下载，无本地文件可播放")
            return
        path = Path(data["path"])
        if not path.is_file():
            QMessageBox.warning(self, "文件缺失", f"本地文件不存在：\n{path}")
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(path))  # noqa: S606
            else:
                webbrowser.open(path.as_uri())
            self._log(f"播放视频: {data.get('title') or path.name}")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self, "播放失败", f"无法调用系统播放器：{exc}\n\n文件路径：\n{path}"
            )

    def _open_selected_library(self) -> None:
        rec = self._selected_library_row()
        if not rec:
            QMessageBox.information(self, "提示", "请先在视频库选中一行")
            return
        if rec.get("is_new") or rec.get("stale_known"):
            QMessageBox.information(self, "提示", "该视频尚未下载，无本地文件")
            return
        path = rec.get("path", "")
        if not path:
            return
        folder = Path(path).parent
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))  # noqa: S606
        except Exception:
            webbrowser.open(str(folder))

    def _delete_selected_library(self) -> None:
        rec = self._selected_library_row()
        if not rec:
            QMessageBox.information(self, "提示", "请先在视频库选中一行")
            return
        if rec.get("is_new") or rec.get("stale_known"):
            QMessageBox.information(self, "提示", "该视频尚未下载，无本地文件可删")
            return
        aweme_id = rec.get("aweme_id", "")
        path = rec.get("path", "")
        ret = QMessageBox.question(
            self, "删除视频",
            f"确定删除该视频文件及记录吗？\n{path or aweme_id}",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ret != QMessageBox.Yes:
            return
        if path:
            try:
                Path(path).unlink(missing_ok=True)
                self._log(f"已删除文件: {Path(path).name}")
            except OSError as exc:
                QMessageBox.warning(self, "删除失败", f"文件删除失败：{exc}")
        self.manager.library.remove_downloaded(aweme_id)
        # 删除留痕：写入 non_videos 持久标记（reason=user_deleted）。
        # 之后视频库不再显示、账号检查不再计入新作品、勾选也不会重新下载。
        sec_uid = (self._library_sec_uids or [""])[0]
        self.manager.library.mark_non_video(
            aweme_id, sec_uid,
            str(rec.get("title") or aweme_id),
            reason="user_deleted",
        )
        if sec_uid:
            self.manager.library.remove_new_video(sec_uid, aweme_id)
            self.bridge.event.emit(
                TaskEvent(type="library_non_video_marked", payload={"sec_uids": [sec_uid]})
            )
        self._log(f"已删除并标记跳过（不再显示/下载）: {aweme_id[:12]}")
        self._library_rows = [r for r in self._library_rows if r.get("aweme_id") != aweme_id]
        self._rebuild_library_view()
        self._update_library_stat()

    def _detect_missing(self) -> None:
        """逐条核对本地文件是否还在（全量数据，不只看当前页）。"""
        lib = self.manager.library
        # 先把各账号目录重新扫一遍（清掉旧缓存，拿真实现状），再逐条判定
        lib.clear_fs_cache()
        if ids := [r.get("aweme_id", "") for r in self._library_rows
                   if isinstance(r, dict) and not r.get("is_new") and r.get("path")]:
            lib.prefetch_file_states(ids)
        missing = 0
        checked_total = 0
        for data in self._library_rows:
            if not isinstance(data, dict) or data.get("is_new"):
                continue
            checked_total += 1
            exists = lib.file_state(data.get("aweme_id", "")) == "ok"
            data["exists"] = exists
            # 状态列临时覆盖为 正常/缺失（与改造前一致，刷新后复位）
            data["detect_text"] = "正常" if exists else "缺失"
            if not exists:
                missing += 1
        self._render_library_page()
        self._update_library_stat()
        if missing:
            self._log(f"检测到 {missing} 个文件缺失（标题与状态列已标记为橙色「缺失」）")
        else:
            self._log(f"缺失检测完成：{checked_total} 个已下载文件全部存在")

    def _select_all_library(self) -> None:
        """全选：勾选全部视频（跨页保持；私密不可下的行不勾）。"""
        n = 0
        for data in self._library_rows:
            if data.get("private_blocked"):
                continue
            data["checked"] = True
            n += 1
        self._render_library_page()
        self._log(f"视频库：已全选 {n} 条视频（翻页保持勾选）")

    def _unselect_all_library(self) -> None:
        """全不选：清空全部勾选（跨页）。"""
        for data in self._library_rows:
            data["checked"] = False
        self._render_library_page()
        self._log("视频库：已取消全部勾选")


    def _add_checked_library(self) -> None:
        """将视频库勾选的视频（未下载/缺失均可）按账号分组添加到下载列表，不直接下载（统一由下载列表「开始下载」触发）。"""
        if not self._library_sec_uids:
            QMessageBox.information(self, "提示", "请先在账号库选中账号")
            return
        # 添加防抖：3 秒内重复点击忽略，避免连点重复拉详情触发风控
        now = time.monotonic()
        if now - self._last_add_library_at < 3.0:
            self._log("点击过于频繁，请 3 秒后再试（防风控）")
            return
        self._last_add_library_at = now
        groups: dict[str, list[dict]] = {}
        # 勾选状态在数据行上，跨页勾选也能一次性入列
        for data in self._library_rows:
            if not isinstance(data, dict) or not data.get("checked"):
                continue
            # 私密不可下：勾选也不算，直接排除（避免白跑一遍必然失败的请求）。
            if data.get("private_blocked"):
                continue
            # 入列口径统一走 _download_action_for_row：恢复后本地已有 → enqueue=False，
            # 直接跳过下载；本地没有（未下载/文件缺失）→ True 可下载。
            # 兼容走其它入口构造、没有 enqueue 字段的行（退回原 is_new/exists 判断）。
            if "enqueue" in data:
                if not data.get("enqueue"):
                    continue
            elif not (data.get("is_new") or data.get("exists") is False):
                continue
            groups.setdefault(data.get("sec_uid", ""), []).append(
                {
                    "aweme_id": data.get("aweme_id", ""),
                    "title": data.get("title", ""),
                    "create_time": data.get("create_time", 0),
                    "author": data.get("author", ""),
                    "url": data.get("url", ""),
                    "cover_url": data.get("cover_url", ""),
                    "duration": data.get("duration", 0),
                    "is_image_post": bool(data.get("is_image_post")),
                    "url_checked": bool(data.get("url_checked")),
                }
            )
        if not groups:
            QMessageBox.information(self, "提示", "请先勾选「未下载」或「缺失」的视频")
            return
        total = sum(len(v) for v in groups.values())
        self._save_settings(silent=True)
        self._log(f"已提交 {total} 条视频到下载列表（{len(groups)} 个账号），逐条入列进度见下方日志")
        for sec_uid, videos in groups.items():
            self.manager.download_aweme_list(sec_uid, videos, auto_start=False)

    # ---------------- 下载页按钮动作 ----------------

    def _open_cookie_tab(self) -> None:
        """打开内置浏览器扫码登录窗口；手动粘贴 Cookie 面板保留在右侧作兜底。"""
        from gui.login_window import LoginWindow

        win = LoginWindow(self)
        win.login_succeeded.connect(self._refresh_cookie_status)
        win.exec()
        self._refresh_cookie_status()

    def _on_parse(self) -> None:
        text = self.link_edit.toPlainText().strip()
        if not text:
            QMessageBox.information(self, "提示", "请先粘贴抖音链接")
            return
        # 解析防抖：3 秒内重复点击直接忽略，避免连点触发高频请求
        now = time.monotonic()
        if now - self._last_parse_at < 3.0:
            self._log("点击过于频繁，请 3 秒后再试（防风控）")
            return
        self._last_parse_at = now
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            QMessageBox.information(self, "提示", "未识别到有效链接")
            return
        self.manager.parse_links(lines)
        self._log(f"已提交 {len(lines)} 条链接解析")

    def _collect_checked_items(self) -> list[tuple[str, VideoItem]]:
        """收集勾选行对应的 (task_id, item)。"""
        result: list[tuple[str, VideoItem]] = []
        for (task_id, aweme_id), row in self._row_index.items():
            check = self.table.item(row, 0)
            if check and check.checkState() == Qt.Checked:
                task = self.manager.get_task(task_id)
                if task:
                    for item in task.items:
                        if item.aweme_id == aweme_id:
                            result.append((task_id, item))
                            break
        return result

    def _on_start(self) -> None:
        checked = self._collect_checked_items()
        if not checked:
            QMessageBox.information(self, "提示", "请先勾选要下载的条目（解析后自动全选）")
            return
        # 保存最新设置
        self._save_settings(silent=True)
        task_ids = sorted({tid for tid, _ in checked})
        self.manager.start_download(task_ids)
        self._log(f"开始下载 {len(checked)} 条视频（{len(task_ids)} 个任务）")

    def _check_all_accounts(self) -> None:
        """「检查全部」：跳过已注销/被重置的账号。

        注意必须经这一层转发：QPushButton.clicked 会带一个 checked(bool)，
        直接连到 check_all_accounts(skip_dead=True) 会把 False 塞进 skip_dead，
        死号就又回到批量检查里了。
        """
        self.manager.check_all_accounts(skip_dead=True)

    def _on_auto_download_toggled(self, on: bool) -> None:
        """自动下载开关：同步到 manager 并持久化，重启后保持上次选择。"""
        self.auto_dl_btn.setText("自动下载：开" if on else "自动下载：关")
        self.manager.set_auto_download(on)
        _ui_settings().setValue("auto_download", "1" if on else "0")
        if on:
            self._log("提示：自动下载已开启，发现新作品会直接开始下载；"
                      "不想立刻下载时请先关掉开关")

    def _restore_auto_download(self) -> None:
        """启动时恢复上次的自动下载开关状态（默认关）。"""
        on = str(_ui_settings().value("auto_download", "0")).strip() in ("1", "true", "True")
        self.auto_dl_btn.blockSignals(True)
        self.auto_dl_btn.setChecked(on)
        self.auto_dl_btn.setText("自动下载：开" if on else "自动下载：关")
        self.auto_dl_btn.blockSignals(False)
        self.manager.auto_download = on

    def _set_all_checked(self, checked: bool) -> None:
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item:
                item.setCheckState(Qt.Checked if checked else Qt.Unchecked)

    def _clear_table(self) -> None:
        self.table.setRowCount(0)
        self._row_index.clear()
        self._task_rows.clear()
        self._log("表格已清空")

    def _open_download_dir(self) -> None:
        path = self.dir_edit.text().strip() or config.get("download_dir")
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
            os.startfile(path)  # noqa: S606
        except Exception:
            webbrowser.open(str(Path(path)))

    def _choose_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择下载目录", self.dir_edit.text())
        if path:
            self.dir_edit.setText(path)

    def _save_settings(self, silent: bool = False) -> None:
        config.set("download_dir", self.dir_edit.text().strip() or config.get("download_dir"))
        config.set("concurrency", self.concurrency_spin.value())
        config.set("use_watermark", self.watermark_check.isChecked())
        config.set("max_retry", self.retry_spin_box.value())
        if not silent:
            self._log("设置已保存")

    def _save_cookie(self) -> None:
        cookie = self.cookie_edit.toPlainText().strip()
        config.save_cookie(cookie)
        self._refresh_cookie_status()
        self._log("Cookie 已保存" + (f"（{len(cookie)} 字符）" if cookie else "（已清空）"))

    def _clear_cookie(self) -> None:
        self.cookie_edit.clear()
        config.save_cookie("")
        self._refresh_cookie_status()
        self._log("Cookie 已清空")

    def _log(self, message: str) -> None:
        self.log_view.append(f"[{_now()}] {message}")

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._transfer_thread is not None and self._transfer_thread.isRunning():
            QMessageBox.information(self, "请稍候", "数据备份 / 恢复正在进行中，完成后才能关闭软件。")
            event.ignore()
            return
        self.manager.stop()
        super().closeEvent(event)


def _now() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")
