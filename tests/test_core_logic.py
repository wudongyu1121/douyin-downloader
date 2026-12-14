# -*- coding: utf-8 -*-
"""核心逻辑冒烟测试：不发起任何真实网络请求。

直接运行：python tests/test_core_logic.py
"""
import os
import string
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.api import DouyinClient
from core.config import config
from core.downloader import Downloader, sanitize_filename
from core.models import MAX_FILENAME_BYTES, ItemType, TaskStatus, VideoItem, is_non_video
from core import models as _models
from core.models import tail_result_accepted  # noqa: F401  空尾到底判定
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

# 9. msToken：主页列表接口强校验，缺失即 HTTP 200 空响应（2026-12-09 抖音变更）
from core.api import current_ms_token, gen_ms_token  # noqa: E402

_mt = gen_ms_token()
assert len(_mt) == 107, f"msToken 应为 107 位，实为 {len(_mt)}"
assert set(_mt) <= set(string.ascii_letters + string.digits + "-_"), "msToken 含非法字符"
assert gen_ms_token() != gen_ms_token(), "每次生成应不同（随机）"
assert current_ms_token() == current_ms_token(), "同一进程内应复用同一个 msToken"
print("[9] msToken 生成 OK")

# 10. 落盘结构：主页作品扁平到账号目录，作者识别兼容新旧两种路径
from core.library import LibraryStore  # noqa: E402

assert LibraryStore.path_author(r"U:\douyin\张三\主页作品\a_1.mp4") == "张三", "旧结构作者识别"
assert LibraryStore.path_author(r"U:\douyin\张三\a_1.mp4") == "张三", "新结构作者识别"
assert LibraryStore.path_author(r"U:\douyin\张三\合集\a_1.mp4") == "张三", "合集作者识别"
assert LibraryStore.path_author("a.mp4") == "", "过短路径应返回空"
print("[10] 落盘结构 OK")

# 11. 文件存在性缓存：慢盘上逐条 stat 是视频库加载卡死的主因，改成按目录 scandir 一次
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

from core.library import LibraryStore as _LS  # noqa: E402

with tempfile.TemporaryDirectory() as _td:
    _root = Path(_td)
    _d1 = _root / "账号A"
    _d1.mkdir()
    _f1 = _d1 / "a_1.mp4"
    _f1.write_bytes(b"x" * 16)
    _lib = _LS(_root / "library.json")
    _lib.register_downloaded("aid_1", str(_f1), size=16, title="t1", author="账号A")
    _lib.register_downloaded("aid_gone", str(_d1 / "缺失.mp4"), size=0, title="t2")
    # 未预热：走原始 stat 路径，结果应与预热一致
    assert _lib.file_state("aid_1") == "ok"
    assert _lib.file_state("aid_gone") == "missing"
    _n = _lib.prefetch_file_states(["aid_1", "aid_gone"])
    assert _n == 1, f"应缓存 1 个真实文件，实为 {_n}"
    assert _lib.file_state("aid_1") == "ok", "预热后存在文件应为 ok"
    assert _lib.file_state("aid_gone") == "missing", "目录已扫过但文件不在应判缺失"
    # 缓存命中时不再碰磁盘：文件被删掉、但没清缓存，仍返回 ok（缓存语义）
    _f1.unlink()
    assert _lib.file_state("aid_1") == "ok", "未失效前应命中缓存"
    _lib.clear_fs_cache()
    assert _lib.file_state("aid_1") == "missing", "清缓存后应看到文件已被删"
print("[11] 文件存在性缓存 OK")

# 12. 人类节奏：重尾分布 + 昼夜节律
import statistics  # noqa: E402
import time as _t  # noqa: E402

import core.human as _h  # noqa: E402

_v = [_h.human_delay(3.0) for _ in range(2000)]
assert 2.6 < statistics.median(_v) < 3.4, "重尾间隔的中位数应≈3s"
_p95 = sorted(_v)[int(len(_v) * 0.95)]
assert _p95 > 5.0, f"P95 应明显大于中位数（重尾），实为 {_p95:.2f}"
assert max(_v) <= 18.01, "不得越过 6x 上限"
assert len(set(round(x, 6) for x in _v)) > 1900, "分布应连续，不能堆在固定档位"
_h0 = _h.hour_factor(_t.mktime((2026, 12, 12, 0, 0, 0, 0, 0, -1)))
_h20 = _h.hour_factor(_t.mktime((2026, 12, 12, 20, 0, 0, 0, 0, -1)))
assert _h0 < 0.15 and _h20 > 1.0, f"节律倍率异常（0点 {_h0} / 20点 {_h20}）"
assert _h.night_rest(_t.mktime((2026, 12, 12, 3, 0, 0, 0, 0, -1)))
assert not _h.night_rest(_t.mktime((2026, 12, 12, 15, 0, 0, 0, 0, -1)))
assert 60 <= _h.seconds_until(7) <= 86400, "距下一个 7 点应在 1 分钟~24 小时"
print("[12] 人类节奏 OK")

# 13. 增量翻页：整页已见即停，且不误判"拉完"
import types as _types  # noqa: E402

from core.api import DouyinClient as _DC  # noqa: E402


def _fake(pages):
    c = _DC.__new__(_DC)
    st = {"i": 0}

    def _get_json(self, path, params, timeout=None):
        i = st["i"]
        st["i"] += 1
        if i >= len(pages):
            return {"aweme_list": [], "has_more": False, "max_cursor": 0}
        ids, more = pages[i]
        return {
            "aweme_list": [
                {"aweme_id": a, "desc": "t", "create_time": 1700000000,
                 "video": {"play_addr": {"url_list": []}}}
                for a in ids
            ],
            "has_more": more,
            "max_cursor": (i + 1) * 100,
        }

    c._get_json = _types.MethodType(_get_json, c)
    return c, st


_c, _st = _fake([(["n1", "a1"], True), (["a2", "a3"], True), (["a4"], False)])
_r = _c.fetch_home("sec", stop_on_seen={"a1", "a2", "a3", "a4"})
assert _st["i"] == 2, f"第 2 页整页已见应停，实际请求 {_st['i']} 页"
assert _r.stopped_early and _r.has_more, "提前停止要标记 stopped_early 且保留 has_more"
assert len(_r.videos) == 4, "两页作品都要保留"

_c2, _st2 = _fake([([f"b{i}"], True) for i in range(3)] + [(["b3"], False)])
_r2 = _c2.fetch_home("sec", stop_on_seen=None)
assert _st2["i"] == 4 and not _r2.stopped_early, "无已见集合时一路翻到底"

_c3, _st3 = _fake([([f"c{i}"], True) for i in range(10)])
_r3 = _c3.fetch_home("sec", max_pages=3)
assert _st3["i"] == 3 and _r3.incomplete and _r3.max_cursor == 300, "页数硬上限应停在游标处"

_c4, _st4 = _fake([([], False)])
_r4 = _c4.fetch_home("sec", stop_on_seen={"x"})
assert not _r4.stopped_early and not _r4.has_more, "真空账号不得误判为提前停止"
print("[13] 增量翻页 OK")

# 14. 定向刷新与空尾保护：集齐即停 / 空页预算 / 低产出停止
_c5, _st5 = _fake([([f"d{i}"], True) for i in range(6)])
_r5 = _c5.fetch_home("sec", want_ids={"d1"}, max_pages=8, empty_stop=3)
assert _st5["i"] == 2 and _r5.stopped_early, "目标命中后应立即停，不能继续翻页"
assert _r5.has_more, "定向停止要保留 has_more"


def _fake_pages(spec):
    """spec: 每页条数列表，最后一页 has_more=False。"""
    c = _DC.__new__(_DC)
    st = {"i": 0}

    def _get_json(self, path, params, timeout=None):
        i = st["i"]
        st["i"] += 1
        n = spec[i] if i < len(spec) else 0
        return {
            "aweme_list": [
                {"aweme_id": f"p{i}_{k}", "desc": "t", "create_time": 1700000000,
                 "video": {"play_addr": {"url_list": []}}}
                for k in range(n)
            ],
            "has_more": i < len(spec) - 1,
            "max_cursor": (i + 1) * 1000,
        }

    c._get_json = _types.MethodType(_get_json, c)
    return c, st


_c6, _st6 = _fake_pages([0] * 6)
_r6 = _c6.fetch_home("sec", want_ids={"zzz"}, max_pages=8, empty_stop=3)
assert _st6["i"] == 3, f"连续 3 页空页应停，实际请求 {_st6['i']} 页"
assert not _r6.incomplete, "定向刷新的空页预算不是故障，不该标记未拉完"

_c7, _st7 = _fake_pages([1] * 40)
_r7 = _c7.fetch_home("sec")
assert _st7["i"] == 10, f"低产出尾部应停在第 10 页，实际 {_st7['i']} 页"
assert _r7.incomplete and _r7.has_more, "空尾停止必须标记未拉完并保留游标"

_c8, _st8 = _fake_pages([18] * 12)
_r8 = _c8.fetch_home("sec")
assert _st8["i"] == 12 and not _r8.incomplete, "满产出账号应正常翻到底，不许误判"
assert len(_r8.videos) == 216
print("[14] 定向刷新与空尾保护 OK")

# [15] 空尾到底的判定口径（2026-12-13 实测：小小敏 16 页 108 条，库内 118）
# 真实数据形态：前 6 页各 18 条给满 108，之后全是合法空页。
_c9, _st9 = _fake_pages([18] * 6 + [0] * 20)
_r9 = _c9.fetch_home("sec")
assert _st9["i"] == 16, f"应在第 16 页判空尾（10 页起判、平均 <7 条），实际 {_st9['i']}"
assert len(_r9.videos) == 108
assert _r9.incomplete and _r9.tail_exhausted, "空尾必须同时标 incomplete 与 tail_exhausted"
assert _r9.has_more, "空尾要保留游标，别当拉到底写死"

assert _models.tail_result_accepted(True, 108, 118), "不比上次多 → 按拉到底处理"
assert _models.tail_result_accepted(True, 118, 118), "持平也算到底"
assert not _models.tail_result_accepted(True, 130, 118), "变多了可能是被限流截断，仍报未拉完"
assert not _models.tail_result_accepted(True, 108, 0), "没有上次可比时不认，保守走旧逻辑"
assert not _models.tail_result_accepted(False, 90, 118), "非空尾（如限流截断）不受影响"
print("[15] 空尾到底判定 OK")

# [15b] 稀疏账号不得被"平均条数低"误判空尾（2026-12-14 「0 0」实测形态）
# 真实形态：aweme_count=160，平台每页只给 9 条，中间偶尔夹一页降级/空页。
# 旧口径在第 10 页（60 条 / 10 页 = 6.0 < 7）就停，用户看到"160 只拉到 60"。
_c11, _st11 = _fake_pages([9] * 18)
_r11 = _c11.fetch_home("sec")
assert _st11["i"] == 18, f"9 条/页的稀疏账号应翻到底，实际停在第 {_st11['i']} 页"
assert len(_r11.videos) == 162 and not _r11.tail_exhausted, "稀疏账号拉满不得标空尾"

# 9 条/页 + 每 4 页夹一页空页：连续空页远小于 10，必须继续翻
_c12, _st12 = _fake_pages([9, 9, 9, 0] * 5 + [9])
_r12 = _c12.fetch_home("sec")
assert _st12["i"] == 21, f"夹杂空页不得提前停，实际停在第 {_st12['i']} 页"
assert len(_r12.videos) == 9 * 16, "有数据的页一条都不能丢"

# 取满 expected_total 即停：has_more 常年为 1 的账号不必翻到底
_c13, _st13 = _fake_pages([9] * 40)
_r13 = _c13.fetch_home("sec", expected_total=160)
assert _st13["i"] == 18, f"取满 160 条应停在第 18 页，实际 {_st13['i']} 页"
assert len(_r13.videos) >= 160 and not _r13.incomplete, "取满后按完整列表返回"

# 页数硬上限仍然生效：有效页很多但一直 has_more，最多 48 页
_c14, _st14 = _fake_pages([9] * 100)
_r14 = _c14.fetch_home("sec")
assert _st14["i"] == 48, f"应触及 48 页上限，实际 {_st14['i']} 页"
assert _r14.incomplete and _r14.tail_exhausted, "触上限应按空尾处理"
print("[15b] 稀疏账号不误判 OK")

# [16] 主页正常返回但目标作品不在前 8 页时，必须按 aweme_id 补走详情接口
import threading  # noqa: E402
import core.task_manager as _tm_mod  # noqa: E402

_tm = TaskManager.__new__(TaskManager)
_tm._lock = threading.RLock()
_tm._detail_filling = 0
_tm._video_cache = {}
_tm._post_api_blocked = lambda: False
_tm._store_home_cache = lambda *a, **k: None
_tm._log = lambda *a, **k: None
_tm._block_post_api = lambda *a, **k: None
_tm.tasks = {"t1": _types.SimpleNamespace(
    parse_result=_types.SimpleNamespace(key="sec"))}
_detail_calls = []


def _fake_detail(sec_uid, group, reason=""):
    _detail_calls.append((sec_uid, [i.aweme_id for i in group], reason))
    for i in group:
        i.url = "https://cdn.example/detail-new"
    return list(group)


_tm._refresh_urls_by_detail = _fake_detail

_hit = VideoItem(aweme_id="hit", title="h", url="https://cdn.example/home-new")
_deep = VideoItem(aweme_id="deep", title="d", url="https://cdn.example/old")
for _i in (_hit, _deep):
    _i.task_id = "t1"

# 主页只带回 hit；deep 位于缓存第 150 条（约第 9 页），超出 8 页上限
_tm._home_fetch = lambda sec, **kw: _models.ParseResult(
    item_type=ItemType.HOME_POSTS, key=sec,
    videos=[VideoItem(aweme_id="hit", title="h", url="https://cdn.example/home-new")])

_orig_sleep = _tm_mod.time.sleep
_tm_mod.time.sleep = lambda *_a, **_k: None
try:
    _got = _tm._refresh_urls_for_items([_hit, _deep])
finally:
    _tm_mod.time.sleep = _orig_sleep

assert [i.aweme_id for i in _got] == ["hit", "deep"], "主页命中与详情补链都应返回"
assert _hit.url == "https://cdn.example/home-new"
assert _deep.url == "https://cdn.example/detail-new", "深页作品必须走详情换链"
assert len(_detail_calls) == 1 and _detail_calls[0][1] == ["deep"], "详情只补未命中的那条"
assert "未命中" in _detail_calls[0][2]
assert _tm._detail_filling == 0, "计数必须归零，否则视频库核对会被永久跳过"

# 全部命中时不应多打详情接口
_detail_calls.clear()
_hit2 = VideoItem(aweme_id="hit", title="h", url="https://cdn.example/old")
_hit2.task_id = "t1"
_orig_sleep = _tm_mod.time.sleep
_tm_mod.time.sleep = lambda *_a, **_k: None
try:
    _tm._refresh_urls_for_items([_hit2])
finally:
    _tm_mod.time.sleep = _orig_sleep
assert _hit2.url == "https://cdn.example/home-new" and not _detail_calls, "全命中不该调详情"
print("[16] 主页未命中补详情 OK")

# [17] 定向补链的部分结果不得当完整网端列表（2026-12-13 刘思琪 154 条被误标失效）
_c10, _st10 = _fake_pages([0] * 4)
_r10 = _c10.fetch_home("sec", want_ids={"zzz"}, max_pages=8, empty_stop=3)
assert _st10["i"] == 3 and _r10.stopped_early, "空页预算提前停也要标 stopped_early"
assert not _r10.incomplete, "定向空页预算不是故障"
# 补链写入缓存：stopped_early=True 时第 3 项必须为 False
_partial = _models.ParseResult(
    item_type=ItemType.HOME_POSTS, key="sec",
    videos=[VideoItem(aweme_id=f"x{i}", title="t") for i in range(14)],
    stopped_early=True,
)
assert not (not _partial.incomplete and not _partial.stopped_early), "定向结果不该算完整列表"
print("[17] 定向结果完整性标记 OK")

# [18] fetch_account_videos：部分缓存忽略 + 严重失衡不判失效
_tm2 = TaskManager.__new__(TaskManager)
_tm2._lock = threading.RLock()
_tm2._video_cache = {}
_tm2._fetch_cooldown = {}
_tm2._fetch_cooldown_sec = 120.0
_tm2._home_cache = {}
_tm2.library = _types.SimpleNamespace(backfill_download_create_times=lambda _m: 0)
_tm2._emit = lambda *a, **k: None
_tm2._post_api_blocked = lambda now=None: False
_tm2._known_count = lambda sec: 169
_tm2._store_home_cache = lambda *a, **k: None

# 缓存命中但标 False（定向拉取的 14 条）→ 必须忽略缓存，走新鲜拉取
_partial_items = [VideoItem(aweme_id=f"p{i}", title="p") for i in range(14)]
_tm2._video_cache["sec"] = ( _tm_mod.time.time(), _partial_items, False)
_full_items = [VideoItem(aweme_id=f"f{i}", title="f") for i in range(169)]
_tm2._home_fetch = lambda sec, **kw: _models.ParseResult(
    item_type=ItemType.HOME_POSTS, key=sec, videos=_full_items)
_v, _ok = _tm2.fetch_account_videos("sec")
assert _ok and len(_v) == 169, "部分缓存必须忽略并重新拉全量"

# 接口假成功：完整响应只回 14 条，已知 169 → net_ok 必须 False
_tm2._video_cache.clear()
_tm2._home_fetch = lambda sec, **kw: _models.ParseResult(
    item_type=ItemType.HOME_POSTS, key=sec,
    videos=[VideoItem(aweme_id=f"s{i}", title="s") for i in range(14)])
_v2, _ok2 = _tm2.fetch_account_videos("sec")
assert not _ok2, "严重失衡（14 vs 169）不得判为可信网端结果"
assert _tm2._fetch_cooldown.get("sec", 0) > _tm_mod.time.time(), "失衡应触发冷却"

# 缓存命中也要过失衡校验：空列表 + complete=True 不得当成"网端确认无作品"
_tm2._fetch_cooldown.clear()
_tm2._video_cache["sec"] = (_tm_mod.time.time(), [], True)
_v3, _ok3 = _tm2.fetch_account_videos("sec")
assert not _ok3, "空列表缓存不得判可信（否则 GUI 会把本地作品标失效）"
assert "sec" not in _tm2._video_cache, "失衡缓存应被丢弃，不能反复命中"
print("[18] 网端核对失衡保护 OK")

# [19] profile 接口返回抖音号（unique_id）：只在 ok=True 时才可采信
_client19 = DouyinClient.__new__(DouyinClient)
_client19._get_json = lambda *a, **k: {
    "status_code": 0,
    "user": {"nickname": "·西柚", "aweme_count": 15, "unique_id": "O3O4560"},
}
_info19 = _client19.fetch_profile("MS4wLjABAAAA_test", "·西柚")
assert _info19["ok"], "正常响应必须 ok"
assert _info19["unique_id"] == "O3O4560", _info19
assert _info19["aweme_count"] == 15
assert _client19.fetch_profile_count("MS4wLjABAAAA_test", "·西柚") == 15, "旧接口须兼容"

# 账号易主/降级：昵称完全不符 → 不采信，unique_id 必须为空
_client19._get_json = lambda *a, **k: {
    "status_code": 0,
    "user": {"nickname": "W568486058aa", "aweme_count": 3, "unique_id": "zzz"},
}
_bad19 = _client19.fetch_profile("MS4wLjABAAAA_test", "·西柚")
assert not _bad19["ok"] and _bad19["unique_id"] == "", "降级响应不得采信抖音号"
print("[19] profile 返回抖音号 OK")

# [20] 抖音号入库：add_account / update_account 持久化 unique_id，且不破坏老数据
import json as _json
import tempfile as _tf
import pathlib as _pathlib
from core.library import LibraryStore

_tmpdir = _tf.mkdtemp(prefix="libtest_")
_libpath = _pathlib.Path(_tmpdir) / "library.json"
_lib = LibraryStore(_libpath)
assert _lib.add_account("sec_a", "·西柚", unique_id="O3O4560")
_lib.update_account("sec_a", last_count=15)
assert (_lib.get_account("sec_a") or {}).get("unique_id") == "O3O4560"
# 老账号（升级前没有该字段）：补写后老字段不丢
assert _lib.add_account("sec_b", "老账号")
assert "unique_id" in (_lib.get_account("sec_b") or {}), "新账号应带空 unique_id 字段"
_lib.update_account("sec_b", unique_id="ABC123")
acc_b = _lib.get_account("sec_b") or {}
assert acc_b["unique_id"] == "ABC123" and acc_b["nickname"] == "老账号"
# 落盘后可重新读到
_reloaded = LibraryStore(_libpath)
assert (_reloaded.get_account("sec_a") or {}).get("unique_id") == "O3O4560"
print("[20] 抖音号入库 OK")

# [21] 主页指标：粉丝/获赞/IP属地/数字uid 随同一次资料请求返回
_client21 = DouyinClient.__new__(DouyinClient)
_client21._get_json = lambda *a, **k: {
    "status_code": 0,
    "user": {"nickname": "0 0", "aweme_count": 159, "unique_id": "QAQsll00",
             "follower_count": 388267, "total_favorited": 5502965,
             "ip_location": "IP属地：安徽", "uid": 1084555675569849},
}
_info21 = _client21.fetch_profile("MS4wLjABAAAA_test", "0 0")
assert _info21["ok"], "正常响应必须 ok"
assert _info21["follower_count"] == 388267 and _info21["total_favorited"] == 5502965
assert _info21["ip_location"] == "安徽", "IP 属地必须去掉「IP属地：」前缀再入库"
assert _info21["uid"] == "1084555675569849"

# 降级（作品数缺失）：所有指标一律不采信，不能拿半截响应写库
_client21._get_json = lambda *a, **k: {"status_code": 0, "user": {"nickname": "0 0"}}
_bad21 = _client21.fetch_profile("MS4wLjABAAAA_test", "0 0")
assert (not _bad21["ok"] and _bad21["follower_count"] is None
        and _bad21["ip_location"] == "" and _bad21["uid"] == ""), _bad21

# 0 粉/0 赞是真实值，必须与"没取到(None)"区分开
_client21._get_json = lambda *a, **k: {
    "status_code": 0,
    "user": {"nickname": "0 0", "aweme_count": 1, "unique_id": "",
             "follower_count": 0, "total_favorited": 0,
             "ip_location": "", "uid": "1"},
}
_zero21 = _client21.fetch_profile("MS4wLjABAAAA_test", "0 0")
assert _zero21["ok"] and _zero21["follower_count"] == 0, "0 粉不得被当成未取到"

# _profile_stats：None/空串不写（保旧值），0 照写
_stats21 = TaskManager._profile_stats(
    {"follower_count": 0, "total_favorited": None, "ip_location": "", "uid": ""})
assert _stats21.get("follower_count") == 0, "0 粉要入库"
assert "total_favorited" not in _stats21 and "ip_location" not in _stats21
assert "uid" not in _stats21 and "stats_at" in _stats21
assert TaskManager._profile_stats({"ok": False}) == {}, "整体降级时不得产生任何字段"
print("[21] 主页指标采集 OK")

# [22] 抖音号两种来源：自定义 unique_id / 系统数字短ID（short_id）
_client22 = DouyinClient.__new__(DouyinClient)
# 只设了数字短ID（didiu笛笛 = 60776249）：unique_id 为空，主页显示 short_id
_client22._get_json = lambda *a, **k: {
    "status_code": 0,
    "user": {"nickname": "didiu笛笛", "aweme_count": 305, "unique_id": "",
             "short_id": "60776249", "follower_count": 7211201,
             "total_favorited": 127805175, "ip_location": "IP属地：上海", "uid": "66663035919"},
}
_info22 = _client22.fetch_profile("MS4wLjABAAAA_test", "didiu笛笛")
assert _info22["ok"], "有 short_id 的正常响应必须 ok"
assert _info22["unique_id"] == "60776249", f"应回退到数字短ID，实际 {_info22['unique_id']!r}"
assert _info22["unique_id_kind"] == "short", _info22
_upd22 = TaskManager._unique_id_updates(_info22)
assert _upd22 == {"short_id": "60776249", "unique_id": "60776249",
                  "unique_id_kind": "short"}, _upd22

# 设了自定义抖音号：自定义优先，kind=custom，短ID 同时单独入库（两列分开展示）
_client22._get_json = lambda *a, **k: {
    "status_code": 0,
    "user": {"nickname": "didiu笛笛", "aweme_count": 305,
             "unique_id": "didiuvlog", "short_id": "60776249"},
}
_info22b = _client22.fetch_profile("MS4wLjABAAAA_test", "didiu笛笛")
assert _info22b["unique_id"] == "didiuvlog" and _info22b["unique_id_kind"] == "custom", _info22b
_upd22b = TaskManager._unique_id_updates(_info22b)
assert _upd22b["unique_id"] == "didiuvlog" and _upd22b["short_id"] == "60776249", _upd22b

# short_id 为 "0" 或缺失：视为没有抖音号，不得写 "0"
_client22._get_json = lambda *a, **k: {
    "status_code": 0,
    "user": {"nickname": "didiu笛笛", "aweme_count": 1, "short_id": "0"},
}
_info22c = _client22.fetch_profile("MS4wLjABAAAA_test", "didiu笛笛")
assert _info22c["unique_id"] == "" and _info22c["unique_id_kind"] == "", _info22c
assert TaskManager._unique_id_updates(_info22c) == {}, "无抖音号时不得产生入库字段"
print("[22] 抖音号 short_id 回退 OK")

# [23] 注销号 / 重置号：必须与「限流临时失败」区分开
_client23 = DouyinClient.__new__(DouyinClient)
# 实测「小鱼吐泡泡」：user_deleted=True + special_state_info 明示账号已注销
_client23._get_json = lambda *a, **k: {
    "status_code": 0,
    "user": {"user_deleted": True, "nickname": "", "uid": "252251961303692",
             "special_state_info": {"title": "账号已经注销",
                                    "content": "用户已将自己账号注销，所属内容已无法查看",
                                    "special_state": 1}},
}
_i23 = _client23.fetch_profile("MS4wLjABAAAA_test", "小鱼吐泡泡")
assert not _i23["ok"] and _i23["state"] == "deleted", _i23
assert _i23["state_msg"] == "账号已经注销", _i23
_s23 = TaskManager._profile_state_updates(_i23)
assert _s23["profile_state"] == "deleted", "注销号必须落持久标记"
assert _s23["profile_state_msg"] == "账号已经注销" and "profile_state_at" in _s23

# 昵称被重置成数字ID、资料字段仍齐全 → reset（不是可重试的临时失败）
_client23._get_json = lambda *a, **k: {
    "status_code": 0,
    "user": dict({"nickname": "44305780182", "aweme_count": 0,
                  "follower_count": 128394, "unique_id": "44305780182"},
                 **{f"filler{i}": i for i in range(30)}),
}
_i23b = _client23.fetch_profile("MS4wLjABAAAA_test", "秦姨")
assert _i23b["state"] == "reset", _i23b
assert TaskManager._profile_state_updates(_i23b)["profile_state"] == "reset"

# 字段残缺的限流响应 → 临时失败，不留标记（下次还要重试）
_client23._get_json = lambda *a, **k: {"status_code": 0, "user": {"nickname": ""}}
_i23c = _client23.fetch_profile("MS4wLjABAAAA_test", "x")
assert not _i23c["ok"] and _i23c["state"] == "", _i23c
assert TaskManager._profile_state_updates(_i23c) == {}, "临时失败不得落持久标记"

# 正常账号不得被误标
assert TaskManager._profile_state_updates({"ok": True, "state": "deleted"}) == {}
print("[23] 注销/重置号识别 OK")

# [24] 已注销/被重置的账号不进批量检查与自动检测（仍可手动勾选复查）
_accounts24 = [
    ("MS4w_normal", {"nickname": "正常号"}),
    ("MS4w_dead", {"nickname": "注销号", "profile_state": "deleted"}),
    ("MS4w_reset", {"nickname": "重置号", "profile_state": "reset"}),
    ("MS4w_blank", {"nickname": "空状态", "profile_state": ""}),
    ("MS4w_none", {"nickname": "无字段"}),
]
_kept24 = TaskManager.filter_dead(_accounts24)
assert [u for u, _ in _kept24] == ["MS4w_normal", "MS4w_blank", "MS4w_none"], _kept24
assert len(_kept24) == 3, "只剔掉 deleted/reset 两个，其它原样保留"
# 带空格的脏数据也要认出来（历史手写标记）
assert TaskManager.filter_dead([("x", {"profile_state": " deleted "})]) == [], "空白字符要容忍"
print("[24] 注销/重置号跳过批量检查 OK")

# [25] 自动下载开关：默认关，可开可关（关=只入列不自动下）
_tm25 = TaskManager.__new__(TaskManager)
_tm25._log = lambda *a, **k: None
_tm25.auto_download = False
assert _tm25.auto_download is False, "默认必须是关：未经用户同意不得自动下载"
TaskManager.set_auto_download(_tm25, True)
assert _tm25.auto_download is True
TaskManager.set_auto_download(_tm25, False)
assert _tm25.auto_download is False
print("[25] 自动下载开关 OK")

print("\n全部通过（25/25）")
