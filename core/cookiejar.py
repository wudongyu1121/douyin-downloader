# -*- coding: utf-8 -*-
"""从内置浏览器 profile 的 Cookies 库读出**全量** cookie。

扫码登录窗口用 ``QWebEngineCookieStore.cookieAdded`` 收集 cookie，它只覆盖
「本次会话新增/变更」的部分；profile 里早就持久化好的设备级 cookie
（``UIFID`` / ``UIFID_TEMP`` / ``x-web-secsdk-uid`` 等）不会再发一次信号，
于是保存下来的 jar 只有 30 来个字段、缺 UIFID —— 下一次请求直接报
「缺少 UIFID Cookie，无法生成 x-secsdk-web-signature」，整个解析链路瘫痪。

所以保存前再从 profile 的 Cookies 库补齐一次：库里的明文 ``value`` 直接取，
``encrypted_value`` 非空的（浏览器用 DPAPI 加密）跳过，等下一轮 cookieAdded 或
下次启动再补。浏览器可能正在写库（-journal 未合并），先复制到临时文件再读。
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

#: 设备级身份 cookie，缺了就无法生成 x-secsdk-web-signature
UIFID_NAMES: tuple[str, ...] = ("UIFID", "UIFID_TEMP", "UIFIDTEMP", "uifid", "uifid_temp")


def read_profile_cookies(db_path: str | Path, retries: int = 3,
                         wait: float = 0.3) -> dict[str, str]:
    """读出 profile Cookies 库里所有明文 cookie（name -> value）。"""
    src = Path(db_path)
    jar: dict[str, str] = {}
    for attempt in range(1, retries + 1):
        if not src.is_file():
            return jar
        tmp = Path(tempfile.gettempdir()) / f"_wb_ck_{time.time_ns()}.db"
        try:
            shutil.copy2(src, tmp)
            with sqlite3.connect(str(tmp)) as con:
                rows = con.execute("SELECT name, value FROM cookies").fetchall()
            for name, value in rows:
                name = (name or "").strip()
                if name and value:          # 加密项 value 为空，留给内存收集
                    jar[name] = value
            return jar
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取 profile cookie 库失败（第%d次）：%s", attempt, exc)
            time.sleep(wait)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    return jar


def has_uifid(jar: dict[str, str]) -> bool:
    return any(jar.get(n) for n in UIFID_NAMES)


def parse_cookie(cookie: str) -> dict[str, str]:
    """把 ``a=1; b=2`` 形式的 cookie 串解析成字典。"""
    jar: dict[str, str] = {}
    for part in (cookie or "").split(";"):
        if "=" in part:
            name, value = part.split("=", 1)
            name = name.strip()
            if name:
                jar[name] = value.strip()
    return jar


__all__ = ["read_profile_cookies", "has_uifid", "parse_cookie", "UIFID_NAMES"]
