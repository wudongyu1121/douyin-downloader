# -*- coding: utf-8 -*-
"""下载器：并发下载、断点续传、失败重试（指数退避）。"""

from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path

import requests

from .config import config
from .http import BROWSER_UA, IMPERSONATE, HttpSession
from .models import TaskStatus, VideoItem

logger = logging.getLogger(__name__)

_CHUNK_SIZE = 1024 * 256  # 256KB


class Downloader:
    """多线程下载控制器。"""

    def __init__(self, concurrency: int | None = None, on_progress=None, on_finished=None) -> None:
        self.max_workers = concurrency or int(config.get("concurrency") or 3)
        self.on_progress = on_progress          # func(item)
        self.on_finished = on_finished          # func(item)
        self._semaphore = threading.Semaphore(self.max_workers)
        # CDN 请求走同一套浏览器指纹：过去这里是 "Mozilla/5.0"，同一个 IP 下
        # 与 API 的完整 Chrome UA 并排出现，是最明显的一处身份矛盾。
        # 不带站点 Cookie —— 真实浏览器拉媒体文件时也不带。
        self._session = HttpSession(cookie="", timeout=float(config.get("timeout") or 30))
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._stop_event = threading.Event()

    def pause(self) -> None:
        self._pause_event.clear()

    def resume(self) -> None:
        self._pause_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._pause_event.set()

    def reset(self) -> None:
        self._stop_event.clear()
        self._pause_event.set()

    def _wait_if_paused(self) -> bool:
        while not self._pause_event.is_set():
            if self._stop_event.is_set():
                return False
            time.sleep(0.2)
        return not self._stop_event.is_set()

    def download_item(self, item: VideoItem) -> None:
        """下载单个视频（阻塞）。"""
        if not item.url:
            item.status = TaskStatus.FAILED
            item.error = "无水印播放地址为空（可能为图文或已失效）"
            self._notify(item)
            return
        if not self._wait_if_paused():
            item.status = TaskStatus.PAUSED
            self._notify(item)
            return

        item.status = TaskStatus.DOWNLOADING
        self._notify(item)

        try:
            Path(item.save_dir).mkdir(parents=True, exist_ok=True)
            final_path = Path(item.save_dir) / item.filename
            part_path = Path(item.save_dir) / (item.filename + ".part")

            max_retry = int(config.get("max_retry") or 3)
            for attempt in range(1, max_retry + 1):
                if self._stop_event.is_set():
                    item.status = TaskStatus.PAUSED
                    self._notify(item)
                    return
                try:
                    self._download_once(item, final_path, part_path)
                    if self._stop_event.is_set():
                        item.status = TaskStatus.PAUSED
                        self._notify(item)
                        return
                    item.status = TaskStatus.SUCCESS
                    item.local_path = str(final_path)
                    item.progress = 100.0
                    self._notify(item)
                    return
                except requests.RequestException as exc:
                    if attempt < max_retry:
                        wait = min(2 ** attempt, 15)
                        logger.warning("[%s] 第%d次失败: %s，%ds后重试", item.aweme_id, attempt, exc, wait)
                        item.error = f"重试中({attempt}/{max_retry})"
                        self._notify(item)
                        for _ in range(wait * 5):
                            if self._stop_event.is_set():
                                break
                            time.sleep(0.2)
                        if not self._wait_if_paused():
                            item.status = TaskStatus.PAUSED
                            self._notify(item)
                            return
                    else:
                        item.status = TaskStatus.FAILED
                        item.error = f"下载失败: {exc}"
                        self._notify(item)
                        return
            item.status = TaskStatus.FAILED
            item.error = "下载失败（重试次数用尽）"
            self._notify(item)
        except Exception as exc:  # noqa: BLE001
            # 非网络异常（磁盘/文件名/权限）过去完全静默：GUI 只闪一下失败，
            # 日志里一个字都没有，事后无从追查。这里必须落一条 WARNING。
            logger.warning("[%s] 下载失败(本地写入): %s", item.aweme_id, exc)
            item.status = TaskStatus.FAILED
            item.error = f"异常: {exc}"
            self._notify(item)

    def _download_once(self, item: VideoItem, final_path: Path, part_path: Path) -> None:
        """单次下载，支持断点续传。"""
        headers = {
            "User-Agent": BROWSER_UA,
            "Referer": "https://www.douyin.com/",
            "Accept": "*/*",
            "Sec-Fetch-Dest": "video",
            "Sec-Fetch-Mode": "no-cors",
            "Sec-Fetch-Site": "cross-site",
            "Range": "bytes=0-",
        }
        existed = 0
        if part_path.exists():
            existed = part_path.stat().st_size

        if existed > 0 and final_path.exists() and final_path.stat().st_size > 0:
            # 已完成的 .part 与最终文件共存，跳过
            return

        if final_path.exists() and final_path.stat().st_size > 0:
            return

        headers["Range"] = f"bytes={existed}-"
        resp = self._session.get(
            item.url,
            headers=headers,
            stream=True,
            timeout=float(config.get("timeout") or 30),
        )
        resp.raise_for_status()

        # 服务器不支持 Range 时从头下载
        if existed > 0 and resp.status_code != 206:
            existed = 0
            part_path.unlink(missing_ok=True)

        total = existed + int(resp.headers.get("Content-Length", 0) or 0)
        if item.size == 0 and total:
            item.size = total
        downloaded = existed

        with open(part_path, "ab" if existed else "wb") as fh:
            for chunk in resp.iter_content(chunk_size=_CHUNK_SIZE):
                if not chunk:
                    continue
                if not self._wait_if_paused():
                    resp.close()
                    raise requests.RequestException("用户暂停")
                if self._stop_event.is_set():
                    resp.close()
                    raise requests.RequestException("用户停止")
                fh.write(chunk)
                downloaded += len(chunk)
                if total:
                    item.progress = min(downloaded / total * 100.0, 99.0)
                self._notify(item)

        if part_path.exists() and part_path.stat().st_size > 0:
            part_path.replace(final_path)

    def _notify(self, item: VideoItem) -> None:
        if self.on_progress:
            try:
                self.on_progress(item)
            except Exception:
                pass

    # ---------- 并发入口 ----------

    def submit(self, items: list[VideoItem]) -> None:
        """并发下载一批视频（阻塞至全部完成）。"""
        threads: list[threading.Thread] = []
        for item in items:
            if item.status in (TaskStatus.SUCCESS, TaskStatus.SKIPPED):
                continue
            if self._stop_event.is_set():
                item.status = TaskStatus.PAUSED
                self._notify(item)
                continue
            t = threading.Thread(target=self._worker, args=(item,), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

    def _worker(self, item: VideoItem) -> None:
        with self._semaphore:
            self.download_item(item)
        if self.on_finished:
            try:
                self.on_finished(item)
            except Exception:
                pass


def sanitize_filename(name: str) -> str:
    """文件名清洗。"""
    clean = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name).strip()
    clean = re.sub(r"\s+", " ", clean)
    return clean[:80] or "无标题"
