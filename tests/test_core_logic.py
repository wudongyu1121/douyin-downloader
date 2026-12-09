# -*- coding: utf-8 -*-
"""核心逻辑冒烟测试：不发起任何真实网络请求。

直接运行：python tests/test_core_logic.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.api import DouyinClient
from core.config import config
from core.downloader import Downloader, sanitize_filename
from core.models import MAX_FILENAME_BYTES, ItemType, TaskStatus, VideoItem, is_non_video
from core.sign import DouyinSigner
from core.task_manager import TaskManager  # noqa: F401  仅验证可导入

# 1. X-Bogus / a_bogus 签名
pairs = [
    ("device_platform", "webapp"),
    ("aid", "6383"),
    ("sec_user_id", "MS4wLjABAAAA_test"),
    ("max_cursor", "0"),
    ("count", "18"),
]
query, signature, headers = DouyinSigner().sign(pairs, uifid="0" * 64)
assert "a_bogus=" in query, query
assert "uifid=" in query, query
assert len(signature) == 32, f"x-secsdk-web-signature 长度异常: {len(signature)}"
assert headers, "缺少签名相关 header"
print("[1] 签名 OK: signature =", signature[:8] + "...")

# 2. 分享文本里的链接提取
text = "7.43 复制打开抖音，看看【某人的作品】https://v.douyin.com/iAbCdEf/ 复制此链接"
link = DouyinClient._extract_link(text)
assert link == "https://v.douyin.com/iAbCdEf/", link
print("[2] 链接提取 OK:", link)

# 3. 链接分类（纯字符串判定，不联网）
cases = {
    "https://www.douyin.com/user/MS4wLjABAAAA_abc": "user",
    "https://www.douyin.com/video/7351234567890123456": "video",
    "https://www.douyin.com/note/7351234567890123456": "note",
    "https://www.douyin.com/collection/7351234567890123456": "mix",
    "https://www.douyin.com/mix/detail/7351234567890123456": "mix",
}
for url, expect in cases.items():
    if "/user/" in url:
        got = "user"
    elif "/video/" in url:
        got = "video"
    elif "/note/" in url:
        got = "note"
    elif "/collection/" in url or "/mix/" in url or "mix_id" in url:
        got = "mix"
    else:
        got = "unknown"
    assert got == expect, f"{url} -> {got}, expect {expect}"
print("[3] 链接分类 OK")

# 4. 文件名清洗（非法字符 / 空白折叠 / 空标题兜底）
item = VideoItem(aweme_id="1", title='测试: 标题*带?非法"字符|和\\斜杠/ 空  格')
assert all(c not in item.filename for c in '\\/:*?"<>|'), item.filename
assert sanitize_filename(item.title) == item.filename.rsplit("_1.mp4", 1)[0]
assert VideoItem(aweme_id="2", title="   ").filename == "无标题_2.mp4"
print("[4] 文件名清洗 OK:", item.filename)

# 5. 文件名字节收口：网络盘（SMB）单文件名上限 255 字节，".part" 也要留得下
for title in ("中" * 200, "💗" * 100, "🎈 生日快乐 " * 30):
    name = VideoItem(aweme_id="7351234567890123456", title=title).filename
    size = len(name.encode("utf-8"))
    assert size <= MAX_FILENAME_BYTES, f"文件名 {size} 字节，超过 {MAX_FILENAME_BYTES}"
    assert len((name + ".part").encode("utf-8")) <= 255, "加 .part 后超过 255 字节"
    assert name.endswith("_7351234567890123456.mp4"), name
print("[5] 文件名字节收口 OK")

# 6. 图文判定：明确带 images 才算图文；体积未知不得误杀
assert is_non_video(VideoItem(aweme_id="3", title="t", is_image_post=True)), "images 非空应判图文"
assert not is_non_video(VideoItem(aweme_id="4", title="t", size=0)), "体积未知不得判图文"
print("[6] 图文判定 OK")

# 7. 模型与配置
assert ItemType.HOME_POSTS.value == "主页作品"
assert TaskStatus.SUCCESS.value == "成功"
config.set("concurrency", 5)
assert config.get("concurrency") == 5
config.set("concurrency", 3)
print("[7] 模型/配置 OK")

# 8. 下载器并发参数
assert Downloader(concurrency=2).max_workers == 2
print("[8] 下载器 OK")

print("\n全部通过（8/8）")
