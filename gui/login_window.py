# -*- coding: utf-8 -*-
"""内置浏览器扫码登录窗口：内嵌抖音网页版，扫码后自动捕获 Cookie 并保存。

登录会话使用独立持久化 profile，下次打开登录窗口时仍保持登录态。
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from PySide6.QtCore import QTimer, QUrl, Signal
from PySide6.QtGui import QIcon
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from core.config import CONFIG_DIR, config
from core.cookiejar import has_uifid, read_profile_cookies
from core.http import BROWSER_UA

logger = logging.getLogger(__name__)

# 抖音网页版主页：右上角有「登录」按钮，点击后弹出扫码二维码
LOGIN_URL = "https://www.douyin.com/"
# 出现任一字段即判定为已登录（sessionid / sid_guard 为登录态强凭证）
_LOGIN_KEYS = ("sessionid", "sid_guard")

# 覆盖 QtWebEngine 内置 Chromium 的 UA：抖音对过旧 Chromium UA 会提示「浏览器版本过低」。
# 直接复用 core.http.BROWSER_UA —— 登录、解析、下载必须是同一个身份，
# 三个地方各写一份版本号迟早会漂移。
CHROME_UA = BROWSER_UA

# 登录成功时顺手采集真实浏览器参数（屏幕 / 核数 / 内存 / 语言）。
# 公共参数里这些值过去是写死的，与实际机器不符时与 s_v_web_id 背后的设备画像矛盾。
_FP_JS = """
(() => {
  try {
    const s = window.screen || {};
    const n = navigator || {};
    return {
      screen: { width: s.width, height: s.height,
                availWidth: s.availWidth, availHeight: s.availHeight,
                colorDepth: s.colorDepth },
      hardwareConcurrency: n.hardwareConcurrency,
      deviceMemory: n.deviceMemory,
      language: n.language,
      languages: n.languages,
      platform: n.platform,
      devicePixelRatio: window.devicePixelRatio,
      timezone: (Intl.DateTimeFormat().resolvedOptions() || {}).timeZone,
      userAgent: n.userAgent
    };
  } catch (e) { return null; }
})()
"""


class LoginWindow(QDialog):
    """内嵌浏览器扫码登录窗口。"""

    login_succeeded = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("抖音扫码登录")
        # 显式设置窗口图标：打包后从 _MEIPASS 取，开发时取项目根目录
        if getattr(sys, "frozen", False):
            icon_path = Path(getattr(sys, "_MEIPASS")) / "assets" / "app.ico"
        else:
            icon_path = Path(__file__).resolve().parent.parent / "assets" / "app.ico"
        self.setWindowIcon(QIcon(str(icon_path)))
        self.resize(640, 780)

        self._done = False
        self._cookies: dict[str, str] = {}
        self._pending: dict[str, str] = {}

        self._build_ui()

        # 独立持久化 profile：登录态跨窗口复用
        self.profile = QWebEngineProfile("douyin_login", self)
        self.profile.setPersistentStoragePath(str(CONFIG_DIR / "webprofile"))
        self.profile.setPersistentCookiesPolicy(QWebEngineProfile.ForcePersistentCookies)
        # 覆盖 UA，规避「浏览器版本过低」拦截
        self.profile.setHttpUserAgent(CHROME_UA)
        logger.info(
            "登录窗口创建: 内置Chromium=%s 伪装UA=%s profile=%s",
            self.profile.httpUserAgent()[:80],
            CHROME_UA[:60],
            CONFIG_DIR / "webprofile",
        )

        page = QWebEnginePage(self.profile, self)
        self.view.setPage(page)
        self.cookie_store = self.profile.cookieStore()
        self.cookie_store.cookieAdded.connect(self._on_cookie_added)

        # 先把持久化 cookie 载入内存（登录过的话会立即命中）
        self.cookie_store.loadAllCookies()
        QTimer.singleShot(1000, self._check_existing_login)

        self.view.load(QUrl(LOGIN_URL))
        self._check_timer = QTimer(self)
        self._check_timer.timeout.connect(self._check_login)
        self._check_timer.start(3000)

    # ---------------- UI ----------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        self.status_label = QLabel(
            "请点击页面右上角「登录」按钮，用抖音 App 扫码。\n登录成功后本窗口会自动保存 Cookie 并关闭。"
        )
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(
            "background: #fff7e6; color: #ad6800; padding: 8px; font-size: 13px; border-radius: 4px;"
        )
        root.addWidget(self.status_label)

        self.view = QWebEngineView()
        root.addWidget(self.view, 1)

        bottom = QHBoxLayout()
        hint = QLabel("登录会话会保留，下次打开无需重复扫码")
        hint.setStyleSheet("color: #888; font-size: 12px;")
        bottom.addWidget(hint)
        bottom.addStretch(1)
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.reject)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)

    # ---------------- Cookie 捕获 ----------------

    def _on_cookie_added(self, cookie: QNetworkCookie) -> None:
        """实时收集浏览器 cookie（含 HttpOnly）。"""
        name = bytes(cookie.name()).decode("utf-8", "ignore")
        value = bytes(cookie.value()).decode("utf-8", "ignore")
        if not name:
            return
        if name == "sessionid" and value == "":
            # sessionid 被清空视为退出登录
            self._cookies.pop(name, None)
            return
        if name and value:
            self._cookies[name] = value
        if not self._done and name in _LOGIN_KEYS and value:
            self._finish("登录成功，Cookie 已保存")

    def _check_existing_login(self) -> None:
        """打开窗口时若 profile 里已有登录态，直接保存复用。"""
        if not self._done and any(k in self._cookies for k in _LOGIN_KEYS):
            self._finish("检测到已有登录态，Cookie 已保存")

    def _check_login(self) -> None:
        """兜底轮询：cookieAdded 遗漏时靠定时器补判定。"""
        if not self._done and any(k in self._cookies for k in _LOGIN_KEYS):
            self._finish("登录成功，Cookie 已保存")

    def _finish(self, message: str) -> None:
        """登录成功收尾：标记完成、停止轮询，短暂缓冲后保存并关闭。"""
        if self._done:
            return
        self._done = True
        self._check_timer.stop()
        self.status_label.setText(message + "，正在保存 Cookie…")
        self.status_label.setStyleSheet(
            "background: #e6f4ea; color: #188038; padding: 8px; font-size: 13px; font-weight: bold; border-radius: 4px;"
        )
        # 延迟保存：等 cookieAdded 把登录态 cookie 收齐（sessionid/sid_guard 到达顺序不定）
        QTimer.singleShot(1200, self._do_save)

    def _do_save(self) -> None:
        """先采集真实浏览器参数，再保存 Cookie（JS 没回也算，指纹缺失只影响参数精度）。"""
        self._saved = False
        try:
            page = self.view.page() if self.view is not None else None
            if page is not None:
                page.runJavaScript(_FP_JS, self._on_fp_collected)
        except Exception as exc:  # noqa: BLE001
            logger.debug("采集浏览器指纹失败: %s", exc)
        # 兜底：1.2 秒内 JS 没回调就直接保存，不让登录流程卡住
        QTimer.singleShot(1200, self._save_cookie_now)

    def _on_fp_collected(self, result) -> None:
        try:
            if isinstance(result, dict) and result.get("screen"):
                config.save_browser_fp(result)
                logger.info(
                    "浏览器指纹已保存：screen=%sx%s cores=%s mem=%s lang=%s",
                    (result.get("screen") or {}).get("width"),
                    (result.get("screen") or {}).get("height"),
                    result.get("hardwareConcurrency"),
                    result.get("deviceMemory"),
                    result.get("language"),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("保存浏览器指纹失败: %s", exc)
        self._save_cookie_now()

    def _save_cookie_now(self) -> None:
        """把收集到的 Cookie 合并 profile 里已持久化的全量 Cookie 后写入配置。

        只存 cookieAdded 收集到的 30 来个字段会丢掉 profile 里早就存在的设备级
        cookie（UIFID 等），保存后所有接口都会报「缺少 UIFID Cookie」。
        """
        if getattr(self, "_saved", False):
            return
        self._saved = True
        # profile 里持久化的全量 cookie 打底，内存里刚捕获的覆盖（更新）
        jar = read_profile_cookies(CONFIG_DIR / "webprofile" / "Cookies")
        jar.update(self._cookies)
        if not jar:
            return
        cookie_str = "; ".join(f"{k}={v}" for k, v in jar.items())
        config.save_cookie(cookie_str)
        logger.info("Cookie 已保存：%d 个字段，UIFID=%s", len(jar), "有" if has_uifid(jar) else "无")
        if not has_uifid(jar):
            logger.warning(
                "保存的 Cookie 缺少 UIFID（profile 里也没读到明文值），"
                "解析会报「缺少 UIFID Cookie」；请在登录窗口里刷新一下主页后再试",
            )
        self.status_label.setText("Cookie 已保存，窗口即将关闭")
        self.login_succeeded.emit()
        QTimer.singleShot(900, self.accept)
