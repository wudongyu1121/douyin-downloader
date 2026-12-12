# -*- coding: utf-8 -*-
r"""配置管理：下载目录、并发数、Cookie 持久化等。

v2：数据全部集中到 exe 旁的便携目录 DouyinDownloader_Data\
  - config.json / cookie.txt / library.json / logs\ / webprofile\
  - 首次启动自动从 %APPDATA%\DouyinDownloader 迁移旧数据（保留旧目录）
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

APP_NAME = "DouyinDownloader"
DATA_DIR_NAME = "DouyinDownloader_Data"

# 旧版数据目录：%APPDATA%\DouyinDownloader
LEGACY_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / APP_NAME


def _locate_data_dir() -> Path:
    """便携数据目录：
    - 打包后（PyInstaller frozen）：exe 所在目录/DouyinDownloader_Data
    - 源码运行：项目根/DouyinDownloader_Data
    """
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent.parent  # core/config.py -> 项目根
    return base / DATA_DIR_NAME


CONFIG_DIR = _locate_data_dir()
CONFIG_FILE = CONFIG_DIR / "config.json"
COOKIE_FILE = CONFIG_DIR / "cookie.txt"
BROWSER_FP_FILE = CONFIG_DIR / "browser_fp.json"


def _migrate_legacy() -> None:
    """首次启动时把 %APPDATA%\\DouyinDownloader 旧数据复制到便携目录。"""
    if CONFIG_FILE.exists() or COOKIE_FILE.exists():
        return
    if not LEGACY_DIR.exists():
        return
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        for name in ("config.json", "cookie.txt"):
            src = LEGACY_DIR / name
            if src.exists() and not (CONFIG_DIR / name).exists():
                shutil.copy2(src, CONFIG_DIR / name)
                logger.info("已迁移 %s -> %s", src, CONFIG_DIR / name)
        for sub in ("logs", "webprofile"):
            src = LEGACY_DIR / sub
            dst = CONFIG_DIR / sub
            if src.is_dir() and not dst.exists():
                shutil.copytree(src, dst, dirs_exist_ok=True)
                logger.info("已迁移目录 %s -> %s", src, dst)
    except Exception as exc:  # noqa: BLE001
        logger.warning("迁移旧数据失败: %s", exc)


class AppConfig:
    """本地配置读写（JSON）。"""

    DEFAULTS = {
        "download_dir": str(CONFIG_DIR / "下载视频"),
        "concurrency": 3,
        "use_watermark": False,
        "max_retry": 3,
        "timeout": 30,
    }

    def __init__(self) -> None:
        _migrate_legacy()
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        self._data: dict = dict(self.DEFAULTS)
        self.load()

    def load(self) -> None:
        try:
            if CONFIG_FILE.exists():
                raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                merged = dict(self.DEFAULTS)
                merged.update({k: v for k, v in raw.items() if k in self.DEFAULTS})
                self._data = merged
        except Exception:
            self._data = dict(self.DEFAULTS)

    def save(self) -> None:
        try:
            CONFIG_FILE.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    def get(self, key: str):
        return self._data.get(key, self.DEFAULTS.get(key))

    def set(self, key: str, value) -> None:
        self._data[key] = value
        self.save()

    # ---- Cookie ----

    def save_cookie(self, cookie: str) -> None:
        try:
            COOKIE_FILE.write_text(cookie.strip(), encoding="utf-8")
        except Exception:
            pass

    def load_cookie(self) -> str:
        try:
            if COOKIE_FILE.exists():
                return COOKIE_FILE.read_text(encoding="utf-8").strip()
        except Exception:
            pass
        return ""

    def cookie_dict(self) -> dict[str, str]:
        """把 Cookie 字符串解析为 dict（供 requests 使用）。"""
        cookie = self.load_cookie()
        result: dict[str, str] = {}
        if not cookie:
            return result
        for part in cookie.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            key, _, value = part.partition("=")
            result[key.strip()] = value.strip()
        return result

    # ---- 浏览器指纹（登录窗口采集的真实值）----
    #
    # 公共参数里的 screen / cpu 核数 / 内存过去是写死的（2560x1080 / 24 核 / 8G），
    # 与登录那台机器实际值不一致时，query 参数和 s_v_web_id 背后的设备画像就矛盾。
    # 登录窗口用 runJavaScript 采集一次落盘，之后所有请求都按真实值走。

    def save_browser_fp(self, fp: dict) -> None:
        try:
            BROWSER_FP_FILE.write_text(
                json.dumps(fp, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("保存浏览器指纹失败: %s", exc)

    def load_browser_fp(self) -> dict:
        try:
            if BROWSER_FP_FILE.exists():
                data = json.loads(BROWSER_FP_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:  # noqa: BLE001
            pass
        return {}


config = AppConfig()
