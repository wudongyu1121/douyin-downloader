# -*- coding: utf-8 -*-
"""任务管理：链接解析、下载编排、状态分发。"""

from __future__ import annotations

import json
import logging
import os
import random
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

from . import human
from .api import DouyinClient, DouyinError
from .config import CONFIG_DIR, config
from .downloader import Downloader
from .library import REASON_PRIVATE, library
from .models import (DownloadTask, ItemType, ParseResult, TaskStatus, VideoItem,
                     is_non_video, tail_result_accepted)

logger = logging.getLogger(__name__)

# 抖音 CDN 直链自带签名时间 dy_q，超龄后一律 403 Forbidden。
# 主页缓存里的直链放上几天再用就是这个下场，所以下载前先换新链。
URL_TTL_SEC = 20 * 60


@dataclass
class TaskEvent:
    """UI 可消费的任务事件。"""

    type: str            # task_added / task_updated / item_updated / log / parse_done / accounts_updated / videos_updated / check_done / download_finished
    task_id: str = ""
    message: str = ""
    payload: object = None


class TaskManager:
    """管理解析与下载的并发调度。"""

    def __init__(self, on_event: Callable[[TaskEvent], None] | None = None) -> None:
        self.on_event = on_event
        self._lock = threading.RLock()
        self.tasks: dict[str, DownloadTask] = {}
        self._downloader: Downloader | None = None
        self._stop_download = threading.Event()
        self.library = library
        # 视频库按账号加载的短期缓存：{sec_uid: (时间, [VideoItem], 是否完整列表)}
        # 第 3 项是"这次把主页翻到底了"的凭据。补直链的定向拉取（want_ids /
        # max_pages / empty_stop）只拿回最近一段，标 False，绝不能被视频库
        # 核对当成完整网端列表——否则本地 169 条会被误判 154 条"网端失效"。
        self._video_cache: dict[str, tuple[float, list[VideoItem], bool]] = {}
        # 正在运行的下载线程计数：>0 表示下载进行中（用于挂起视频库自动刷新，防风控）
        self._download_running = 0
        # 正在进行的检查计数（手动检查 / 空闲自动检测共用互斥，防止并发拉主页触发风控）
        self._checking = 0
        # 正在解析链接的线程数：导入数据前必须避开，防止解析结果覆盖刚恢复的库
        self._parsing = 0
        # 后台补齐直链的线程数：补链期间视频库不联网核对（浏览器会话叠加会触发风控）
        self._detail_filling = 0
        # 手动操作繁忙截止时间：用户点解析/检查/添加/下载后的一段时间内不启动自动检测
        self._manual_busy_until = 0.0
        # 空闲自动检测守护线程
        self._auto_check_stop = threading.Event()
        self._auto_check_thread: threading.Thread | None = None
        # 自动下载开关：检查发现新作品后是否自动拉取并开始下载（默认关，
        # 保持"先看再下"的默认行为；开关状态由界面持久化）
        self.auto_download = False
        # 账号主页作品列表持久化缓存（便携数据目录内，秒开渲染 + 后台异步刷新）
        self._home_cache_file = Path(CONFIG_DIR) / "home_cache.json"
        self._home_cache: dict = self._load_home_cache()
        # 风控冷却：同一账号拉取失败/incomplete 后，cooldown 秒内不再请求网端，
        # 直接用本地视频库显示，避免连续点选反复触发抖音限流。
        self._fetch_cooldown: dict[str, float] = {}
        self._fetch_cooldown_sec = 120.0
        # 主页列表接口（/aweme/post/）限额窗口：一旦返回 HTTP 200 空响应，
        # 该接口会被抖音按"接口维度"限流一段时间（详情接口仍可用）。
        # 窗口内不再打主页接口，直链刷新改走详情接口，避免持续踩限流把窗口拖长。
        self._post_blocked_until = 0.0
        self._post_block_sec = 600.0
        # 主页接口全局闸门：并发压到 1，相邻请求间隔 2~4 秒。
        # 2026-12-12 实测并发 4 次/秒、一小时近 800 次后接口直接 444（WAF 拒绝），
        # 而详情接口同时全部正常——说明平台对 /aweme/post/ 有独立的高压风控。
        # RLock：_home_fetch 要全程持锁保证并发 1，而翻页过程中每页又调一次
        # 同一个节流函数——可重入才不至于自己把自己锁死。
        self._post_gate = threading.RLock()
        self._last_post_ts = 0.0
        self._post_post_gap = (2.0, 4.0)
        # 连续失败次数：决定退避时长（600s → 1800s → 3600s）
        self._post_strikes = 0
        # 连续「空列表但 has_more=1」的账号数：连续 3 个即判接口被软限流
        self._post_empty_streak = 0
        self._load_post_block()

    def set_event_handler(self, handler: Callable[[TaskEvent], None]) -> None:
        self.on_event = handler

    def is_busy(self) -> bool:
        """是否有解析/下载/检测/补链任务在运行（导入数据前需避开，防止写库冲突）。"""
        return (
            self._download_running > 0
            or self._checking > 0
            or self._parsing > 0
            or self._detail_filling > 0
        )

    def is_library_check_busy(self) -> bool:
        """视频库是否应暂缓联网核对。

        下载、后台补齐直链、主页解析、账号检查都在访问网端；此时再拉主页
        最容易触发风控，拿到空列表后会把本地作品整批误标"已失效"。
        """
        with self._lock:
            return (
                self._download_running > 0
                or self._detail_filling > 0
                or self._parsing > 0
                or self._checking > 0
            )

    def reload_data(self) -> None:
        """数据导入后重新加载内存中的库与缓存，避免磁盘已换、内存仍是旧数据。"""
        self.library.load()
        self._home_cache = self._load_home_cache()
        self._video_cache.clear()
        self._fetch_cooldown.clear()
        config.load()
        logger.info("账号库 / 主页缓存 / 设置已从磁盘重新加载")

    def _emit(self, type_: str, task_id: str = "", message: str = "", payload: object = None) -> None:
        if self.on_event:
            try:
                self.on_event(TaskEvent(type=type_, task_id=task_id, message=message, payload=payload))
            except Exception:
                pass

    def _log(self, message: str, task_id: str = "") -> None:
        self._emit("log", task_id=task_id, message=message)

    def _acc_label(self, sec_uid: str) -> str:
        """日志里给账号用的显示名。

        不能用 sec_uid[:8]：所有抖音 sec_uid 都以 MS4wLjAB 开头，前 8 位完全一样，
        日志里全是同一串字符，等于没标出是哪个账号。
        """
        acc = self.library.get_account(sec_uid) or {}
        name = (acc.get("nickname") or "").strip()
        return name or f"用户_{sec_uid[-8:]}"

    # ---------- 解析 ----------

    def parse_links(self, texts: list[str]) -> None:
        """后台解析一组链接，每个链接生成一个任务。"""
        self._manual_busy_until = time.time() + 60
        self._parsing += 1
        thread = threading.Thread(target=self._parse_worker_wrapped, args=(list(texts),), daemon=True)
        thread.start()

    def _parse_worker_wrapped(self, texts: list[str]) -> None:
        try:
            self._parse_worker(texts)
        finally:
            self._parsing -= 1

    def _new_items_only(self, videos: list[VideoItem]) -> list[VideoItem]:
        """下载列表只放新作品：去掉已下载过的、已标记为图文/无直链的作品。

        账号主页一次能返回上百条作品，其中绝大多数早已下载；以前是把整批塞进
        下载列表、下载时再逐条"已下载，跳过"，列表一屏旧作品既误导又白跑一遍判重。
        现在入口处就只留真正的新作品，账号已在库且没有新作品时整批不进列表。
        """
        return [
            v for v in videos
            if not self.library.is_downloaded(v.aweme_id)
            and not self.library.is_non_video_marked(v.aweme_id)
            and not is_non_video(v)
        ]

    def _parse_worker(self, texts: list[str]) -> None:
        client = DouyinClient()
        for text in texts:
            task_id = uuid.uuid4().hex[:12]
            try:
                self._log(f"开始解析链接: {text[:60]}")
                result = client.parse_link(text)
                # 记下"主页实际拉到多少条"。下面会把 result.videos 换成过滤后的新作品，
                # 一旦替换，len(result.videos) 只剩新作品数，用它提示"拉到几条"会严重误导。
                fetched_total = len(result.videos)
                acc = None
                # 账号主页：只把新作品放进下载列表；账号已在库且没有新作品时整批不下。
                if result.item_type == ItemType.HOME_POSTS and result.key and not result.key.startswith("local:"):
                    sec_uid = result.key
                    name = result.nickname or f"用户_{sec_uid[-8:]}"
                    acc = self.library.get_account(sec_uid)
                    if result.login_required and not result.videos:
                        # 游客态下这类账号作品直接不给（接口回 not_login_module 引导），
                        # 重试/稍后解析都没用，必须重新登录。要说清楚，别让人一直等。
                        msg = (f"⚠️ {name}：该账号作品需登录后可见，当前 Cookie 是未登录"
                               f"（游客）状态，本次未拉到任何作品。请点右上角「扫码登录」"
                               f"完成登录后重新解析同一链接。")
                        self._log(msg, task_id=task_id)
                        if not acc:
                            self.library.add_account(sec_uid, result.nickname)
                            self._emit("accounts_updated", payload=self.library.all_accounts())
                        continue
                    # 解析主页成功（含需登录但拉到部分）：顺手写回账号库。
                    # 以前只有「检查账号」才回写，只解析收藏的账号会永远停在
                    # 占位名 + 0 条。必须在 result.videos 被替换成 fresh 之前写，
                    # 这样作品总数/新作品用的是主页实际拉到的全量。
                    try:
                        self._writeback_account_from_parse(sec_uid, result, acc, client)
                        acc = self.library.get_account(sec_uid) or acc
                    except Exception:  # noqa: BLE001
                        logger.exception("解析后写回账号库失败 %s", sec_uid[:12])
                    fresh = self._new_items_only(result.videos)
                    dropped = len(result.videos) - len(fresh)
                    if not fresh:
                        if not acc:
                            # 保留"解析即收藏"：入库后由账号检查负责发现后续新作品
                            self.library.add_account(sec_uid, result.nickname)
                            self._emit("accounts_updated", payload=self.library.all_accounts())
                        if acc:
                            # 顺手清掉「已下载却仍挂在 new_videos 里」的残留，
                            # 否则账号库一直显示新作品数、视频库却看不到新视频。
                            self._recount_new_videos_after_download([])
                            self._log(f"{name}：已存在账号，本次下载跳过，请在视频库检查新作品")
                        else:
                            self._log(
                                f"{name}：没有可下载的新作品，本次跳过"
                                f"（解析 {len(result.videos)} 条，均已下载或为图文）"
                            )
                        continue
                    if dropped:
                        self._log(
                            f"{name}：已过滤 {dropped} 条已下载/图文作品，"
                            f"下载列表只显示 {len(fresh)} 条新作品"
                        )
                    result.videos = fresh
                task = DownloadTask(task_id=task_id, parse_result=result, status=TaskStatus.PENDING)
                task.items = result.videos
                with self._lock:
                    self.tasks[task_id] = task
                self._emit("task_added", task_id=task_id, payload=task)
                suffix = "（分页拉取）" if result.has_more else ""
                if result.soft_empty_pages:
                    suffix += f"（含 {result.soft_empty_pages} 页空页）"
                if result.incomplete:
                    # 用「主页实际拉到的条数」，不能用过滤后的新作品数：
                    # 之前写成 len(result.videos)，18 条里 17 条已下载、只剩 1 条新作品，
                    # 就提示"当前仅 1 条"，让人误以为主页只有 1 条作品。
                    claimed = (acc or {}).get("aweme_count")
                    hint = f"，网端标称 {claimed} 条" if claimed else ""
                    extra = (f"（其中新作品 {len(result.videos)} 条）"
                             if fetched_total != len(result.videos) else "")
                    if result.login_required:
                        suffix += (
                            f" ⚠️ 只拉到 {fetched_total} 条{hint}{extra}：该账号作品需登录后"
                            "可见，当前 Cookie 已失效，请「扫码登录」后重新解析"
                        )
                    else:
                        suffix += (
                            f" ⚠️ 未拉完：主页只拉到 {fetched_total} 条{hint}{extra}；"
                            "后续分页接口连续返回空，请稍后重新解析同一链接继续拉取"
                            "（已下载会自动跳过）"
                        )
                self._log(
                    f"解析完成: {result.group_name}，共 {len(result.videos)} 条{suffix}",
                    task_id=task_id,
                )
                for item in task.items:
                    item.task_id = task_id
                    item.group_name = result.group_name
                    self._emit("item_updated", task_id=task_id, payload=item)
            except DouyinError as exc:
                self._log(f"解析失败: {exc.message}", task_id=task_id)
                self._emit("parse_failed", task_id=task_id, message=exc.message)
            except Exception as exc:  # noqa: BLE001
                logger.exception("parse error")
                self._log(f"解析异常: {exc}", task_id=task_id)
                self._emit("parse_failed", task_id=task_id, message=str(exc))

    # ---------- 下载 ----------

    def prepare_items(self, task: DownloadTask) -> list[VideoItem]:
        """为任务中的视频补全保存目录，返回待下载项（增量过滤已下载）。"""
        base = config.get("download_dir")
        group = task.parse_result.group_name
        sub = ""
        if task.parse_result.item_type == ItemType.HOME_POSTS:
            # 主页作品直接落在账号目录下，不再套"主页作品"一层：
            # 下载目录/账号名/标题.mp4（2026-12-11 按用户要求改为扁平结构）
            sub = ""
            # 主页作品的落盘目录用账号固定的 dir_name（绑定 sec_uid），而不是昵称：
            # 改名不再让同一账号在硬盘上分裂，两个账号昵称撞车也不会混进同一目录。
            sec = str(task.parse_result.key or "")
            if sec and not sec.startswith("local:"):
                group = self.library.ensure_dir_name(sec) or group
        elif task.parse_result.item_type == ItemType.MIX:
            sub = "合集"
        else:
            sub = "单视频"
        # 合集/单视频仍保留一层子目录：同名作品可能同时属于主页与合集，
        # 拍平会与账号目录下的主页作品重名。
        base_dir = f"{base}/{group}" + (f"/{sub}" if sub else "")

        pending: list[VideoItem] = []
        skipped = 0
        owner = str(task.parse_result.key or "")
        for item in task.items:
            # 平铺存放：不建 aweme_id 子目录，文件名带 aweme_id 后缀防同名覆盖
            item.save_dir = base_dir
            if self._is_existing(item):
                item.status = TaskStatus.SKIPPED
                item.error = "已下载，跳过"
                skipped += 1
                # 判重命中（含"文件已在盘上、补登记为已下载"）说明这条确实有下载
                # 记录，必须同时从新作品列表剔除，否则账号库「新作品」永不清零。
                if owner and not owner.startswith("local:"):
                    self.library.remove_new_video(owner, item.aweme_id)
                self._emit("item_updated", task_id=item.task_id, payload=item)
            else:
                pending.append(item)
        if skipped:
            self._log(f"{group}: 跳过 {skipped} 条已下载视频", task_id=task.task_id)
        return pending

    def _is_existing(self, item: VideoItem) -> bool:
        """判重：以有无下载记录为准，下载过就不再重复下载。

        本地文件被移走/删除（幽灵记录）不触发重新下载；那属于文件状态问题，
        应在视频库标注，避免重新下载挤占带宽、污染统计。
        平铺目录下 标题_awemeid.mp4 已存在但无记录时补登记。
        """
        if self.library.is_downloaded(item.aweme_id):
            return True
        path = Path(item.save_dir) / item.filename
        try:
            if path.exists() and path.stat().st_size > 0:
                self.library.register_downloaded(
                    item.aweme_id,
                    str(path),
                    size=path.stat().st_size,
                    title=item.title,
                    author=item.author,
                    group=item.group_name or "未知",
                    create_time=item.create_time,
                )
                return True
        except OSError:
            pass
        return False

    def is_downloading(self) -> bool:
        """是否有下载线程正在运行（视频库据此挂起自动刷新，避免并发请求触发风控）。"""
        with self._lock:
            return self._download_running > 0

    def start_download(self, task_ids: list[str] | None = None) -> None:
        """开始下载指定任务（默认全部待下载任务）。"""
        self._manual_busy_until = time.time() + 60
        thread = threading.Thread(target=self._download_worker, args=(list(task_ids or []),), daemon=True)
        thread.start()

    def _download_worker(self, task_ids: list[str]) -> None:
        with self._lock:
            if task_ids:
                targets = [t for tid, t in self.tasks.items() if tid in task_ids]
            else:
                targets = [
                    t for t in self.tasks.values()
                    if t.status in (TaskStatus.PENDING, TaskStatus.PAUSED, TaskStatus.FAILED)
                ]
        if not targets:
            self._log("没有可下载的任务")
            return

        with self._lock:
            self._download_running += 1
        try:
            self._run_download_worker(targets)
        finally:
            with self._lock:
                self._download_running -= 1
            succ = sum(t.done for t in targets)
            fail = sum(t.failed for t in targets)
            # 下载线程已归零后再通知 UI：可安全清空下载列表并刷新视频库
            success_ids = [
                i.aweme_id
                for t in targets
                for i in t.items
                if i.status == TaskStatus.SUCCESS and i.local_path
            ]
            self._recount_new_videos_after_download(success_ids)
            # 解析未拉完的任务单独回报，UI 据此保留表格并提示续拉，
            # 避免用户误以为已经把主页全部作品下载完。
            incomplete_ids = [t.task_id for t in targets if t.parse_result.incomplete]
            self._emit("download_finished", payload={
                "success": succ, "failed": fail, "incomplete_ids": incomplete_ids,
                # UI 只移除本次完成的任务行；刚加入但尚未开始的任务必须保留，
                # 否则会出现"日志说已添加、下载列表却空白"。
                "task_ids": [t.task_id for t in targets],
                # 条目级终态清单：成功/失败/跳过都算"已处理完"，UI 按它精确删行。
                # 解析未拉完的任务此前会整批保留，导致全部下载成功、列表却还留着旧行。
                "finished_items": [
                    [i.task_id, i.aweme_id]
                    for t in targets
                    for i in t.items
                    if i.status in (TaskStatus.SUCCESS, TaskStatus.FAILED, TaskStatus.SKIPPED)
                ],
                # 账号已在账号库、且本次一条都没真正下载（全部"已下载，跳过"）：
                # UI 在清空下载列表后提示"去视频库检查新作品"，避免用户误以为下载失败。
                "existing_account_skips": self._existing_account_skips(targets),
                # 失败原因汇总：只给一句话，用户才知道是直链过期还是网络问题
                "fail_reasons": self._fail_reasons(targets),
            })

    def _fail_reasons(self, targets: list[DownloadTask]) -> dict[str, int]:
        """按人话归类本次失败原因，{原因: 条数}。"""
        reasons: dict[str, int] = {}
        for t in targets:
            for i in t.items:
                if i.status != TaskStatus.FAILED:
                    continue
                label = self.error_label(i.error)
                reasons[label] = reasons.get(label, 0) + 1
        return reasons

    def _existing_account_skips(self, targets: list[DownloadTask]) -> list[str]:
        """找出「账号已在账号库、本次全部作品都已下载而跳过」的任务账号名。

        判定条件必须同时满足，缺一不可，否则会把正常下载误报成跳过：
        1) 任务是账号主页作品（有 sec_uid，且不是本地账号）；
        2) 该 sec_uid 已在账号库中；
        3) 任务内每一条作品都是 SKIPPED（已下载/已标记），没有一条成功或失败。

        暂停/停止时未处理完的条目仍是等待/下载中，条件 3 自然不成立，不会误报。
        """
        names: list[str] = []
        for t in targets:
            if t.parse_result.item_type != ItemType.HOME_POSTS:
                continue
            sec_uid = str(t.parse_result.key or "")
            if not sec_uid or sec_uid.startswith("local:"):
                continue
            if not t.items:
                continue
            if any(i.status != TaskStatus.SKIPPED for i in t.items):
                continue
            acc = self.library.get_account(sec_uid)
            if not acc:
                # 不在账号库就不是"已存在账号"，只是重复解析了同一批作品
                continue
            name = (
                str(acc.get("nickname") or "")
                or t.parse_result.nickname
                or t.parse_result.group_name
            )
            if name and name not in names:
                names.append(name)
        return names

    def _recount_new_videos_after_download(self, success_ids: list[str]) -> None:
        """下载结束后本地重算账号库「新作品」缓存并刷新界面。

        仅基于检查时缓存的 new_videos 快照剔除已下载条目（纯本地计算，不请求
        抖音接口，避免触发风控）。口径是「有没有下载记录」，而不是「本次是否
        产生 SUCCESS 事件」——后者在三种常见情形下拿不到：
          1) 文件早已在盘上，加入列表时走补登记（状态=跳过，不是成功）；
          2) 用户在下载收尾阶段点了停止；
          3) 重复点「下载新作品」，全部被判重跳过。
        这几种情况旧实现会直接 return，账号库的「新作品」就永远停在原值。
        """
        ids = set(success_ids or [])
        changed = False
        for sec_uid, acc in self.library.all_accounts():
            old = acc.get("new_videos") or []
            if not old:
                continue
            remaining = [
                v
                for v in old
                if v.get("aweme_id") not in ids
                and not self.library.is_downloaded(str(v.get("aweme_id", "")))
            ]
            if len(remaining) != len(old):
                self.library.update_account(sec_uid, new_videos=remaining)
                changed = True
        if changed:
            self._emit("accounts_updated", payload=self.library.all_accounts())

    def _run_download_worker(self, targets: list[DownloadTask]) -> None:
        concurrency = int(config.get("concurrency") or 3)
        self._downloader = Downloader(concurrency=concurrency)
        self._downloader.on_progress = lambda item: self._emit("item_updated", task_id=item.task_id, payload=item)

        def _on_finished(item: VideoItem) -> None:
            if item.status == TaskStatus.SUCCESS and item.local_path:
                self.library.register_downloaded(
                    item.aweme_id,
                    item.local_path,
                    size=item.size,
                    title=item.title,
                    author=item.author,
                    group=item.group_name or "未知",
                    create_time=item.create_time,
                )
                self._emit("videos_updated", task_id=item.task_id, payload=item)

        self._downloader.on_finished = _on_finished

        all_items: list[VideoItem] = []
        for task in targets:
            task.status = TaskStatus.DOWNLOADING
            self._emit("task_updated", task_id=task.task_id, payload=task)
            items = self.prepare_items(task)
            all_items.extend(items)
            self._log(f"任务开始下载: {task.parse_result.group_name}", task_id=task.task_id)

        try:
            # 直链带时效：放久了的直链下载必 403，先按账号批量换新链
            self._refresh_stale_urls(all_items)
            self._downloader.submit(all_items)
            # 仍有 403（直链刚过期/缓存链失效）：再刷一次直链并重下这批
            self._retry_forbidden(all_items)
        finally:
            for task in targets:
                done = task.done
                failed = task.failed
                task.status = TaskStatus.SUCCESS if failed == 0 and done > 0 else (
                    TaskStatus.FAILED if done == 0 and failed > 0 else TaskStatus.PAUSED
                )
                self._emit("task_updated", task_id=task.task_id, payload=task)
            self._log(f"下载结束：成功 {sum(t.done for t in targets)} 条，失败 {sum(t.failed for t in targets)} 条")

    # ---------- 直链保鲜 ----------

    @staticmethod
    def url_issued_at(url: str) -> float:
        """取抖音 CDN 直链里的签名时间 dy_q（unix 秒），取不到返回 0。"""
        try:
            val = parse_qs(urlparse(str(url or "")).query).get("dy_q", [""])[0]
            return float(val) if str(val).isdigit() else 0.0
        except Exception:  # noqa: BLE001
            return 0.0

    def _refresh_urls_for_items(self, items: list[VideoItem]) -> list[VideoItem]:
        """按账号批量重取直链，返回已换成新链的条目。

        主路径：主页列表接口，一个账号一次请求就能带回整页作品的直链。
        兜底路径：主页接口被限流/抛错，或作品不在前 8 页（定向刷新有页数上限）
        而没命中时，逐条走详情接口取链——详情接口按 aweme_id 精确取，不依赖翻页。
        2026-12-13 实测：缓存第 150 条的老作品，主页刷新 8 页也遇不到，
        若不再走详情，就会拿着 4 天前签发的直链反复 403。
        """
        groups: dict[str, list[VideoItem]] = {}
        with self._lock:
            tasks = dict(self.tasks)
        for item in items:
            task = tasks.get(item.task_id)
            sec_uid = str(task.parse_result.key or "") if task else ""
            if not sec_uid or sec_uid.startswith("local:"):
                continue
            groups.setdefault(sec_uid, []).append(item)

        refreshed: list[VideoItem] = []
        for sec_uid, group in groups.items():
            with self._lock:
                self._detail_filling += 1
            try:
                if self._post_api_blocked():
                    # 限额窗口内直接走兜底，不再浪费一次必然失败的请求
                    refreshed.extend(self._refresh_urls_by_detail(sec_uid, group, reason="主页接口限额中"))
                    continue
                # 定向刷新：只补这几条直链，集齐即停；硬上限 8 页（约 144 条）、
                # 连续 3 页空页即止，没命中的交给详情接口。
                # 2026-12-13 实测：旧参数（无上限）为 3 条直链向同一账号
                # 连发 250+ 次 /aweme/post/，1 秒 1 次，纯属自己撞风控。
                want = {i.aweme_id for i in group if i.aweme_id}
                result = self._home_fetch(sec_uid, probe_size=False,
                                          want_ids=want or None,
                                          max_pages=8, empty_stop=3)
            except Exception as exc:  # noqa: BLE001
                logger.warning("刷新直链失败 %s: %s", sec_uid[:12], exc)
                self._log(f"刷新直链失败（{self._acc_label(sec_uid)}）：{exc}")
                if isinstance(exc, DouyinError) and exc.code == "BAD_RESPONSE":
                    self._block_post_api(str(exc))
                refreshed.extend(self._refresh_urls_by_detail(sec_uid, group, reason="主页接口异常"))
                continue
            finally:
                with self._lock:
                    self._detail_filling -= 1
            fresh = {v.aweme_id: v for v in result.videos if v.aweme_id and v.url}
            hit_ids: set[str] = set()
            for item in group:
                src = fresh.get(item.aweme_id)
                if src and src.url:
                    item.url = src.url
                    item.cover_url = item.cover_url or src.cover_url
                    refreshed.append(item)
                    if item.aweme_id:
                        hit_ids.add(item.aweme_id)
            # 主页正常返回但目标作品不在前 8 页（老作品/深页）时，上面一条也补不到。
            # 原实现只有接口报错/限额才走详情，注释里承诺的「没命中交给详情」并未落地，
            # 结果同一条 4 天前的直链被反复拿去下载、反复 403。这里按 id 精确补链。
            missing = [i for i in group if i.aweme_id and i.aweme_id not in hit_ids]
            if missing:
                with self._lock:
                    self._detail_filling += 1
                try:
                    refreshed.extend(self._refresh_urls_by_detail(sec_uid, missing, reason="主页前 8 页未命中"))
                finally:
                    with self._lock:
                        self._detail_filling -= 1
            # 定向补链的结果只是"最近一段"，不是完整主页列表。标 complete=False，
            # 让视频库核对忽略这条缓存；持久化缓存同理，stopped_early 不写。
            self._video_cache[sec_uid] = (
                time.time(), list(result.videos),
                not result.incomplete and not result.stopped_early,
            )
            if fresh and not result.incomplete and not result.stopped_early:
                self._store_home_cache(sec_uid, result)
            time.sleep(human.human_delay(1.0, sigma=0.45, cap=3.5))
        return refreshed

    def _post_api_blocked(self, now: float | None = None) -> bool:
        """主页列表接口是否处于限额窗口内。"""
        return (now if now is not None else time.time()) < self._post_blocked_until

    def _post_state_file(self) -> Path:
        return Path(CONFIG_DIR) / "post_block.json"

    def _load_post_block(self) -> None:
        """启动时恢复限额状态——限额必须跨重启生效。

        原实现只存在内存里，重开程序后第一条主页请求必然再撞一次 444
        （2026-12-12 17:00 重启后立刻吃 444 即为此因）。
        """
        try:
            data = json.loads(self._post_state_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        until = float(data.get("until") or 0)
        self._post_strikes = int(data.get("strikes") or 0)
        if until > time.time():
            self._post_blocked_until = until
            logger.warning(
                "主页接口限额延续：剩余 %.0f 秒（第 %d 次）",
                until - time.time(), self._post_strikes,
            )

    def _save_post_block(self, reason: str = "") -> None:
        try:
            Path(CONFIG_DIR).mkdir(parents=True, exist_ok=True)
            self._post_state_file().write_text(
                json.dumps({
                    "until": self._post_blocked_until,
                    "strikes": self._post_strikes,
                    "reason": reason[:120],
                    "saved_at": time.time(),
                }, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("保存主页限额状态失败: %s", exc)

    def _post_ok(self) -> None:
        """一次有效响应就清零连续失败计数，并删掉持久化限额。"""
        if not self._post_strikes and not self._post_empty_streak:
            return
        self._post_strikes = 0
        self._post_empty_streak = 0
        try:
            self._post_state_file().unlink()
        except OSError:
            pass

    def _block_post_api(self, reason: str) -> None:
        """记录主页列表接口进入限额窗口，窗口内改走详情接口。

        幂等：已在窗口内时不重复加码（并发失败会重复调用）。
        退避阶梯 600s → 1800s → 3600s，避免解开后立刻又被打死。
        """
        now = time.time()
        if now < self._post_blocked_until:
            return
        self._post_strikes = min(self._post_strikes + 1, 5)
        if self._post_strikes == 1:
            sec = self._post_block_sec
        elif self._post_strikes == 2:
            sec = 1800.0
        else:
            sec = 3600.0
        self._post_blocked_until = now + sec
        self._save_post_block(reason)
        logger.warning(
            "主页列表接口不可用（%s），%.0f 秒内改走详情接口（连续第 %d 次）",
            reason[:60], sec, self._post_strikes,
        )
        self._log(f"主页列表接口受限（连续第 {self._post_strikes} 次），"
                  f"{sec / 60:.0f} 分钟内直链改走详情接口")

    def _pace_post_page(self) -> None:
        """主页接口每次请求前的节流（含页间）。

        间隔用重尾分布，夜间自动拉长；用户刚手动操作过则不套节律
        （人在现场等结果，不该被"凌晨该睡觉"拖住）。
        可重入：_home_fetch 全程持锁时，翻页内部再调一次不会死锁。
        """
        with self._post_gate:
            interactive = time.time() < self._manual_busy_until
            gap = human.paced_delay(3.0, respect_hours=not interactive)
            wait = self._last_post_ts + gap - time.time()
            if wait > 0:
                time.sleep(min(wait, 120.0))
            self._last_post_ts = time.time()

    def _home_fetch(self, sec_uid: str, **kwargs):
        """主页列表接口的唯一入口：全局限额 + 并发 1 + 每页请求间隔下限。

        平台对 /aweme/post/ 的风控独立于详情接口：并发 4 次/秒或一小时近千次
        调用会直接返回 444。这里把并发压到 1、相邻请求间隔 2~4 秒——
        注意是**每页**都要间隔，不是每次调用一次：旧实现只在入口等一次，
        翻页循环内部仍是 0.5s，实测出现过 1 秒 1 次、单次刷新连发 88 次。
        接口受限时抛 code=POST_BLOCKED，由调用方走详情兜底。
        """
        if time.time() < self._post_blocked_until:
            raise DouyinError("主页列表接口限额中", code="POST_BLOCKED")
        with self._post_gate:
            if time.time() < self._post_blocked_until:
                raise DouyinError("主页列表接口限额中", code="POST_BLOCKED")
            self._pace_post_page()
            try:
                result = DouyinClient(page_pacer=self._pace_post_page).fetch_home(
                    sec_uid, **kwargs
                )
            except DouyinError as exc:
                if exc.code == "BAD_RESPONSE":
                    self._block_post_api(exc.message)
                raise
        if result.videos:
            self._post_empty_streak = 0
            self._post_ok()
        elif result.incomplete and not result.login_required:
            # 空列表 + has_more=1 是接口软限流的典型形态（真的空账号会 has_more=0）
            self._post_empty_streak += 1
            if self._post_empty_streak >= 3:
                self._block_post_api(f"连续 {self._post_empty_streak} 个账号主页空响应")
        return result

    def _refresh_urls_by_detail(self, sec_uid: str, group: list[VideoItem],
                                reason: str = "主页未命中") -> list[VideoItem]:
        """兜底：逐条调详情接口取直链（带节流，避免把详情接口也打爆）。"""
        client = DouyinClient()
        out: list[VideoItem] = []
        for idx, item in enumerate(group):
            if idx:
                time.sleep(human.human_delay(0.9, sigma=0.4, cap=3.0))
            try:
                res = client.fetch_single(item.aweme_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("详情取直链失败 %s: %s", item.aweme_id, exc)
                continue
            if not res.videos or not res.videos[0].url:
                continue
            src = res.videos[0]
            item.url = src.url
            if src.size and not item.size:
                item.size = src.size
            item.cover_url = item.cover_url or src.cover_url
            out.append(item)
        if out:
            self._log(f"已用详情接口取回 {len(out)}/{len(group)} 条播放地址"
                      f"（{reason}；{self._acc_label(sec_uid)}）")
        else:
            logger.warning("详情接口也未取到直链 %s（%d 条）", sec_uid[:12], len(group))
        return out

    def _refresh_stale_urls(self, items: list[VideoItem]) -> int:
        """下载前把"缺链 / 签名超龄"的直链换新，避免整批 403。"""
        now = time.time()
        stale = [
            i for i in items
            if i.status == TaskStatus.PENDING
            and (not i.url or (self.url_issued_at(i.url) and now - self.url_issued_at(i.url) > URL_TTL_SEC))
        ]
        if not stale:
            return 0
        self._log(f"正在更新 {len(stale)} 条作品的播放地址…")
        return len(self._refresh_urls_for_items(stale))

    def _retry_forbidden(self, items: list[VideoItem]) -> None:
        """403 兜底：刷新直链后把这批失败的条目重下一次。"""
        failed = [i for i in items if i.status == TaskStatus.FAILED and "403" in str(i.error or "")]
        if not failed:
            return
        stop_event = getattr(self._downloader, "_stop_event", None)
        if stop_event is not None and stop_event.is_set():
            return
        self._log(f"{len(failed)} 条被平台拒绝（403，通常为直链过期），刷新直链后重试…")
        refreshed = self._refresh_urls_for_items(failed)
        if not refreshed:
            self._log("没有取到新直链，这些条目仍记为失败（可能是网端已删除或私密）")
            return
        for item in refreshed:
            item.status = TaskStatus.PENDING
            item.error = ""
            item.progress = 0.0
        self._downloader.submit(refreshed)

    @staticmethod
    def error_label(err: str) -> str:
        """把底层异常归成人话，供下载结束的失败原因汇总。"""
        text = str(err or "")
        if "403" in text:
            return "403 直链过期/被平台拒绝"
        if "404" in text:
            return "404 链接已失效"
        if "Invalid argument" in text and (".part" in text or "Errno 22" in text):
            return "文件名过长（网络盘限 255 字节）"
        if "timed out" in text or "Timeout" in text or "超时" in text:
            return "连接超时"
        if "No space" in text or "磁盘" in text:
            return "磁盘空间不足"
        if "无水印播放地址为空" in text:
            return "拿不到播放地址"
        return (text[:26] or "未知原因")

    def pause(self) -> None:
        if self._downloader:
            self._downloader.pause()
        self._log("下载已暂停")

    def resume(self) -> None:
        if self._downloader:
            self._downloader.resume()
        self._log("下载已恢复")

    def stop(self) -> None:
        if self._downloader:
            self._downloader.stop()
        self._log("下载已停止")

    def get_task(self, task_id: str) -> DownloadTask | None:
        with self._lock:
            return self.tasks.get(task_id)

    def all_tasks(self) -> list[DownloadTask]:
        with self._lock:
            return list(self.tasks.values())

    # ---------- 账号库：新作品检查 ----------

    def _sync_nickname_change(self, sec_uid: str, account: dict, nickname: str) -> bool:
        """网端改名同步：以改名前的旧昵称为基准，把账号库 nickname、下载记录的
        author/group、home_cache 昵称统一改成网端当前昵称，避免「昵称直连」归属
        失效导致历史视频从视频库消失。目录名绑定 sec_uid：默认跟着昵称走，但一旦
        固定（撞名后缀、历史遗留名）就只改显示名、不动磁盘。

        「检查账号」与「解析主页回写」共用这一套，改名行为不能在两条链路里分叉。
        """
        old_nickname = account.get("nickname") or ""
        if not nickname or nickname == old_nickname:
            return False
        old_dir_name = self.library.dir_name_of(sec_uid) or old_nickname
        if old_dir_name == old_nickname:
            new_dir_name = self.library.next_free_dir_name(nickname, sec_uid)
        else:
            new_dir_name = old_dir_name
        if not self._dir_name_usable(new_dir_name):
            new_dir_name = old_dir_name
        if new_dir_name != old_dir_name:
            # 一个账号 = 一个目录：搬成功才重写历史 path，搬不动就留 pending 重试。
            dir_ok = self._relocate_account_dir(sec_uid, old_dir_name, new_dir_name)
            old_dir = self._account_dir(old_dir_name) if dir_ok else None
            new_dir = self._account_dir(new_dir_name) if dir_ok else None
            renamed = self.library.rename_account(
                sec_uid, nickname,
                old_dir=str(old_dir) if old_dir else None,
                new_dir=str(new_dir) if new_dir else None,
                dir_name=new_dir_name)
        else:
            renamed = self.library.rename_account(sec_uid, nickname, dir_name=old_dir_name)
        if renamed:
            self._rename_home_cache_nickname(sec_uid, old_nickname, nickname)
        return renamed

    def _writeback_account_from_parse(self, sec_uid: str, result, account: dict | None,
                                      client) -> None:
        """解析主页成功时顺手写回账号库：昵称、作品总数、检查时间、新作品。

        「解析链接」以前只把新作品塞下载列表、不回写账号库，账号若只解析收藏
        从不点「检查账号」，就会永远停在占位名 + 0 条——摸鱼猫就是这么来的：
        12 条作品早就在 home_cache 里，账号库却显示占位名和 0，看似什么都拉不到。
        这里让主页解析出结果时就写回，使解析与检查两条链路对账号库的认知一致。

        保护（与 check_account 同口径）：需登录且 0 条 / 主页未拉完时不把 0 或截断
        条数写成总数；profile 降级时用本地硬证据兜底；昵称不可信（纯数字）不读
        profile，避免把易主账号的总数写错。
        """
        nickname = (result.nickname or "").strip()
        old_nick = (account or {}).get("nickname") or ""
        if not nickname:
            # 昵称取不到（账号已注销/接口降级）时保留旧名；旧名也空则用占位名。
            # 绝不能用空串覆盖：否则账号表只能靠显示层兜底「用户_MS4wLjAB」，
            # 库里 nickname 为空，后续每次 profile 校验都判降级、永远补不上信息。
            nickname = old_nick or f"用户_{sec_uid[-8:]}"

        # 账号不存在就先收藏（解析即收藏），昵称取解析到的真实名。
        if not account:
            self.library.add_account(sec_uid, nickname)
            account = self.library.get_account(sec_uid) or {}
            self._emit("accounts_updated", payload=self.library.all_accounts())

        incomplete = bool(result.incomplete or (result.login_required and not result.videos))
        fetched = len(result.videos)
        old_count = int(account.get("last_count") or 0)
        # 与 check_account 同口径：空尾且本次不比上次多 = 网端就这些，不再报未拉完。
        tail_done = tail_result_accepted(result.tail_exhausted, fetched, old_count)
        local_count = len(self.library.downloaded_for_account(sec_uid))
        # 与 check_account 同口径：保留网端"确认空"的硬证据供视频库标橙色失效。
        remote_empty_at = float(account.get("remote_empty_at") or 0)

        profile_count = None
        unique_id = ""
        prof: dict = {}
        if nickname and not nickname.isdigit():
            # 顺带取抖音号（unique_id）：profile 接口本来就返回，不多发请求。
            prof = client.fetch_profile(sec_uid, nickname)
            if prof.get("ok"):
                profile_count = prof.get("aweme_count")
                unique_id = prof.get("unique_id") or ""
        if profile_count is not None and profile_count > 0:
            final_count = profile_count
            remote_empty_at = 0.0  # 网端恢复有作品，撤销旧失效证据
        elif incomplete:
            fallback = max(len(account.get("seen_video_ids") or []), local_count)
            final_count = max(fetched, old_count, fallback)
        elif profile_count == 0 and not fetched:
            remote_empty_at = time.time()
            final_count = 0
        else:
            final_count = fetched

        # last_count 保持纯网端值（账号库已拆出独立的「本地视频」列）；
        # incomplete 分支的 seen/local 兜底保留，避免未拉完时写 0 死锁。

        # 网端图文数：与 check_account 同口径——主页拉全才统计 is_image_post，
        # 拉不全保留旧值；夹到 [0, final_count] 防止超过当前网端总数。
        remote_image_count = (account or {}).get("remote_image_count")
        if not incomplete:
            remote_image_count = sum(1 for v in result.videos if v.is_image_post)
        if remote_image_count is not None:
            remote_image_count = max(0, min(int(remote_image_count), final_count))

        # 改名同步要在 update_account 覆盖 nickname 之前做（否则读不到旧名）。
        self._sync_nickname_change(sec_uid, account, nickname)

        # 新作品口径与 check_account 一致：未下载、未标图文、非图文。
        new_videos = [
            {"aweme_id": v.aweme_id, "title": v.title, "create_time": v.create_time}
            for v in result.videos
            if not self.library.is_downloaded(v.aweme_id)
            and not self.library.is_non_video_marked(v.aweme_id)
            and not is_non_video(v)
        ]

        # 滚动维护"网端见过的作品 id"：增量停止的判据靠它。这个字段过去只读不写，
        # 所以每次检查都得翻到底。保留最近 800 个，足够覆盖正常更新频率。
        fresh_ids = [v.aweme_id for v in result.videos if v.aweme_id]
        merged_seen = list(dict.fromkeys(fresh_ids + list(account.get("seen_video_ids") or [])))[:800]

        updates = dict(
            nickname=nickname,
            last_check_at=time.time(),
            last_count=final_count,
            last_incomplete=bool(incomplete and not tail_done),
            remote_empty_at=remote_empty_at,
            remote_image_count=remote_image_count,
            new_videos=new_videos,
            seen_video_ids=merged_seen,
        )
        # 只在真的取到时才写，避免接口降级把已有抖音号清空。
        updates.update(self._unique_id_updates(prof))
        # 注销/重置号：落持久标记，UI 与补全清单据此跳过
        updates.update(self._profile_state_updates(prof))
        # 反向：曾标记过、这次能正常取到资料 → 说明号恢复了，清掉标记重新纳入检测
        if prof.get("ok") and (account.get("profile_state") or "").strip():
            updates.update(profile_state="", profile_state_msg="", profile_state_at=0)
        # 粉丝/获赞/IP 属地/数字 uid：与作品数同一次请求顺带带回
        updates.update(self._profile_stats(prof))
        self.library.update_account(sec_uid, **updates)
        self._emit("accounts_updated", payload=self.library.all_accounts())

    def check_account(self, sec_uid: str, limit: int | None = None) -> dict:
        """检查单个收藏账号的最新作品，更新账号库。

        默认全量分页拉取主页全部作品（fetch_home limit=None 翻页拉全量，
        页面间保留 0.5s 间隔），使 last_count 反映账号真实作品总数；
        新作品统计按"全部拉到的作品里，本地没有下载记录且不是图文"的口径，
        与视频库"未下载"保持一致。
        返回 {"sec_uid", "nickname", "new_count", "new_videos", "last_count",
        "last_incomplete"}。
        """
        account = self.library.get_account(sec_uid) or {}
        if sec_uid.startswith("local:") or account.get("local_only"):
            # 路径作者目录补建的本地账号没有 sec_uid，跳过网端检查
            return {
                "sec_uid": sec_uid, "nickname": account.get("nickname", ""),
                "new_count": 0, "new_videos": [],
                "last_count": int(account.get("last_count") or 0),
                "last_incomplete": False, "skipped_local": True,
            }
        # 上次改名时目录被占用没搬成：先补搬，再走常规检查
        if account.get("pending_dir_move"):
            self._retry_pending_dir_move(sec_uid)
            account = self.library.get_account(sec_uid) or account
        client = DouyinClient()
        # 已见集合 = 网端曾返回过的 id ∪ 已下载记录。撞见整页已见就停：
        # 老实现每次都翻到 has_more=False，一个 2769 条的号要 154 页请求，
        # 而"有没有新作品"看第一页就够了。首次/长期未检测的账号集合为空，
        # 依然一路翻到底，不会漏。
        seen_ids = set(account.get("seen_video_ids") or [])
        try:
            seen_ids |= {aid for aid, _ in self.library.downloaded_for_account(sec_uid)}
        except Exception:  # noqa: BLE001
            pass
        try:
            result = self._home_fetch(sec_uid, limit=limit,
                                      stop_on_seen=seen_ids or None)
        except DouyinError as exc:
            if exc.code != "POST_BLOCKED":
                raise
            left = max(0, int(self._post_blocked_until - time.time()))
            logger.info("账号 %s 检查跳过：主页接口限额中（剩余 %d 秒）", sec_uid[:12], left)
            return {
                "sec_uid": sec_uid,
                "nickname": account.get("nickname", ""),
                "new_count": 0,
                "last_count": int(account.get("last_count") or 0),
                "last_incomplete": False,
                "login_required": False,
                "new_videos": [],
                "recovered": 0,
                "skipped_blocked": True,
            }
        nickname = result.nickname or account.get("nickname", "") or f"用户_{sec_uid[-8:]}"
        # 需登录且一条都没拉到 = 等价于"未拉完"：保留历史总数，绝不能把 0 写回去
        incomplete = result.incomplete or (result.login_required and not result.videos)
        # stopped_early：撞见已见作品主动停，不是失败。它拉到的只是"最近一段"，
        # 不能用来统计网端总数/图文数，但结论（有没有新作品）是可信的。
        partial = incomplete or result.stopped_early

        # 作品总数取网端当前真实数，但**本地已有的作品是硬下限**：
        # 网端删光/私密时本地还留着视频，账号库显示 0 是错的（用户口径），
        # 显示值不能小于本地已下载记录数。/aweme/post/ 假成功仍不能当总数。
        profile_count = None
        unique_id = ""
        prof = client.fetch_profile(sec_uid, nickname)
        if prof.get("ok"):
            profile_count = prof.get("aweme_count")
            unique_id = prof.get("unique_id") or ""
        old_count = int(account.get("last_count") or 0)
        # 空尾且本次不比上次多 → 按"拉到底"处理：只更新检查时间，不再挂着
        # "未拉完"（平台在该位置就不再给更深的页了，反复重翻也补不上）。
        # 注意：incomplete 仍参与下面的计数兜底，只是对外不再报未拉完。
        tail_done = tail_result_accepted(result.tail_exhausted, len(result.videos), old_count)
        report_incomplete = bool(incomplete and not tail_done)
        if tail_done:
            logger.info("账号 %s 空尾到底（本次 %d 条 ≤ 上次 %d 条），按拉到底处理，"
                        "保留旧总数与缓存", sec_uid[:12], len(result.videos), old_count)
        # 网端明确"空"的硬证据（profile=0 且主页完整为空），供视频库标
        # 橙色「网端失效」；网端一旦重新有作品/降级不明就保留旧证据不清零。
        remote_empty_at = float(account.get("remote_empty_at") or 0)
        final_count = len(result.videos)
        if incomplete or (result.stopped_early and profile_count is None):
            # 增量停止只拉到"最近一段"，没有 profile 数字时绝不能用它当总数
            final_count = max(final_count, old_count)
        if profile_count is not None and profile_count > 0:
            # 接口给出可信正数：以网端真实数字为准，网端已恢复 → 撤销失效证据。
            final_count = profile_count
            remote_empty_at = 0.0
        elif incomplete:
            # 主页降级（incomplete）。此时 profile 返回的 None 或 0 同属一批风控
            # 降级数据，0 是假 0：本地明明有几百条却说 0。绝不能采信，也不能只
            # "保留旧值"——一旦旧值是 0 就会永远停在 0（死锁）。用本地硬证据兜底。
            # seen_video_ids 是网端曾返回过的作品 ID；downloaded_for_account 是
            # 已确认的下载记录（按路径作者目录归属，文件在不在都算历史作品）。
            seen_count = len(account.get("seen_video_ids") or [])
            local_count = len(self.library.downloaded_for_account(sec_uid))
            fallback = max(seen_count, local_count)
            if fallback > final_count:
                logger.warning("账号 %s 主页降级且 profile 无可信数字（%s），用本地下限 %d 条",
                               sec_uid[:12], profile_count, fallback)
                final_count = fallback
        elif profile_count == 0 and not result.videos:
            # 网端确认空：记下失效时刻（视频库据此把本地作品标橙色「网端失效」，
            # 即使后续风控 net_ok=False 也不丢失证据）。
            remote_empty_at = time.time()
            final_count = 0
        else:
            # profile 降级(None) 但主页完整拉到作品：采信主页实际条数。
            # 网端重新有作品 → 撤销旧的失效证据。
            remote_empty_at = 0.0
            final_count = len(result.videos)

        # last_count 保持纯网端值：账号库已拆出「本地视频 / 网端视频 / 网端图文 /
        # 网端失效」四列，网端删光就显示 0（本地作品数由独立的「本地视频」列呈现）。
        # 不再用本地数抬高 last_count，否则网端各列会失真。
        # 注意：incomplete 分支的 seen/local 兜底仍保留——那是"未拉完的已知下限"，
        # 不是网端确认的 0，用于避免假 0 死锁；只有网端确认空才写 0。

        # 网端图文数：网端显示 = 视频 + 图文，账号库要拆成两列分别显示。
        # 只有主页拉全（非 incomplete）时 result.videos 才是完整列表，此时
        # 数 is_image_post 才准；拉不全时图文会被低估，保留旧值不覆盖。
        # 夹到 [0, final_count]：网端作品减少时旧图文数不能超过当前总数。
        remote_image_count = account.get("remote_image_count")
        if not partial:
            remote_image_count = sum(1 for v in result.videos if v.is_image_post)
        if remote_image_count is not None:
            remote_image_count = max(0, min(int(remote_image_count), final_count))

        new_videos: list[dict] = []
        non_video_marked = False
        recovered = 0
        # 顺手用网端真实发布时间补全历史下载记录：老版本只存了下载时间（ts），
        # 视频库「发布时间」列曾显示下载时间；这里把能对上的作品补成真实发布时间。
        backfilled = self.library.backfill_download_create_times(
            {v.aweme_id: v.create_time for v in result.videos if v.create_time}
        )
        if backfilled:
            logger.info("账号 %s 回填 %d 条历史作品的真实发布时间", sec_uid[:12], backfilled)
        for item in result.videos:
            # 私密/已删除的作品重新出现在主页、并且这次拿到了播放直链 → 网端确实
            # 恢复公开了，撤销标记，让它重新走下面的"未下载 → 计入新作品"流程
            # （视频库变红）。只认"有直链"，避免主页返回残缺条目时误判恢复。
            if (self.library.is_private_mark(item.aweme_id) and item.url
                    and not is_non_video(item)):
                if self.library.clear_private_mark(item.aweme_id):
                    recovered += 1
                    logger.info("账号 %s 作品 %s 网端已恢复可见，撤销私密标记",
                                sec_uid[:12], item.aweme_id)
            # 图文/静态图配音频、已确认无直链的作品不进入新作品列表（不影响 last_count）。
            # 同时持久标记：即使以后主页缓存被刷新/网络拉不全，也不会再回到视频库。
            if is_non_video(item) or self.library.is_non_video_marked(item.aweme_id):
                if self.library.mark_non_video(
                    item.aweme_id, sec_uid, item.title,
                    item.is_image_post, item.url_checked,
                    create_time=item.create_time,
                ):
                    non_video_marked = True
                continue
            if self.library.is_downloaded(item.aweme_id):
                # 不能 break：主页列表里"已下载"和"未下载"会交错（老作品当年被
                # 跳过、或记录丢失），一遇到已下载就停会把后面的未下载作品漏掉，
                # 出现"视频库显示 13 条未下载、账号库新作品只有 1"的矛盾。
                continue
            new_videos.append(
                {
                    "aweme_id": item.aweme_id,
                    "title": item.title,
                    "create_time": item.create_time,
                }
            )
        # 网端改名同步：必须在 update_account 覆盖 accounts.nickname 之前执行
        # （否则读不到旧名）。逻辑抽成方法，解析主页写回账号库时复用同一套。
        self._sync_nickname_change(sec_uid, account, nickname)

        # 滚动维护"网端见过的作品 id"：增量停止的判据靠它。这个字段过去只读不写，
        # 所以每次检查都得翻到底。保留最近 800 个，足够覆盖正常更新频率。
        fresh_ids = [v.aweme_id for v in result.videos if v.aweme_id]
        merged_seen = list(dict.fromkeys(fresh_ids + list(account.get("seen_video_ids") or [])))[:800]

        updates = dict(
            nickname=nickname,
            last_check_at=time.time(),
            last_count=final_count,
            last_incomplete=report_incomplete,
            remote_empty_at=remote_empty_at,
            remote_image_count=remote_image_count,
            new_videos=new_videos,
            seen_video_ids=merged_seen,
        )
        # 抖音号只在真取到时写，避免接口降级把已有值清空（含数字短ID的情况）。
        updates.update(self._unique_id_updates(prof))
        # 注销/重置号：落持久标记，避免下次检查又把本地作品判成"网端失效"
        updates.update(self._profile_state_updates(prof))
        # 粉丝/获赞/IP 属地/数字 uid：与作品数同一次请求顺带带回。
        # 同时记「主页作品数变化」——注意只跟上次的 profile 值比，不能拿
        # 统计口径里的 total（含本地/失效）当基准，否则每次都会误报掉粉掉作品。
        stats = self._profile_stats(prof)
        updates.update(stats)
        if stats and profile_count is not None and old_count > 0:
            delta = profile_count - old_count
            if delta:
                self._log(
                    f"账号[{nickname}]：主页作品数 {old_count} → {profile_count}"
                    f"（{'增加' if delta > 0 else '减少'} {abs(delta)} 条）"
                )
        self.library.update_account(sec_uid, **updates)
        if non_video_marked or recovered:
            # 新标记的图文已从 new_videos 剔除、恢复的私密已补回：立刻同步视频库，
            # 不必等用户手动刷新。
            self._emit("library_non_video_marked", payload={"sec_uids": [sec_uid]})
        return {
            "sec_uid": sec_uid,
            "nickname": nickname,
            "new_count": len(new_videos),
            "last_count": final_count,
            "last_incomplete": report_incomplete,
            "login_required": result.login_required,
            "new_videos": new_videos,
            "recovered": recovered,
        }

    # 已确认"号没了"的状态：自动检测与批量检查都跳过，只有手动勾选复查才碰
    DEAD_STATES = ("deleted", "reset")

    @classmethod
    def filter_dead(cls, accounts: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
        """剔掉已注销/被平台重置的账号（这些号拉主页必然失败，只是白烧请求）。"""
        return [(uid, acc) for uid, acc in accounts
                if (acc.get("profile_state") or "").strip() not in cls.DEAD_STATES]

    def check_all_accounts(self, skip_dead: bool = True) -> None:
        """后台遍历全部收藏账号检查新作品。

        skip_dead=True 时跳过已标记注销/被平台重置的账号——这类号每次拉主页
        都只会失败，白白消耗请求还可能加剧风控；需要复查时手动勾选走
        check_selected_accounts（skip_dead=False）。
        """
        self._manual_busy_until = time.time() + 60
        thread = threading.Thread(target=self._check_worker, args=(None, skip_dead), daemon=True)
        thread.start()

    def check_selected_accounts(self, sec_uids: list[str]) -> None:
        """后台只检查指定勾选的账号（手动指定一律照检，含已注销/被重置的号）。"""
        self._manual_busy_until = time.time() + 60
        thread = threading.Thread(
            target=self._check_worker, args=(list(sec_uids), False), daemon=True
        )
        thread.start()

    # ---------- 账号库：批量补全抖音号（unique_id） ----------

    def backfill_unique_ids(self) -> None:
        """后台为缺抖音号的账号补全 unique_id。

        只打轻量 profile 接口（每号 1 次请求），不拉主页，所以比"检查全部"快得多。
        已补到的跳过 → 可中断、可续跑，重复点不会重复消耗请求。
        """
        self._manual_busy_until = time.time() + 60
        thread = threading.Thread(target=self._backfill_uid_worker, daemon=True)
        thread.start()

    def _backfill_uid_worker(self) -> None:
        with self._lock:
            if self._checking > 0:
                self._log("已有检查/补全任务进行中，本次跳过（避免并发请求触发风控）")
                return
            self._checking += 1
        try:
            todo = [
                (uid, acc) for uid, acc in self.library.all_accounts()
                if not uid.startswith("local:") and not acc.get("local_only")
                # 抖音号缺失，或粉丝数从未取过（升级前入库的老账号）都算待补
                and (not (acc.get("unique_id") or "").strip()
                     or acc.get("follower_count") is None)
                # 已确认注销/被重置的号不重复烧请求（重试也不会变）
                and acc.get("profile_state") not in ("deleted", "reset")
            ]
            if not todo:
                self._log("全部账号的抖音号与主页数据都已齐全，无需补全")
                self._emit("unique_id_backfill_done", message="无需补全")
                return
            self._log(f"开始补全账号资料（抖音号/粉丝/获赞/IP属地）：{len(todo)} 个账号待补…")
            random.shuffle(todo)  # 不按固定顺序访问，降低遍历特征
            ok = empty = fail = gone_n = 0
            client = DouyinClient()
            for idx, (sec_uid, acc) in enumerate(todo):
                nickname = str(acc.get("nickname") or "")
                try:
                    prof = client.fetch_profile(sec_uid, nickname)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("补全资料失败 %s: %s", sec_uid[:12], exc)
                    prof = {"ok": False}
                if prof.get("ok"):
                    updates = self._profile_stats(prof)
                    id_updates = self._unique_id_updates(prof)
                    updates.update(id_updates)
                    uid_val = (prof.get("unique_id") or "").strip()
                    if not (id_updates.get("unique_id") or id_updates.get("short_id")):
                        # 取到了资料但这个号两个号都没有（抖音允许仅用昵称/手机号）
                        empty += 1
                    if updates:
                        self.library.update_account(sec_uid, **updates)
                        self._emit("accounts_updated", payload=self.library.all_accounts())
                    ok += 1
                    fans = prof.get("follower_count")
                    fans_txt = f"{fans:,}" if isinstance(fans, int) else "-"
                    self._log(f"补全资料 {idx + 1}/{len(todo)}：{nickname} -> "
                              f"抖音号 {uid_val or '未设置'}，粉丝 {fans_txt}")
                else:
                    gone = self._profile_state_updates(prof)
                    if gone:
                        # 注销/重置是确定性结论，落标记后不再进待补清单
                        self.library.update_account(sec_uid, **gone)
                        self._emit("accounts_updated", payload=self.library.all_accounts())
                        gone_n += 1
                        what = ("已注销" if gone["profile_state"] == "deleted"
                                else "账号被平台重置")
                        self._log(f"补全资料 {idx + 1}/{len(todo)}：{nickname} {what}，"
                                  f"已标记，不再重试")
                    else:
                        fail += 1
                        self._log(f"补全资料 {idx + 1}/{len(todo)}：{nickname} 接口降级，稍后重试")
                if idx < len(todo) - 1:
                    interactive = time.time() < self._manual_busy_until
                    gap = human.paced_delay(2.5, respect_hours=not interactive)
                    time.sleep(gap)
            msg = (f"补全完成：成功 {ok}（其中无抖音号 {empty}），"
                   f"已注销/被重置 {gone_n}，临时失败 {fail}")
            self._log(msg)
            self._emit("unique_id_backfill_done", message=msg)
        finally:
            with self._lock:
                self._checking -= 1

    def _check_worker(self, sec_uids: list[str] | None = None,
                      skip_dead: bool = False) -> None:
        with self._lock:
            if self._checking > 0:
                self._log("已有检查任务进行中，本次检查跳过（避免并发拉主页触发风控）")
                return
            self._checking += 1
        try:
            self._check_worker_inner(sec_uids, skip_dead)
        finally:
            with self._lock:
                self._checking -= 1

    def _check_worker_inner(self, sec_uids: list[str] | None = None,
                            skip_dead: bool = False) -> None:
        accounts = [
            (uid, acc) for uid, acc in self.library.all_accounts()
            if not uid.startswith("local:") and not acc.get("local_only")
        ]
        if sec_uids is not None:
            uid_set = set(sec_uids)
            accounts = [(uid, acc) for uid, acc in accounts if uid in uid_set]
        skipped_dead = 0
        if skip_dead:
            kept = self.filter_dead(accounts)
            skipped_dead = len(accounts) - len(kept)
            accounts = kept
        if skipped_dead:
            self._log(f"已跳过 {skipped_dead} 个已注销/被平台重置的账号"
                      "（如需复查，勾选后点「检查勾选」）")
        if not accounts:
            self._log("请先勾选要检查的账号")
            self._emit("check_done", message="未勾选账号")
            return
        self._log(f"开始检查 {len(accounts)} 个账号的新作品…")
        # 打散顺序：账号库里是稳定排序，每次都按同一个顺序访问等于把遍历 loc
        # 写在请求日志里。真人翻关注列表不会按加入时间精确排队。
        random.shuffle(accounts)
        total_new = 0
        pending_download: list[str] = []
        for idx, (sec_uid, _acc) in enumerate(accounts):
            try:
                info = self.check_account(sec_uid)
                total_new += info["new_count"]
                if info["new_count"] and self.auto_download:
                    pending_download.append(sec_uid)
                self._log(
                    f"账号[{info['nickname']}]：新作品 {info['new_count']} 条"
                    + ("" if info["new_count"] else "（无）")
                )
            except DouyinError as exc:
                self._log(f"账号检查失败: {exc.message}")
            except Exception as exc:  # noqa: BLE001
                logger.exception("check account error")
                self._log(f"账号检查异常: {exc}")
            self._emit("accounts_updated", payload=self.library.all_accounts())
            # 账号间随机间隔：真人不会连续秒翻多个主页，批量检查最易触发风控
            if idx < len(accounts) - 1:
                interactive = time.time() < self._manual_busy_until
                gap = human.paced_delay(3.5, respect_hours=not interactive)
                self._log(f"（间隔 {gap:.1f}s 后检查下一个账号）")
                time.sleep(gap)
        self._log(f"检查完成，共发现 {total_new} 条新作品")
        self._emit("check_done", message=f"检查完成，新作品 {total_new} 条")
        # 自动下载放在检查全部结束之后：检查期间不再并发拉主页，避免叠加风控；
        # 下载与检查串行，慢一点但稳。
        if pending_download and self.auto_download:
            self._auto_download_serial(pending_download)

    def set_auto_download(self, on: bool) -> None:
        """开关自动下载：检查发现新作品 → 拉详情 → 加入下载列表并立即开始。"""
        self.auto_download = bool(on)
        self._log("自动下载已开启：检查发现新作品后会自动开始下载"
                  if self.auto_download else "自动下载已关闭：新作品只加入下载列表")

    def _auto_download_serial(self, sec_uids: list[str]) -> None:
        """串行处理"检查出了新作品"的账号：一个下完再下一个，不并发。"""
        self._log(f"自动下载：{len(sec_uids)} 个账号有新作品，逐个拉取并下载")
        for i, sec_uid in enumerate(sec_uids, 1):
            if not self.auto_download:
                self._log("自动下载已关闭，剩余账号不再自动下载")
                return
            label = self._acc_label(sec_uid)
            self._log(f"自动下载 {i}/{len(sec_uids)}：{label}")
            try:
                # 刚检查过，主页数据在 30s 缓存里，这一步通常不再发请求
                self._download_new_worker(sec_uid, auto_start=True)
            except Exception as exc:  # noqa: BLE001
                logger.exception("auto download error")
                self._log(f"自动下载[{label}]失败：{type(exc).__name__}: {exc}")
                continue
            # 等这一轮下载收尾再处理下一个账号（上限 30 分钟，避免卡死）
            deadline = time.time() + 1800
            time.sleep(2)
            while self._download_running > 0 and time.time() < deadline:
                time.sleep(3)

    # ---------- 账号库：下载新作品 ----------

    # ---------- 账号库：视频库按账号加载与勾选下载 ----------

    def _known_count(self, sec_uid: str) -> int:
        """该账号「上次已知」的作品条数：账号库 last_count 优先，退主页缓存条数。"""
        try:
            account = self.library.get_account(sec_uid) or {}
        except Exception:  # noqa: BLE001
            account = {}
        prev = int(account.get("last_count") or 0)
        if prev:
            return prev
        return len((self._home_cache.get(sec_uid) or {}).get("videos") or [])

    @staticmethod
    def _profile_state_updates(prof: dict) -> dict:
        """把"这个号已经没了"落成持久标记，避免每次补全/检查都白跑。

        只记 deleted（注销/封禁）与 reset（昵称被平台重置成数字ID）两种确定性状态；
        限流/网络这类临时失败不写，下次照样重试。
        """
        if prof.get("ok"):
            return {}
        state = (prof.get("state") or "").strip()
        if state in ("deleted", "reset"):
            return {"profile_state": state,
                    "profile_state_msg": str(prof.get("state_msg") or "")[:120],
                    "profile_state_at": time.time()}
        return {}

    @staticmethod
    def _unique_id_updates(prof: dict) -> dict:
        """抖音号入库字段：取到才写，并记录来源。

        主页上的「抖音号」有两种：自定义 unique_id（可含字母）或系统分配的
        short_id（纯数字，如 didiu笛笛 = 60776249）。fetch_profile 已把两者
        合并进 unique_id 并给出 unique_id_kind，这里原样入库供 UI 区分。
        """
        val = (prof.get("unique_id") or "").strip()
        out: dict = {}
        # 短ID 与自设号是两个独立字段，分开存：主页上只显示其中一个，
        # 但账号表要能分别展示（自设号可能被改，短ID 是平台分配的）
        short = (prof.get("short_id") or "").strip()
        if short:
            out["short_id"] = short
        if not val:
            return out
        out["unique_id"] = val
        out["unique_id_kind"] = prof.get("unique_id_kind") or "custom"
        return out

    @staticmethod
    def _profile_stats(prof: dict) -> dict:
        """把 fetch_profile 的账号指标转成入库字段；取不到就不给键，绝不覆盖旧值。

        主页资料接口一次返回粉丝/获赞/IP 属地/数字 uid，与作品数同一个请求，
        所以这几项是"顺带"入库，不额外增加风控压力。
        注意 None 与 0 的区别：接口降级时 follower_count 是 None（不写），
        真实 0 粉的账号是 0（照写）。
        """
        out: dict = {}
        for key in ("follower_count", "total_favorited"):
            val = prof.get(key)
            if isinstance(val, int) and val >= 0:
                out[key] = val
        ip = (prof.get("ip_location") or "").strip()
        if ip:
            out["ip_location"] = ip
        uid = (prof.get("uid") or "").strip()
        if uid:
            out["uid"] = uid
        if out:
            out["stats_at"] = time.time()
        return out

    def fetch_account_videos(self, sec_uid: str) -> tuple[list[VideoItem], bool]:
        """拉取账号主页视频做网端核对。

        返回 (videos, net_ok)：net_ok 表示本次网端数据是否拉取成功且可信。
        net_ok=False（风控 HTTP 200 空响应/降级/未拉完/冷却）时，
        调用方必须保持本地状态，不得把作品标"已失效"——这是 2026-11-25
        小敏账号 109 条被整批误标失效的根因，与快手版口径保持一致。

        风控保护：30 秒内存缓存复用；失败/incomplete 后冷却 120 秒；
        不完整结果不覆盖 home_cache，避免空列表污染后续秒开。
        """
        now = time.time()
        # 本地账号（路径作者目录补建，无 sec_uid）不做网端核对
        if sec_uid.startswith("local:"):
            return [], False
        if self._post_api_blocked(now):
            # 主页列表接口限额窗口内，整批核对必然全是空响应，直接跳过，
            # 由调用方按"网端不可信"处理（保持本地状态，不误标失效）
            logger.info("主页列表接口限额中，跳过网端核对 %s", sec_uid[:12])
            return [], False
        until = self._fetch_cooldown.get(sec_uid, 0)
        if until > now:
            logger.info("账号 %s 处于风控冷却（还剩 %.0fs），跳过网端核对", sec_uid[:12], until - now)
            return [], False
        hit = self._video_cache.get(sec_uid)
        # 只有"翻到底"的完整列表才能当网端核对结果。补直链等定向拉取写入的
        # 部分列表（第 3 项为 False）必须忽略，否则 14 条会被当成账号全部作品。
        if hit and now - hit[0] < 30 and (len(hit) < 3 or hit[2]):
            cached = list(hit[1])
            known = self._known_count(sec_uid)
            # 缓存命中也要过失衡校验：即便标了 complete，空列表/远少于已知时
            # 仍可能是被风控假成功写脏的（空列表会给 GUI 判成"网端确认无作品"
            # 并把本地作品整批标失效）。这条与新鲜拉取路径的兜底口径一致。
            if known >= 20 and len(cached) < known * 0.6:
                logger.warning(
                    "账号 %s 缓存列表 %d 条远少于已知 %d 条，判不可信并丢弃缓存",
                    sec_uid[:12], len(cached), known,
                )
                self._video_cache.pop(sec_uid, None)
                self._fetch_cooldown[sec_uid] = now + self._fetch_cooldown_sec
                return [], False
            return cached, True
        try:
            # 传入网端作品总数：够数即停（省请求），不够时也不会被
            # "平均每页条数低"误判成翻到底——稀疏账号每页只给 9 条，
            # 160 条要翻 18 页，旧判据第 10 页就停了（实测「0 0」只拉到 60 条）。
            result = self._home_fetch(
                sec_uid, probe_size=False,
                expected_total=self._known_count(sec_uid),
                time_budget=240,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("网端核对失败 %s: %s，冷却 %.0fs", sec_uid[:12], exc, self._fetch_cooldown_sec)
            self._fetch_cooldown[sec_uid] = now + self._fetch_cooldown_sec
            return [], False
        items = list(result.videos)
        # 本次实际拉到的去重条数：账号表用它和主页作品总数拼成「已拉/主页」，
        # 覆盖度直接摆在台面上，用户不必再猜"为什么 160 只有 60"。
        fetched_n = len({v.aweme_id for v in items if v.aweme_id})
        # 打开视频库做网端核对时也顺手补全真实发布时间（即便本次拉不全，
        # 已返回作品的时间字段依然可信），让「发布时间」列尽快显示正确值。
        if self.library.backfill_download_create_times(
            {v.aweme_id: v.create_time for v in items if v.create_time}
        ):
            self._emit("downloaded_meta_updated", payload={"sec_uid": sec_uid})
        # 严重失衡兜底：接口自称"拉到底"却只回了一小段（实测 14 条 vs 本地 169 条），
        # 是接口假成功/截断的典型形态。此时绝不能据此把本地作品标失效——宁可本轮
        # 不判，也不能重现 11-25 小敏 109 条整批误标。冷却避免每次开视频库都重翻。
        if not result.incomplete:
            known = self._known_count(sec_uid)
            if known >= 20 and len(items) < known * 0.6:
                self._fetch_cooldown[sec_uid] = now + self._fetch_cooldown_sec
                logger.warning(
                    "账号 %s 网端只返回 %d 条，远少于已知 %d 条（疑似假成功/截断），"
                    "本轮不判失效并冷却 %.0fs",
                    sec_uid[:12], len(items), known, self._fetch_cooldown_sec,
                )
                return items, False
        if result.incomplete:
            prev = self._known_count(sec_uid)
            if tail_result_accepted(result.tail_exhausted, len(items), prev):
                # 空尾且不比上次多：平台在这个位置就不给了（实测前十来页给满、
                # 之后全是合法空页），本次条数不是"漏拉"。按拉到底处理——
                # 不冷却、不写 home_cache（否则会把已知 118 条覆盖成 108 条），
                # 但仍返回 net_ok=False：网端列表比本地少时不足以证明作品"已删除"，
                # 不能拿它去标失效（2026-11-25 小敏 109 条整批误标的教训）。
                logger.info("账号 %s 空尾到底（本次 %d 条 ≤ 已知 %d 条），"
                            "按拉到底处理，保留本地缓存",
                            sec_uid[:12], len(items), prev)
                self._fetch_cooldown.pop(sec_uid, None)
                # 覆盖率照实记录：这就是"主页 160、只拉到 60"里的那个 60，
                # 写进账号库，用户一眼能看到差多少，而不是只看到总数 160。
                self._note_fetch_coverage(sec_uid, fetched_n)
                return items, False
            # 拉不全 = 网端不可信：冷却，且不覆盖完整缓存
            self._fetch_cooldown[sec_uid] = now + self._fetch_cooldown_sec
            logger.warning("账号 %s 网端未拉完（%d 条），冷却 %.0fs 并保留旧缓存",
                           sec_uid[:12], len(items), self._fetch_cooldown_sec)
            return items, False
        self._video_cache[sec_uid] = (now, items, True)
        self._store_home_cache(sec_uid, result)
        self._fetch_cooldown.pop(sec_uid, None)
        self._note_fetch_coverage(sec_uid, fetched_n)
        return items, True

    def _note_fetch_coverage(self, sec_uid: str, fetched: int) -> None:
        """记录「网端核对这次实际拉到多少条」，供账号表显示「已拉/主页」。

        只在值变化时落盘并刷新表格，避免每次开视频库都重写 40MB 的 library.json。
        拉取失败/降级（严重失衡）的路径不调这里——那些条数是假数据，
        写进去会让覆盖率显示成"只有 14 条"，比不显示更误导。
        """
        try:
            acc = self.library.get_account(sec_uid) or {}
            if int(acc.get("last_fetched") or -1) == int(fetched):
                return
            self.library.update_account(
                sec_uid, last_fetched=int(fetched), last_fetched_at=time.time(),
            )
            self._emit("accounts_updated", payload=self.library.all_accounts())
        except Exception:  # noqa: BLE001
            logger.warning("记录网端覆盖率失败 %s", sec_uid[:12], exc_info=True)

    # ---------- 视频库：主页列表持久化缓存（秒开渲染 + 后台异步刷新） ----------

    def cached_account_videos(self, sec_uid: str) -> list[VideoItem]:
        """从持久化列表缓存读取账号主页作品（纯本地读取，秒开渲染）；无缓存返回空列表。"""
        entry = self._home_cache.get(sec_uid) or {}
        return [self._video_item_from_cache(v) for v in entry.get("videos") or []]

    def _url_map_for_account(self, sec_uid: str) -> dict[str, VideoItem]:
        """汇总本地已有的播放直链：内存主页缓存 + 持久化缓存。

        这些 VideoItem 来自主页列表接口（fetch_home），本身已带无水印直链；
        加入下载列表时优先复用，彻底避免逐条调用 aweme/detail 触发风控。
        """
        out: dict[str, VideoItem] = {}
        hit = self._video_cache.get(sec_uid)
        if hit:
            for v in hit[1]:
                if v.aweme_id and v.url:
                    out[v.aweme_id] = v
        entry = self._home_cache.get(sec_uid) or {}
        for d in entry.get("videos") or []:
            aid = str(d.get("aweme_id", ""))
            if aid and d.get("url") and aid not in out:
                out[aid] = self._video_item_from_cache(d)
        return out

    def _load_home_cache(self) -> dict:
        """加载主页列表缓存文件。"""
        try:
            if self._home_cache_file.exists():
                return json.loads(self._home_cache_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            logger.warning("读取主页列表缓存失败", exc_info=True)
        return {}

    def _save_home_cache(self) -> None:
        """原子写回主页列表缓存文件。"""
        try:
            self._home_cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._home_cache_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._home_cache, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._home_cache_file)
        except Exception:  # noqa: BLE001
            logger.warning("写入主页列表缓存失败", exc_info=True)

    def _store_home_cache(self, sec_uid: str, result: ParseResult) -> None:
        """把一次主页拉取结果写入持久化缓存（含作品元数据、翻页游标、时间戳）。"""
        self._home_cache[sec_uid] = {
            "updated_at": time.time(),
            "nickname": result.nickname,
            "max_cursor": result.max_cursor,
            "has_more": result.has_more,
            "videos": [
                {
                    "aweme_id": v.aweme_id,
                    "title": v.title,
                    "author": v.author,
                    "create_time": v.create_time,
                    "duration": v.duration,
                    "cover_url": v.cover_url,
                    # 持久化无水印直链：加入下载列表时无需再请求详情接口。
                    "url": v.url,
                    "size": v.size,
                    # 图文/无直链标记：视频库与下载列表统一过滤，老缓存无此键不误伤。
                    "is_image_post": v.is_image_post,
                    "url_checked": v.url_checked,
                }
                for v in result.videos
            ],
        }
        self._save_home_cache()

    def migrate_cached_non_videos(self) -> int:
        """启动时把主页缓存里已明确判为图文/无直链的作品补写持久标记。

        解决升级前已经存在于视频库的红行：不必等用户再次勾选加入或账号检查，
        启动即补标记、渲染阶段直接隐藏；只补明确判定的，老缓存不误伤。
        """
        marked = 0
        for sec_uid, entry in list(self._home_cache.items()):
            for v in entry.get("videos") or []:
                aid = str(v.get("aweme_id") or "")
                if not aid:
                    continue
                item = self._video_item_from_cache(v)
                if is_non_video(item):
                    if self.library.mark_non_video(
                        aid, sec_uid, item.title, item.is_image_post, item.url_checked,
                    ):
                        marked += 1
        # 同时清理历史 new_videos 中早已标记过的条目：它们不该继续计入新作品数。
        pruned = self.library.prune_marked_new_videos()
        # 再清一次「已有下载记录」的残留条目：下载成功而回调丢失（停止/补登记/重复
        # 点击）时，账号库会一直显示「新作品 N」却看不到新视频。启动即自愈。
        stale = self.library.prune_downloaded_new_videos()
        if marked or pruned or stale:
            logger.info(
                "启动迁移：补写 %d 条图文/失效标记，清理 %d 条新作品（已标记）+ %d 条（已下载）",
                marked, pruned, stale,
            )
        return marked

    # ---------- 账号改名：磁盘目录跟随搬迁 ----------

    # Windows 目录名非法字符；昵称里带这些字符时只改数据、不动目录
    _ILLEGAL_DIR_CHARS = set('<>:"/\\|?*')

    def _account_dir(self, nickname: str) -> Path | None:
        """账号在磁盘上的作品根目录：{下载目录}/{昵称}。"""
        base = (config.get("download_dir") or "").strip()
        name = (nickname or "").strip()
        if not base or not name:
            return None
        return Path(os.path.abspath(os.path.expanduser(base))) / name

    @classmethod
    def _dir_name_usable(cls, name: str) -> bool:
        if not name or name in (".", ".."):
            return False
        if any(ch in cls._ILLEGAL_DIR_CHARS for ch in name):
            return False
        return not name.endswith((" ", "."))

    def _move_account_dir(self, old_name: str, new_name: str) -> tuple[bool, str]:
        """把 {下载目录}/{旧昵称} 整体搬到 {下载目录}/{新昵称}。

        一个账号 = 一个目录：改名不换身份（sec_uid 不变），本地作品理应跟着
        改名后的目录走，新旧作品继续混在一个文件夹里。
        目标目录已存在时（撞名，如 婷酱🐰 → 婷酱酱🐰）逐文件并入，
        文件名带 aweme_id 后缀不会互相覆盖。
        返回 (ok, 说明)。ok=False 时已回滚，目录保持原样。
        """
        if not self._dir_name_usable(new_name):
            return False, f"新昵称「{new_name}」不能作为目录名，仅同步账号信息"
        old_dir = self._account_dir(old_name)
        new_dir = self._account_dir(new_name)
        if old_dir is None or new_dir is None:
            return False, "缺少下载目录或昵称，无法搬迁目录"
        if os.path.normcase(str(old_dir)) == os.path.normcase(str(new_dir)):
            return True, "新旧目录同名，无需搬迁"
        if not old_dir.is_dir():
            return True, "旧目录不存在（本地暂无作品），无需搬迁"

        if not new_dir.exists():
            try:
                new_dir.parent.mkdir(parents=True, exist_ok=True)
                old_dir.rename(new_dir)
                return True, f"目录已随改名重命名为「{new_name}」"
            except OSError as exc:
                return False, f"目录重命名失败：{exc}"

        # 目标目录已存在：逐文件并入（先物化列表，避免边遍历边搬）
        moved: list[tuple[Path, Path]] = []
        renamed = 0
        try:
            for src in list(old_dir.rglob("*")):
                if src.is_dir():
                    continue
                dst = new_dir / src.relative_to(old_dir)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    # 同名同 id 的重复文件：绝不覆盖目标侧原件，也不删源文件，
                    # 改成「名字 (2).mp4」搬过去，数据一份不少、旧目录能清空。
                    k = 2
                    alt = dst.with_name(f"{dst.stem} ({k}){dst.suffix}")
                    while alt.exists():
                        k += 1
                        alt = dst.with_name(f"{dst.stem} ({k}){dst.suffix}")
                    dst = alt
                    renamed += 1
                shutil.move(str(src), str(dst))
                moved.append((src, dst))
        except OSError as exc:
            # 回滚：不能留下「记录指向新目录、文件还在旧目录」的半成品
            for src, dst in reversed(moved):
                try:
                    src.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dst), str(src))
                except OSError:
                    logger.error("回滚失败，文件卡在 %s", dst)
            return False, f"并入「{new_name}」失败（文件可能被占用）：{exc}"

        # 清掉旧目录的空壳。先确认里面没有漏搬的文件：真有残留就原样留着，
        # 绝不因为一次改名把没搬走的作品删掉。
        leftover = [p for p in old_dir.rglob("*") if p.is_file()]
        if leftover:
            logger.warning("旧目录仍有 %d 个文件未能搬走，已保留：%s",
                           len(leftover), old_dir)
            return True, (f"已并入「{new_name}」：新增 {len(moved)} 个文件，"
                          f"旧目录残留 {len(leftover)} 个文件未动")
        shutil.rmtree(old_dir, ignore_errors=True)
        tail = f"，{renamed} 个同名文件已改名保留" if renamed else ""
        return True, f"已并入「{new_name}」：搬入 {len(moved)} 个文件{tail}"

    def _relocate_account_dir(self, sec_uid: str, old_name: str, new_name: str) -> bool:
        """改名时搬目录；失败则记 pending，下次检查账号时重试。"""
        if not self._dir_name_usable(new_name):
            # 昵称带 / : * ? 等非法字符时根本建不出目录，记 pending 只会每次
            # 检查都白试一遍，直接只同步账号信息。
            self._log(f"账号[{old_name}] 改名为[{new_name}]："
                      f"新昵称含非法目录字符，仅同步账号信息、不动本地目录")
            return False
        ok, msg = self._move_account_dir(old_name, new_name)
        if msg:
            self._log(f"账号[{old_name}] 改名为[{new_name}]：{msg}")
        if not ok:
            self.library.update_account(sec_uid, pending_dir_move={
                "from": old_name, "to": new_name, "at": time.time(),
            })
            logger.warning("账号 %s 改名后目录搬迁失败（%s），已记入待重试",
                           sec_uid[:12], msg)
        return ok

    def _retry_pending_dir_move(self, sec_uid: str) -> None:
        """上次改名时目录被占用没搬成，这里补搬并补写路径前缀。"""
        acc = self.library.get_account(sec_uid) or {}
        pend = acc.get("pending_dir_move") or {}
        old_name, new_name = pend.get("from"), pend.get("to")
        if not old_name or not new_name:
            return
        ok, msg = self._move_account_dir(old_name, new_name)
        if not ok:
            logger.warning("账号 %s 目录搬迁重试仍失败：%s", sec_uid[:12], msg)
            return
        old_dir = self._account_dir(old_name)
        new_dir = self._account_dir(new_name)
        if old_dir and new_dir:
            self.library.rewrite_path_prefix(str(old_dir), str(new_dir))
        self.library.update_account(sec_uid, pending_dir_move=None)
        self._log(f"账号[{new_name}]：上次改名遗留的目录搬迁已补完（{msg}）")

    def _rename_home_cache_nickname(self, sec_uid: str, old_name: str, new_name: str) -> None:
        """改名后同步主页缓存里的昵称与视频作者名，避免秒开渲染显示旧名。"""
        entry = self._home_cache.get(sec_uid)
        if not entry or not old_name:
            return
        changed = False
        if entry.get("nickname") == old_name:
            entry["nickname"] = new_name
            changed = True
        for v in entry.get("videos") or []:
            if v.get("author") == old_name:
                v["author"] = new_name
                changed = True
        if changed:
            self._save_home_cache()
            logger.info("账号 %s 改名，home_cache 内昵称已同步 %s -> %s",
                        sec_uid[:12], old_name, new_name)

    @staticmethod
    def _video_item_from_cache(d: dict) -> VideoItem:
        """缓存 dict -> VideoItem（新缓存含直链/大小；老缓存没有则留空）。"""
        return VideoItem(
            aweme_id=str(d.get("aweme_id", "")),
            title=d.get("title", "") or "无标题",
            author=d.get("author", "") or "",
            create_time=int(d.get("create_time") or 0),
            duration=int(d.get("duration") or 0),
            cover_url=d.get("cover_url", "") or "",
            url=d.get("url", "") or "",
            size=int(d.get("size") or 0),
            is_image_post=bool(d.get("is_image_post")),
            # 只有显式标记才代表"已确认无直链"；老缓存有 url 键不等于确认过，
            # 缺失该字段时保持 False，避免老数据被整批误判为图文。
            url_checked=bool(d.get("url_checked")),
        )

    # ---------- 空闲自动检测新作品（防风控） ----------

    def is_idle(self) -> bool:
        """软件是否空闲：无下载运行、无检查/解析进行、手动操作冷却期已过。"""
        with self._lock:
            return (
                self._download_running == 0
                and self._checking == 0
                and time.time() >= self._manual_busy_until
            )

    def start_auto_check(self) -> None:
        """启动空闲自动检测守护线程。

        软件空闲时对账号库逐个账号串行检查新作品（每次只检测一个账号，
        账号间 2~5 分钟随机间隔），更新新作品数与作品总数后广播 accounts_updated。
        空闲期间用户一旦开始下载/手动检查/解析/添加，自动检测自动让路。
        """
        if self._auto_check_thread and self._auto_check_thread.is_alive():
            return
        self._auto_check_stop = threading.Event()
        self._auto_check_thread = threading.Thread(target=self._auto_check_loop, daemon=True)
        self._auto_check_thread.start()
        self._log("空闲自动检测已启动（每账号间隔 2~5 分钟，软件忙碌时自动暂停）")

    def stop_auto_check(self) -> None:
        """停止空闲自动检测。"""
        self._auto_check_stop.set()

    def _auto_check_loop(self) -> None:
        # 启动后先让出 30s，避开软件启动阶段的首屏加载与用户手动操作
        self._auto_check_stop.wait(30)
        while not self._auto_check_stop.is_set():
            if human.night_rest():
                # 凌晨 1-6 点：真人不会整夜匀速刷主页。直接睡到 7 点，
                # 既省掉一整夜的请求，也让活跃曲线像人而不是像定时任务。
                wait = human.seconds_until(7)
                logger.info("夜间休息，%.1f 小时后恢复自动检测", wait / 3600)
                self._auto_check_stop.wait(wait)
                continue
            if not self.is_idle():
                # 下载中/检查中/手动冷却期：等 30s 再看，绝不在忙碌时拉主页
                self._auto_check_stop.wait(30)
                continue
            accounts = self.filter_dead([
                (uid, acc) for uid, acc in self.library.all_accounts()
                if not uid.startswith("local:") and not acc.get("local_only")
                # 已注销/被平台重置的号不参与自动检测：拉主页必然失败，
                # 留着只会每轮空跑一次（想复查就在界面勾选后手动检查）
            ])
            if not accounts:
                self._auto_check_stop.wait(60)
                continue
            # 串行：每次只检测"最久未检查"的一个账号
            target_sec, target_acc = min(
                accounts, key=lambda kv: kv[1].get("last_check_at") or 0
            )
            try:
                with self._lock:
                    if self._checking > 0:
                        self._auto_check_stop.wait(30)
                        continue
                    self._checking += 1
                try:
                    info = self.check_account(target_sec)
                    incomplete_mark = "（未拉完，下次检测继续补拉）" if info.get("last_incomplete") else ""
                    self._log(
                        f"自动检测[{info.get('nickname') or target_acc.get('nickname', '')}]："
                        f"新作品 {info.get('new_count', 0)} 条，作品总数 {info.get('last_count', target_acc.get('last_count', 0))} 条{incomplete_mark}"
                    )
                    # 自动下载：检测到新作品就拉详情并立即开始下载（刚拉过主页，
                    # 30s 缓存内不会重复请求主页）
                    if self.auto_download and info.get("new_count"):
                        self._log(f"自动下载：{info.get('nickname') or ''} 有 "
                                  f"{info['new_count']} 条新作品，开始拉取并下载")
                        self.download_new_videos(target_sec, auto_start=True)
                finally:
                    with self._lock:
                        self._checking -= 1
                self._emit("accounts_updated", payload=self.library.all_accounts())
            except DouyinError as exc:
                acc_name = target_acc.get("nickname") or f"用户_{target_sec[-8:]}"
                # 记录失败原因并更新检测时间，避免该失败账号每轮都被选中反复重试
                self.library.update_account(
                    target_sec,
                    last_check_at=time.time(),
                    last_error=f"DouyinError: {exc.message}",
                )
                self._log(f"自动检测[{acc_name}]失败，已跳过该账号: {exc.message}")
                self._emit("accounts_updated", payload=self.library.all_accounts())
            except Exception as exc:  # noqa: BLE001
                logger.exception("auto check error")
                acc_name = target_acc.get("nickname") or f"用户_{target_sec[-8:]}"
                # 记录失败原因并更新检测时间，避免该失败账号每轮都被选中反复重试
                self.library.update_account(
                    target_sec,
                    last_check_at=time.time(),
                    last_error=f"{type(exc).__name__}: {exc}",
                )
                self._log(f"自动检测[{acc_name}]异常，已跳过该账号（原因: {type(exc).__name__}: {exc}）")
                self._emit("accounts_updated", payload=self.library.all_accounts())
            # 每个账号检测完成后间隔 2~5 分钟（随机）再检测下一个
            # 账号间隔同样走重尾 + 节律：夜间被 night_rest 拦住，白天中位 3 分钟
            gap = human.paced_delay(180.0, respect_hours=True, cap=4.0)
            self._auto_check_stop.wait(gap)

    def download_aweme_list(self, sec_uid: str, videos: list[dict], auto_start: bool = True) -> None:
        """将视频库勾选的视频拉取详情后合并为一条 HOME_POSTS 任务。

        auto_start=True 时加入下载列表后立即开始下载；
        auto_start=False 时仅加入下载列表，由下载列表页的「开始下载」统一触发。
        """
        self._manual_busy_until = time.time() + 60
        thread = threading.Thread(target=self._download_aweme_worker, args=(sec_uid, list(videos), auto_start), daemon=True)
        thread.start()

    def _download_aweme_worker(self, sec_uid: str, videos: list[dict], auto_start: bool = True) -> None:
        """包装层：补链期间置忙，视频库据此暂缓联网核对，避免风控误判失效。"""
        with self._lock:
            self._detail_filling += 1
        try:
            self._download_aweme_worker_impl(sec_uid, videos, auto_start)
        finally:
            with self._lock:
                self._detail_filling -= 1

    def _download_aweme_worker_impl(self, sec_uid: str, videos: list[dict], auto_start: bool = True) -> None:
        """把视频库勾选的作品加入下载列表，优先复用本地已有直链。

        旧实现先 fetch_home(limit=1) 取昵称，再逐条调用 fetch_single（aweme/detail）；
        26 条连续请求会被风控拦截（HTTP 200 非 JSON），结果一条也加不进列表。
        现在昵称只读本地账号库；直链依次取视频库行数据、内存主页缓存、
        持久化主页缓存（主页接口本身已返回无水印直链），仅在仍缺链时才做
        一次主页刷新 + 极少量逐条兜底，且连续失败即停。
        """
        acc = self.library.get_account(sec_uid) or {}
        nickname = acc.get("nickname", "") or ""
        url_map = self._url_map_for_account(sec_uid)

        items: list[VideoItem] = []
        missing: list[VideoItem] = []
        filtered = 0
        already = 0
        newly_marked = False
        total = len(videos)
        self._log(f"正在加入下载列表：共 {total} 条，逐条处理中…")
        for idx, v in enumerate(videos, 1):
            aid = str(v.get("aweme_id", "")).strip()
            if not aid:
                continue
            cached = url_map.get(aid)
            title_preview = str(v.get("title") or (cached.title if cached else "") or aid)[:18]
            self._log(f"  加入进度 [{idx}/{total}] {title_preview}")
            # 下载列表只显示新作品：已在视频库/已下载过的不再重复入列
            if self.library.is_downloaded(aid):
                already += 1
                continue
            item = VideoItem(
                aweme_id=aid,
                title=str(v.get("title") or (cached.title if cached else "") or f"抖音作品_{aid}"),
                author=nickname or str(v.get("author") or (cached.author if cached else "") or ""),
                url=str(v.get("url") or (cached.url if cached else "") or "").strip(),
                cover_url=str(v.get("cover_url") or (cached.cover_url if cached else "") or ""),
                create_time=int(v.get("create_time") or (cached.create_time if cached else 0) or 0),
                duration=int(v.get("duration") or (cached.duration if cached else 0) or 0),
                size=int(cached.size) if cached else 0,
                is_image_post=bool(v.get("is_image_post") or (cached.is_image_post if cached else False)),
                url_checked=bool(v.get("url_checked") or (cached.url_checked if cached else False)),
            )
            # 已明确标记的图文/无直链：直接过滤，不为它们发任何请求。
            # 持久标记优先级最高，老缓存即使没有图文字段也不会再漏回视频库。
            if is_non_video(item) or self.library.is_non_video_marked(aid):
                if self.library.mark_non_video(
                    aid, sec_uid, item.title, item.is_image_post, item.url_checked,
                ):
                    newly_marked = True
                filtered += 1
                continue
            (items if item.url else missing).append(item)
        if not nickname:
            nickname = next((i.author for i in items + missing if i.author), "")

        # 缺直链时先做一次主页刷新（同一账号一次请求，远低于逐条详情）。
        if missing and not sec_uid.startswith("local:") and not self._post_api_blocked():
            fresh: dict[str, VideoItem] = {}
            hit = self._video_cache.get(sec_uid)
            if hit and time.time() - hit[0] < 120:
                fresh = {v.aweme_id: v for v in hit[1] if v.aweme_id and v.url}
            if any(i.aweme_id not in fresh for i in missing):
                try:
                    result = self._home_fetch(sec_uid, probe_size=False)
                    fresh = {v.aweme_id: v for v in result.videos if v.aweme_id and v.url}
                    self._video_cache[sec_uid] = (
                        time.time(), list(result.videos),
                        not result.incomplete and not result.stopped_early,
                    )
                    if not result.incomplete and not result.stopped_early:
                        self._store_home_cache(sec_uid, result)
                    if result.nickname and not nickname:
                        nickname = result.nickname
                except Exception as exc:  # noqa: BLE001
                    logger.warning("刷新主页补齐直链失败 %s: %s", sec_uid[:12], exc)
            still: list[VideoItem] = []
            for item in missing:
                src = fresh.get(item.aweme_id)
                if src:
                    # 主页接口已明确判为图文/无直链时一并继承，
                    # 否则最终过滤拿不到判定，红行会漏回视频库。
                    item.is_image_post = item.is_image_post or src.is_image_post
                    item.url_checked = item.url_checked or src.url_checked
                    item.size = item.size or src.size
                if src and src.url:
                    item.url = src.url
                    item.cover_url = item.cover_url or src.cover_url
                    item.duration = item.duration or src.duration
                    items.append(item)
                else:
                    still.append(item)
            missing = still

        # 最后兜底：仅对极少数仍缺链的作品逐条请求，连续失败 2 条即停，避免请求风暴。
        if missing:
            client = DouyinClient()
            consecutive = 0
            filled: list[VideoItem] = []
            still: list[VideoItem] = []
            for item in missing:
                if consecutive >= 2:
                    still.append(item)
                    continue
                try:
                    r = client.fetch_single(item.aweme_id)
                    src = r.videos[0] if r.videos else None
                    if src:
                        # 详情接口返回的图文字段同样要继承，不能只拷直链。
                        item.is_image_post = item.is_image_post or src.is_image_post
                        item.url_checked = item.url_checked or src.url_checked
                        item.size = item.size or src.size
                    if src and src.url:
                        item.url = src.url
                        item.cover_url = item.cover_url or src.cover_url
                        item.duration = item.duration or src.duration
                        item.size = item.size or src.size
                        filled.append(item)
                        consecutive = 0
                    else:
                        consecutive += 1
                        still.append(item)
                except DouyinError as exc:
                    if getattr(exc, "code", "") == "NOT_FOUND":
                        # 平台明确返回 filter_detail（已删除/私密/仅自己可见）：
                        # 不是网络问题，不要再放进下载列表反复失败，也不算新作品。
                        if self.library.mark_non_video(
                            item.aweme_id, sec_uid, item.title,
                            is_image_post=False, url_checked=True,
                            reason=REASON_PRIVATE,
                            create_time=item.create_time,
                        ):
                            newly_marked = True
                        self.library.remove_new_video(sec_uid, item.aweme_id)
                        self._log(
                            f"作品[{str(item.title)[:18]}]已删除或私密，暂不可下载，"
                            f"视频库灰显标注（网端恢复后会自动变回未下载）"
                        )
                        continue
                    consecutive += 1
                    still.append(item)
                    logger.info("兜底补齐作品 %s 详情失败: %s", item.aweme_id[:12], exc)
                except Exception as exc:  # noqa: BLE001
                    consecutive += 1
                    still.append(item)
                    logger.info("兜底补齐作品 %s 详情失败: %s", item.aweme_id[:12], exc)
                time.sleep(human.human_delay(1.0, sigma=0.45, cap=3.5))
            items.extend(filled)
            missing = still

        # 图文/静态图配音频、最终仍无直链的作品：不入下载列表（用户口径：过滤掉）。
        # 补链流程已跑完，此时仍无直链即为确认无直链；老数据未标记的不误伤。
        for item in items + missing:
            if not item.url:
                item.url_checked = True
        kept: list[VideoItem] = []
        for i in items + missing:
            # 补链后仍判为图文/确认无直链 → 直接跳过，并持久标记，
            # 使这条作品在任何刷新/缓存重建后都不会再出现在视频库。
            if is_non_video(i) or self.library.is_non_video_marked(i.aweme_id):
                if self.library.mark_non_video(
                    i.aweme_id, sec_uid, i.title, i.is_image_post, i.url_checked,
                ):
                    newly_marked = True
            else:
                kept.append(i)
        filtered += len(items) + len(missing) - len(kept)
        all_items = kept
        if newly_marked:
            self._emit(
                "library_non_video_marked",
                payload={"sec_uids": [sec_uid], "reason": "加入下载列表时判定为图文/无直链"},
            )
        if newly_marked or filtered:
            # 新作品数量以 new_videos 为准：标记时已同步剔除，立刻刷新账号库列。
            self._emit("accounts_updated", payload=self.library.all_accounts())
        if not all_items:
            name = nickname or f"用户_{sec_uid[-8:]}"
            if already:
                self._recount_new_videos_after_download([])
                if self.library.get_account(sec_uid):
                    self._log(f"{name}：已存在账号，本次下载跳过，请在视频库检查新作品")
                else:
                    self._log(f"勾选的 {already} 条均已下载，没有可加入的新作品")
            else:
                self._log(f"勾选的 {filtered} 条均为图文/无视频直链作品，已全部过滤，未加入下载列表")
            return
        for item in all_items:
            item.author = nickname or item.author
        if already:
            self._log(f"已过滤 {already} 条已下载作品（下载列表只显示新作品）")
        if filtered:
            self._log(f"已过滤 {filtered} 条图文/无视频直链作品（本地文件与下载记录保留）")
        result = ParseResult(item_type=ItemType.HOME_POSTS, key=sec_uid, max_cursor=0, has_more=False)
        result.nickname = nickname or f"用户_{sec_uid[-8:]}"
        result.description = result.nickname
        result.videos = all_items
        task = DownloadTask(task_id=uuid.uuid4().hex[:12], parse_result=result, status=TaskStatus.PENDING)
        task.items = all_items
        for item in all_items:
            item.task_id = task.task_id
            item.group_name = result.group_name
        with self._lock:
            self.tasks[task.task_id] = task
        self._emit("task_added", task_id=task.task_id, payload=task)
        if auto_start:
            self._log(f"已提交下载勾选的 {len(all_items)} 条视频")
            self.start_download([task.task_id])
        else:
            self._log(f"已添加 {len(all_items)} 条视频到下载列表，请点击下载列表「开始下载」")

    def download_new_videos(self, sec_uid: str, auto_start: bool = False) -> None:
        """为收藏账号拉取最新作品并加入下载列表（默认不自动下载，由下载列表统一触发；已下载自动跳过）。"""
        self._manual_busy_until = time.time() + 60
        thread = threading.Thread(target=self._download_new_worker, args=(sec_uid, auto_start), daemon=True)
        thread.start()

    def _download_new_worker(self, sec_uid: str, auto_start: bool = False) -> None:
        client = DouyinClient()
        try:
            result = self._home_fetch(sec_uid, limit=54)
        except DouyinError as exc:
            if exc.code == "POST_BLOCKED":
                left = max(0, int(self._post_blocked_until - time.time()))
                self._log(f"主页列表接口受限，{left // 60} 分 {left % 60} 秒后自动解除；"
                          f"本次未能拉取新作品列表")
            else:
                self._log(f"拉取新作品失败: {exc.message}")
            return
        # 图文/静态图配音频、无直链作品不进下载列表
        downloadable = [v for v in result.videos if not is_non_video(v)]
        filtered = len(result.videos) - len(downloadable)
        if filtered:
            self._log(f"账号[{result.nickname or self._acc_label(sec_uid)}]："
                      f"已过滤 {filtered} 条图文/无视频直链作品")
        # 下载列表只显示新作品：已下载过的、已标记跳过的一律不进来
        fresh = self._new_items_only(downloadable)
        dropped = len(downloadable) - len(fresh)
        nickname = result.nickname or sec_uid[:8]
        if dropped:
            self._log(f"账号[{nickname}]：已过滤 {dropped} 条已下载作品，下载列表只显示 {len(fresh)} 条新作品")
        result.videos = fresh
        if not fresh:
            self._recount_new_videos_after_download([])
            if self.library.get_account(sec_uid):
                self._log(f"{nickname}：已存在账号，本次下载跳过，请在视频库检查新作品")
            else:
                self._log(f"账号[{nickname}]：没有可下载的新作品，本次跳过")
            return
        task = DownloadTask(
            task_id=uuid.uuid4().hex[:12],
            parse_result=result,
            status=TaskStatus.PENDING,
        )
        task.items = result.videos
        for item in task.items:
            item.task_id = task.task_id
            item.group_name = result.group_name
        with self._lock:
            self.tasks[task.task_id] = task
        self._emit("task_added", task_id=task.task_id, payload=task)
        if auto_start:
            self._log(f"账号[{result.group_name}]：拉取 {len(result.videos)} 条，开始增量下载")
            self.start_download([task.task_id])
        else:
            self._log(f"账号[{result.group_name}]：拉取 {len(result.videos)} 条，已加入下载列表（未自动下载）")
