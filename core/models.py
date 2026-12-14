# -*- coding: utf-8 -*-
"""数据模型定义。"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


# 单个文件名的 UTF-8 字节上限。SMB/网络盘限 255 字节，再留 ".part" 5 字节余量。
MAX_FILENAME_BYTES = 240


class ItemType(str, Enum):
    """解析出的下载条目类型。"""

    HOME_POSTS = "主页作品"      # 账号全部作品
    MIX = "视频合集"            # 合集
    SINGLE = "单个视频"          # 单个视频


class TaskStatus(str, Enum):
    PENDING = "等待"
    QUEUED = "排队中"
    PARSING = "解析中"
    DOWNLOADING = "下载中"
    PAUSED = "已暂停"
    SUCCESS = "成功"
    FAILED = "失败"
    SKIPPED = "跳过"


@dataclass
class VideoItem:
    """单个视频条目。"""

    aweme_id: str
    title: str
    author: str = ""
    url: str = ""                 # 无水印播放地址
    cover_url: str = ""
    create_time: int = 0
    size: int = 0
    duration: int = 0
    status: TaskStatus = TaskStatus.PENDING
    progress: float = 0.0
    local_path: str = ""
    error: str = ""
    # 所属父任务信息
    task_id: str = ""
    group_name: str = ""          # 保存子目录名（账号/合集名/单视频）
    save_dir: str = ""            # 最终保存目录
    # 图文/静态照片配音频（接口 images 非空）；老数据默认 False，避免误伤
    is_image_post: bool = False
    # 已明确核对过是否存在播放直链；老缓存没有 url 字段时为 False，避免把正常作品全过滤
    url_checked: bool = False
    # 网端已确认失效、本地也没有副本（只存在于账号库 stale_videos 证据里）：
    # 视频库仍要列出这一行并标橙色「网端失效」，不能因为"没下载过"就消失
    stale_known: bool = False

    @property
    def filename(self) -> str:
        """生成规范文件名：标题_awemeid.mp4（标题已清洗，aweme_id 后缀防同名覆盖）。

        长度按 UTF-8 字节数收紧，不按字符数：SMB/网络盘（\\192.168.x.x 映射盘）
        对单个文件名限 255 **字节**，中文一字 3 字节、emoji 4 字节，
        按 80 个字符截断后很容易超限，open() 会抛 OSError [Errno 22]
        Invalid argument，表现就是「下载瞬间全失败、盘上却什么都没有」。
        预留 ".part" 5 字节，整名控制在 240 字节内。
        """
        clean = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", self.title).strip()
        clean = re.sub(r"\s+", " ", clean)
        clean = clean[:80] if clean else "无标题"
        suffix = f"_{self.aweme_id}.mp4"
        budget = MAX_FILENAME_BYTES - len(suffix.encode("utf-8"))
        raw = clean.encode("utf-8")
        if budget > 0 and len(raw) > budget:
            clean = raw[:budget].decode("utf-8", "ignore").rstrip(" ._")
        if not clean:
            clean = "无标题"
        return f"{clean}{suffix}"

    def to_row(self) -> tuple:
        return (
            self.aweme_id,
            self.author,
            self.title,
            self.status.value,
            f"{self.progress:.0f}%",
            self.error,
        )


@dataclass
class ParseResult:
    """一次链接解析的结果。"""

    item_type: ItemType
    key: str                      # sec_user_id / mix_id / aweme_id
    nickname: str = ""
    description: str = ""
    videos: list[VideoItem] = field(default_factory=list)
    max_cursor: int = 0
    has_more: bool = False
    incomplete: bool = False  # 翻页因连续空页达到重试上限提前结束（作品总数未拉完）
    soft_empty_pages: int = 0  # 合法空页（游标正常前进）累计页数，仅用于日志与诊断
    login_required: bool = False  # 接口回「需登录」引导（not_login_module），重试无用
    stopped_early: bool = False  # 撞见整页已见作品而提前停止（增量模式，不是拉完）
    tail_exhausted: bool = False  # 低产出尾部保护命中：平台在该位置不再给数据（空尾）

    @property
    def group_name(self) -> str:
        if self.item_type == ItemType.HOME_POSTS:
            return self.nickname or f"用户_{self.key[-8:]}"
        if self.item_type == ItemType.MIX:
            return self.description or f"合集_{self.key[:8]}"
        return "单视频"


def tail_result_accepted(tail_exhausted: bool, fetched: int, prev_count: int) -> bool:
    """空尾是否应按"拉到底"处理（2026-12-13 实测口径）。

    场景：小小敏 库内 118 条、网端 aweme_count 115，主页翻到第 16 页只有 108 条，
    前 6 页给满 108 条后全是合法空页 —— 平台在这个位置就不再往下给了。旧行为把
    它判成 incomplete，于是每次检查都报"未拉完"、冷却 120s，下次又从第 0 页重翻
    一遍，永远补不上，还平白制造噪音。

    判据：本次条数 **不高于**上次已知条数。真变多时仍按 incomplete 处理——那更
    可能是被限流截断，不能当成到底。prev_count 为 0（首次、无缓存）时也不认，
    没有"上次"可比，保守沿用旧行为。
    """
    return bool(tail_exhausted and prev_count > 0 and fetched <= prev_count)


@dataclass
class DownloadTask:
    """下载任务（对应一个解析结果）。"""

    task_id: str
    parse_result: ParseResult
    status: TaskStatus = TaskStatus.PENDING
    created_at: float = field(default_factory=time.time)
    items: list[VideoItem] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def done(self) -> int:
        return sum(1 for i in self.items if i.status == TaskStatus.SUCCESS)

    @property
    def failed(self) -> int:
        return sum(1 for i in self.items if i.status == TaskStatus.FAILED)


# 静态照片配音频（图集）作品的典型体积上限：800 KB。
# 只有"确认无直链 + 已知体积落在这个区间"才判为图文；体积未知（0）
# 或更大的一律保留，避免把接口暂时没给直链的正常视频整批误杀。
SMALL_VIDEO_LIMIT = 800 * 1024


def is_non_video(item: VideoItem) -> bool:
    """是否需要过滤的「静态照片+音频」条目。

    只有两类会被过滤：
    1. 平台明确标记图文/图集（images 非空）；
    2. 已确认无视频直链，且已知文件体积小于 800 KB（静态照片配音频特征）。

    体积未知（size=0，常见于刚解析出的新作品）一律不算图文，必须保留
    并交给补链流程。老数据没有标记时同样返回 False，不误伤已有作品。
    """
    if item.is_image_post:
        return True
    if item.url_checked and not item.url:
        return 0 < item.size < SMALL_VIDEO_LIMIT
    return False
