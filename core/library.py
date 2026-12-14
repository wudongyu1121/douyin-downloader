# -*- coding: utf-8 -*-
"""视频库与账号库：library.json 读写、账号收藏管理、增量下载记录。"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

from .config import CONFIG_DIR

logger = logging.getLogger(__name__)

LIBRARY_FILE = CONFIG_DIR / "library.json"

# non_videos 标记的三种用途，决定视频库怎么处理这一条：
#   image        —— 图文/确认无视频直链：永久隐藏，不占计数
#   user_deleted —— 用户主动「删除文件+记录」：永久隐藏
#   private      —— 平台返回 filter_detail（私密/仅自己可见/已删除）：
#                   留在视频库灰显标注「私密不可下」，网端恢复后自动回到「未下载」
REASON_USER_DELETED = "user_deleted"
REASON_PRIVATE = "deleted_or_private"


class LibraryStore:
    """账号库 + 已下载记录持久化。

    library.json 结构:
    {
      "accounts": {
        "<sec_uid>": {
          "nickname": "...", "added_at": 0, "last_check_at": 0,
          "last_count": 0, "new_videos": [{"aweme_id","title","create_time"}]
        }
      },
      "downloaded": {
        "<aweme_id>": {"path","size","ts","title","author","group"}
      }
    }
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or LIBRARY_FILE
        self._lock = threading.RLock()
        self._data: dict = {"accounts": {}, "downloaded": {}, "author_aliases": {}, "non_videos": {}}
        # 本地文件存在性缓存：慢盘上逐条 Path.exists()/stat() 每条 1ms 量级，
        # 视频库上千行就要几十秒。prefetch_file_states() 按目录一次性 scandir，
        # 之后 file_state() 直接查表。None 表示未预热，走原始 stat 路径。
        self._fs_cache: dict[str, int] | None = None
        self._fs_dirs: set[str] = set()
        self.load()

    # ---------- 基础读写 ----------

    def load(self) -> None:
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self._data = {
                    "accounts": raw.get("accounts") or {},
                    "downloaded": raw.get("downloaded") or {},
                    # 路径作者目录 -> sec_uid 的归属映射：下载时记录的作者名可能与
                    # 账号库昵称不同（改名/带后缀），没有它这些历史视频无法归账号。
                    "author_aliases": raw.get("author_aliases") or {},
                    # 已判定为静态照片+音频（图文）的作品：持久标记，视频库直接隐藏。
                    # 只记元数据，不删下载记录、不动本地文件。
                    "non_videos": raw.get("non_videos") or {},
                }
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 library.json 失败: %s", exc)
            self._data = {"accounts": {}, "downloaded": {}, "author_aliases": {}, "non_videos": {}}
        self._merge_single_video_local_accounts()

    @staticmethod
    def _is_global_single_video_path(path: str) -> bool:
        """是否位于 U:\\douyin\\单视频\\单视频\\ 这类全局单视频目录。

        作者目录下的单视频子目录（U:\\douyin\\作者\\单视频\\）不算，
        那仍属于该作者，不能被归并。
        """
        parts = [p for p in Path(path or "").parts if p]
        return len(parts) >= 3 and parts[-3] == "单视频" and parts[-2] == "单视频"

    def _merge_single_video_local_accounts(self) -> None:
        """把误按作者名补建的单视频本地账号归并到「单视频（本地）」。

        历史迁移把 U:\\douyin\\单视频\\单视频\\ 下的视频按作者名补建了 local:账号，
        同一批视频同时挂在作者本地账号和「单视频（本地）」下。账号库只保留后者。
        """
        accounts = self._data.setdefault("accounts", {})
        aliases = self._data.setdefault("author_aliases", {})
        downloaded = self._data.get("downloaded") or {}
        target = "local:单视频"
        removed: list[str] = []

        for uid, acc in list(accounts.items()):
            if uid == target or not (uid.startswith("local:") or acc.get("local_only")):
                continue
            nickname = acc.get("nickname") or ""
            related = []
            for _aid, rec in downloaded.items():
                if not isinstance(rec, dict):
                    continue
                author = rec.get("author") or ""
                group = rec.get("group") or ""
                pauthor = self.path_author(rec.get("path", ""))
                if (
                    (nickname and (author == nickname or group == nickname))
                    or aliases.get(author) == uid
                    or aliases.get(group) == uid
                    or (pauthor and aliases.get(pauthor) == uid)
                ):
                    related.append(rec)
            if not related:
                continue
            if not all(self._is_global_single_video_path(rec.get("path", "")) for rec in related):
                continue
            del accounts[uid]
            for key, value in list(aliases.items()):
                if value == uid:
                    del aliases[key]
            removed.append(uid)

        if not removed:
            return
        if target not in accounts:
            accounts[target] = {
                "nickname": "单视频（本地）",
                "added_at": time.time(),
                "last_check_at": 0,
                "last_count": 0,
                "new_videos": [],
            }
        aliases.setdefault("单视频", target)
        target_acc = accounts[target]
        nickname = target_acc.get("nickname") or ""
        count = 0
        for rec in downloaded.values():
            if not isinstance(rec, dict):
                continue
            author = rec.get("author") or ""
            group = rec.get("group") or ""
            pauthor = self.path_author(rec.get("path", ""))
            if (
                (nickname and (author == nickname or group == nickname))
                or aliases.get(author) == target
                or aliases.get(group) == target
                or (pauthor and aliases.get(pauthor) == target)
            ):
                count += 1
        target_acc["last_count"] = count
        self.save()
        logger.info("已将 %d 个误建的单视频本地账号归并到 %s（%d 条视频）",
                    len(removed), target, count)

    def author_to_sec_uid(self, author: str) -> str | None:
        """按下载记录里的作者名/路径作者目录查归属 sec_uid。"""
        if not author:
            return None
        with self._lock:
            return self._data.get("author_aliases", {}).get(author)

    @staticmethod
    def path_author(path: str) -> str:
        """从下载记录路径提取作者目录名。

        兼容两种落盘结构（2026-12-11 起主页作品改为扁平存放）：
          旧：U:\\douyin\\作者名\\主页作品\\标题.mp4  -> parts[-3]
          新：U:\\douyin\\作者名\\标题.mp4          -> parts[-2]
        合集/单视频仍带一层子目录，按旧规则取 parts[-3]。
        """
        parts = Path(path or "").parts
        if len(parts) >= 3 and parts[-2] in ("主页作品", "合集", "单视频"):
            return parts[-3]
        if len(parts) >= 2:
            return parts[-2]
        return ""

    def downloaded_for_account(self, sec_uid: str) -> list[tuple[str, dict]]:
        """归属该账号的下载记录：昵称直连 + 作者名/路径作者目录别名映射。

        历史下载时记的 author 可能是旧昵称（如"夏宁"→"香草香🎤"），
        author_aliases 保存了迁移时按 seen_video_ids 交集确认的映射。

        昵称撞名（多个 sec_uid 当前同名）时，昵称/分组相等不再算数——否则同一条
        记录会同时归到两个账号。此时改用**记录所在作者目录名**精确归属，目录名
        是每个账号唯一的（如「置顶👀私密内容（琪宝）」）。
        """
        acc = self.get_account(sec_uid) or {}
        nickname = acc.get("nickname") or ""
        dir_name = (acc.get("dir_name") or "").strip()
        with self._lock:
            aliases = dict(self._data.get("author_aliases") or {})
            ambiguous = bool(nickname) and sum(
                1 for a in self._data["accounts"].values()
                if (a.get("nickname") or "") == nickname) > 1
            result = []
            for aid, rec in self._data["downloaded"].items():
                author = rec.get("author") or ""
                group = rec.get("group") or ""
                pauthor = self.path_author(rec.get("path", ""))
                strong = (aliases.get(author) == sec_uid or
                          aliases.get(group) == sec_uid or
                          (pauthor and aliases.get(pauthor) == sec_uid))
                loose = bool(nickname) and (author == nickname or group == nickname)
                if ambiguous and not strong:
                    # 撞名：只认「落在本账号目录里」的记录
                    loose = loose and bool(dir_name) and pauthor == dir_name
                if strong or loose:
                    result.append((aid, rec))
            return result

    def ownership_index(self) -> dict[str, list[str]]:
        """sec_uid -> [aweme_id, ...]，一次扫全表建索引（口径与逐条查询完全一致）。

        为什么需要：`downloaded_for_account` 每次都要遍历全部下载记录（3.5 万条）
        再逐条比对昵称/别名，账号库刷新时 200 多个账号各调一次 → 700 万次比较，
        实测让启动卡 20~30 秒。这里改为 O(记录数) 建一次索引，调用方按 uid 取列表。

        归属规则与 `downloaded_for_account` 严格对应：
        - strong：author / group / 路径作者目录名命中 author_aliases → 直接归属；
        - loose：记录的 author/group 等于某账号昵称 → 归属；
        - 昵称撞名（多个账号同名）时 loose 不算数，必须记录落在本账号的 dir_name 目录里。
        一条记录可同时归到多个账号（strong 指向 A、loose 指向 B），与原实现一致。
        """
        with self._lock:
            accounts = self._data["accounts"]
            downloaded = self._data["downloaded"]
            aliases = self._data.get("author_aliases") or {}

            nick_to_uids: dict[str, list[str]] = {}
            dir_of: dict[str, str] = {}
            for uid, acc in accounts.items():
                nick = acc.get("nickname") or ""
                if nick:
                    nick_to_uids.setdefault(nick, []).append(uid)
                d = (acc.get("dir_name") or "").strip()
                if d:
                    dir_of[uid] = d

            index: dict[str, list[str]] = {}
            for aid, rec in downloaded.items():
                author = rec.get("author") or ""
                group = rec.get("group") or ""
                pauthor = self.path_author(rec.get("path", ""))
                owners: set[str] = set()
                # strong：别名直接指向某账号
                for key in (author, group, pauthor):
                    if not key:
                        continue
                    uid = aliases.get(key)
                    if uid and uid in accounts:
                        owners.add(uid)
                # loose：昵称/分组同名；撞名时要求落在自己的目录
                for key in (author, group):
                    uids = nick_to_uids.get(key) if key else None
                    if not uids:
                        continue
                    if len(uids) == 1:
                        owners.add(uids[0])
                    elif pauthor:
                        owners.update(uid for uid in uids
                                      if dir_of.get(uid) == pauthor)
                for uid in owners:
                    index.setdefault(uid, []).append(aid)
            return index

    def local_counts(self) -> dict[str, int]:
        """每个账号的本地作品数（批量版，供账号库一次性刷新/排序）。"""
        return {uid: len(ids) for uid, ids in self.ownership_index().items()}

    def stale_videos_for_account(self, sec_uid: str) -> list[tuple[str, dict]]:
        """该账号「网端已确认失效」的逐条证据：[(aweme_id, 记录), ...]。

        这些条目大多是"曾在主页出现过、还没来得及下载就消失"的作品：
        下一次「检查账号」重建 new_videos 时会被挤掉，下载记录里也没有，
        视频库若只按 new_videos + 下载记录建行，它们就永远显示不出来——
        而账号库把它们的数量算进了「网端失效」，两边对不上（用户反馈）。
        """
        uid = str(sec_uid or "")
        if not uid:
            return []
        with self._lock:
            acc = (self._data.get("accounts") or {}).get(uid) or {}
            out: list[tuple[str, dict]] = []
            for v in acc.get("stale_videos") or []:
                # 正常是 {aweme_id, title, ...}；旧数据里可能只是 ID 字符串
                if isinstance(v, dict):
                    aid = str(v.get("aweme_id") or "")
                    rec = dict(v)
                else:
                    aid = str(v or "")
                    rec = {}
                if aid:
                    out.append((aid, rec))
            return out

    def drop_stale_videos(self, sec_uid: str, aweme_ids: set[str]) -> int:
        """撤销逐条失效证据（网端重新出现该作品时自愈），返回清除条数。"""
        uid = str(sec_uid or "")
        ids = {str(a) for a in (aweme_ids or set()) if a}
        if not uid or not ids:
            return 0
        with self._lock:
            acc = (self._data.get("accounts") or {}).get(uid)
            if not acc:
                return 0
            old = acc.get("stale_videos") or []
            keep = [
                v for v in old
                if (str(v.get("aweme_id") or "") if isinstance(v, dict) else str(v or ""))
                not in ids
            ]
            if len(keep) == len(old):
                return 0
            acc["stale_videos"] = keep
            self.save()
            return len(old) - len(keep)

    def save(self) -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入 library.json 失败: %s", exc)

    # ---------- 图文/无直链作品：持久标记 ----------

    def get_non_video_mark(self, aweme_id: str) -> dict | None:
        """读取图文/无视频直链的持久标记；老库无标记返回 None。"""
        aid = str(aweme_id or "")
        if not aid:
            return None
        with self._lock:
            mark = (self._data.get("non_videos") or {}).get(aid)
            return dict(mark) if isinstance(mark, dict) else None

    def is_non_video_marked(self, aweme_id: str) -> bool:
        return self.get_non_video_mark(aweme_id) is not None

    def mark_kind(self, aweme_id: str) -> str:
        """标记类型：'' 无标记 / 'image' 图文无直链 / 'user_deleted' 用户删除 / 'private' 私密。

        私密单独一类：它不该被永久隐藏——作品可能重新公开，隐藏了就再也看不见、
        也就永远无法恢复。视频库对 private 保留行并灰显，其余两类直接隐藏。
        """
        mark = self.get_non_video_mark(aweme_id)
        if not mark:
            return ""
        reason = str(mark.get("reason") or "")
        if reason == REASON_PRIVATE:
            return "private"
        if reason == REASON_USER_DELETED:
            return "user_deleted"
        return "image"

    def is_private_mark(self, aweme_id: str) -> bool:
        """是否为「私密/已删除」标记（视频库保留灰显，可恢复）。"""
        return self.mark_kind(aweme_id) == "private"

    def is_hidden_mark(self, aweme_id: str) -> bool:
        """是否应直接从视频库隐藏（图文、用户删除）。私密不隐藏。"""
        return self.mark_kind(aweme_id) in ("image", "user_deleted")

    def private_marks_for_account(self, sec_uid: str) -> list[tuple[str, dict]]:
        """该账号被标记为私密/已删除的作品（视频库要保留显示为灰行）。

        new_videos 里已剔除这些条目、它们又没有下载记录，若不从标记反查，
        视频库里就只剩一片空白，用户根本不知道作品还在、只是暂时不可下。
        """
        uid = str(sec_uid or "")
        if not uid:
            return []
        out: list[tuple[str, dict]] = []
        with self._lock:
            for aid, mark in (self._data.get("non_videos") or {}).items():
                if not isinstance(mark, dict):
                    continue
                if str(mark.get("reason") or "") != REASON_PRIVATE:
                    continue
                if str(mark.get("sec_uid") or "") != uid:
                    continue
                out.append((aid, dict(mark)))
        return out

    def clear_private_mark(self, aweme_id: str) -> bool:
        """撤销「私密/已删除」标记（网端恢复可见时调用）；返回是否真的清除。

        只清 private，不动图文/用户删除标记——后者是用户明确意图，不该被网端覆盖。
        """
        aid = str(aweme_id or "")
        if not aid:
            return False
        with self._lock:
            marks = self._data.get("non_videos") or {}
            mark = marks.get(aid)
            if not isinstance(mark, dict):
                return False
            if str(mark.get("reason") or "") != REASON_PRIVATE:
                return False
            marks.pop(aid, None)
            self.save()
            return True

    def add_new_video(self, sec_uid: str, aweme_id: str, title: str = "",
                      create_time: int = 0) -> bool:
        """把作品补回账号的新作品列表（私密恢复后重新计入「新作品」）。"""
        aid = str(aweme_id or "")
        uid = str(sec_uid or "")
        if not aid or not uid:
            return False
        with self._lock:
            acc = (self._data.get("accounts") or {}).get(uid)
            if not acc:
                return False
            old = acc.get("new_videos") or []
            if any(str(v.get("aweme_id", "")) == aid for v in old):
                return False
            old.append({
                "aweme_id": aid,
                "title": str(title or ""),
                "create_time": int(create_time or 0),
            })
            acc["new_videos"] = old
            self.save()
            return True

    def mark_non_video(self, aweme_id: str, sec_uid: str = "", title: str = "",
                       is_image_post: bool = True, url_checked: bool = True,
                       reason: str = "", create_time: int = 0) -> bool:
        """持久标记「静态照片+音频 / 确认无视频直链 / 私密不可观看」作品。

        标记后加入列表直接跳过、不计入新作品；下载记录与本地文件一概不动。
        图文与用户删除在视频库里直接隐藏；私密（reason=deleted_or_private）
        保留灰显，网端恢复后由 clear_private_mark 撤销。
        返回是否本次新增标记（已标记过返回 False，不重复写盘）。
        """
        aid = str(aweme_id or "")
        if not aid:
            return False
        with self._lock:
            marks = self._data.setdefault("non_videos", {})
            uid = str(sec_uid or "")
            # 先同步新作品计数：即使此前已标记（历史残留），也要把残留条目清掉。
            pruned = False
            if uid:
                acc = (self._data.get("accounts") or {}).get(uid)
                if acc:
                    old = acc.get("new_videos") or []
                    kept = [v for v in old if str(v.get("aweme_id", "")) != aid]
                    if len(kept) != len(old):
                        acc["new_videos"] = kept
                        pruned = True
            if aid in marks:
                # 已有标记只补发布时间，绝不覆盖原 reason（避免把用户删除改成私密）。
                if create_time and not marks[aid].get("create_time"):
                    marks[aid]["create_time"] = int(create_time)
                    self.save()
                elif pruned:
                    self.save()
                return False
            marks[aid] = {
                "sec_uid": uid,
                "title": str(title or "")[:120],
                "is_image_post": bool(is_image_post),
                "url_checked": bool(url_checked),
                "reason": str(reason or ""),
                "create_time": int(create_time or 0),
                "marked_at": time.time(),
            }
            self.save()
            return True

    def remove_new_video(self, sec_uid: str, aweme_id: str) -> bool:
        """从账号的新作品列表剔除某条；返回是否真的删掉。不改变作品总数统计。"""
        aid = str(aweme_id or "")
        if not aid:
            return False
        with self._lock:
            acc = self._data.get("accounts", {}).get(sec_uid)
            if not acc:
                return False
            old = acc.get("new_videos") or []
            kept = [v for v in old if str(v.get("aweme_id", "")) != aid]
            if len(kept) == len(old):
                return False
            acc["new_videos"] = kept
            self.save()
            return True

    def prune_downloaded_new_videos(self) -> int:
        """清理 new_videos 中「已有下载记录」的条目，返回清理条数。

        新作品计数只应统计真正没下过的作品。下载成功后若回调丢失（停止/崩溃/
        文件已存在走补登记而未产生 SUCCESS 事件），new_videos 会残留已下载条目，
        账号库就一直显示「新作品 N」而视频库里看不到新视频。此方法只看本地记录，
        不发请求，任何时刻调用都安全。
        """
        removed = 0
        with self._lock:
            downloaded = self._data.get("downloaded") or {}
            for _uid, acc in (self._data.get("accounts") or {}).items():
                old = acc.get("new_videos") or []
                kept = [v for v in old if str(v.get("aweme_id", "")) not in downloaded]
                removed += len(old) - len(kept)
                if len(kept) != len(old):
                    acc["new_videos"] = kept
            if removed:
                self.save()
        return removed

    def prune_marked_new_videos(self) -> int:
        """清理历史 new_videos 中已被标记为图文/失效的条目，返回清理条数。"""
        marked = self._data.get("non_videos") or {}
        if not marked:
            return 0
        removed = 0
        with self._lock:
            for _uid, acc in (self._data.get("accounts") or {}).items():
                old = acc.get("new_videos") or []
                kept = [v for v in old if str(v.get("aweme_id", "")) not in marked]
                removed += len(old) - len(kept)
                if len(kept) != len(old):
                    acc["new_videos"] = kept
            if removed:
                self.save()
        return removed

    # ---------- 账号库 ----------

    def add_account(self, sec_uid: str, nickname: str = "", unique_id: str = "") -> bool:
        """收藏账号；返回是否新增（已存在返回 False）。

        ``unique_id`` 是抖音号（如 O3O4560）。它可被账号主人修改、旧号释放后
        可被抢注，所以只能当二级索引/展示字段，不能替代 sec_uid 当主键。
        """
        with self._lock:
            if sec_uid in self._data["accounts"]:
                return False
            self._data["accounts"][sec_uid] = {
                "nickname": nickname or f"用户_{sec_uid[-8:]}",
                "unique_id": (unique_id or "").strip(),
                "added_at": time.time(),
                "last_check_at": 0,
                "last_count": 0,
                "new_videos": [],
            }
            self.save()
            return True

    def remove_account(self, sec_uid: str) -> bool:
        with self._lock:
            if sec_uid in self._data["accounts"]:
                del self._data["accounts"][sec_uid]
                self.save()
                return True
            return False

    def get_account(self, sec_uid: str) -> dict | None:
        with self._lock:
            acc = self._data["accounts"].get(sec_uid)
            return dict(acc) if acc else None

    def all_accounts(self) -> list[tuple[str, dict]]:
        with self._lock:
            return [(uid, dict(acc)) for uid, acc in self._data["accounts"].items()]

    def update_account(self, sec_uid: str, **fields) -> None:
        with self._lock:
            acc = self._data["accounts"].get(sec_uid)
            if not acc:
                return
            acc.update(fields)
            self.save()

    # ---------- 磁盘目录名：绑定 sec_uid，不跟昵称漂移 ----------

    def dir_name_of(self, sec_uid: str) -> str:
        """账号的磁盘目录名：优先固定的 dir_name，未初始化时回落昵称。

        目录跟着身份走，不跟着昵称走：改名只改显示名，否则同一个号会因为改名
        在硬盘上分裂成多个文件夹；两个号昵称撞车时也会把文件混进同一个目录。
        """
        with self._lock:
            acc = self._data["accounts"].get(sec_uid)
            if not acc:
                return ""
            return acc.get("dir_name") or acc.get("nickname") or f"用户_{sec_uid[:8]}"

    def _dir_name_taken_locked(self, cand: str, exclude: str) -> bool:
        """该目录名是否已被别的账号的 dir_name 占用。

        只比 dir_name，不比昵称：昵称撞车是常态（两个号改同名），此时应当让
        先绑定的一方拿到干净的名字、后来的自动加后缀；若把别人的昵称也算占用，
        两个号会同时被判撞车、都加后缀（X(2) / X(3)），反而更难认。
        昵称相同但尚未绑定的账号，轮到它绑定时自然会看到 dir_name 已被占。
        """
        key = (cand or "").strip().casefold()
        if not key:
            return True
        for uid, acc in self._data["accounts"].items():
            if uid == exclude:
                continue
            if (acc.get("dir_name") or "").strip().casefold() == key:
                return True
        return False

    def next_free_dir_name(self, base: str, exclude: str) -> str:
        """为 base 找一个没被别的账号占用的目录名，撞名则追加 (2)(3)…"""
        base = (base or "").strip() or "未命名"
        with self._lock:
            cand = base
            i = 2
            while self._dir_name_taken_locked(cand, exclude):
                cand = f"{base}({i})"
                i += 1
                if i > 999:
                    cand = f"{base}({exclude[:6]})"
                    break
            return cand

    def ensure_dir_name(self, sec_uid: str) -> str:
        """确保账号有固定的目录名（首次下载时定下来，之后永不变）。"""
        with self._lock:
            acc = self._data["accounts"].get(sec_uid)
            if not acc:
                return ""
            if acc.get("dir_name"):
                return acc["dir_name"]
            base = (acc.get("nickname") or f"用户_{sec_uid[:8]}").strip()
            cand = base
            i = 2
            while self._dir_name_taken_locked(cand, sec_uid):
                cand = f"{base}({i})"
                i += 1
                if i > 999:
                    cand = f"{base}({sec_uid[:6]})"
                    break
            acc["dir_name"] = cand
            self.save()
            logger.info("账号 %s 绑定磁盘目录名：%s", sec_uid[:12], cand)
            return cand

    def set_dir_name(self, sec_uid: str, name: str) -> bool:
        """显式指定账号目录名（用于历史遗留目录的归位）。"""
        name = (name or "").strip()
        if not name:
            return False
        with self._lock:
            acc = self._data["accounts"].get(sec_uid)
            if not acc:
                return False
            acc["dir_name"] = name
            self.save()
            return True

    def nickname_counts(self) -> dict:
        """当前各昵称出现的次数（用于识别"两个号同一个昵称"）。"""
        with self._lock:
            counts: dict = {}
            for acc in self._data["accounts"].values():
                nick = (acc.get("nickname") or "").strip()
                if nick:
                    counts[nick] = counts.get(nick, 0) + 1
            return counts

    def display_name(self, sec_uid: str, counts: dict | None = None) -> str:
        """账号在界面上的显示名。规则只有一条：**只有昵称撞名才加括号**。

        - 昵称唯一（含改名后新名字不重复）→ 直接显示当前昵称，**任何情况下都不加
          括号、不出现旧名**；改名了就用新名。
        - 昵称撞名（不同 sec_uid 现在同名）→ 追加目录名区分，如
          「置顶👀私密内容（琪宝）」，两个号在界面上才分得开。
        - 撞名但目录名尚未绑定（还没下载过，dir_name 为空或等于昵称）→ 用 sec_uid
          尾号兜底「昵称（#3f9a2c）」，避免显示成「昵称（昵称）」这种废话。

        纯显示层，不改库里的 nickname；视频库归属、下载记录、路径匹配一律仍用
        真实昵称。
        """
        with self._lock:
            acc = self._data["accounts"].get(sec_uid)
            if not acc:
                return ""
            nick = (acc.get("nickname") or "").strip() or f"用户_{sec_uid[-8:]}"
            if counts is None:
                counts = {}
                for a in self._data["accounts"].values():
                    n = (a.get("nickname") or "").strip()
                    if n:
                        counts[n] = counts.get(n, 0) + 1
            if counts.get(nick, 0) <= 1:
                return nick                      # 唯一昵称（含改名后）：只用新名
            tag = (acc.get("dir_name") or "").strip()
            if tag.startswith(nick + "（") and tag.endswith("）"):
                return tag                       # 目录名已是完整显示名，直接用
            if not tag or tag == nick:
                tag = f"#{sec_uid[-6:]}"         # 目录未绑定：用 sec_uid 尾号兜底
            return f"{nick}（{tag}）"

    @staticmethod
    def _under_prefix(path: str, prefix: str) -> bool:
        """path 是否落在 prefix 目录内（Windows 下大小写不敏感）。"""
        if not path or not prefix:
            return False
        p = os.path.normcase(os.path.normpath(path))
        d = os.path.normcase(os.path.normpath(prefix))
        return p == d or p.startswith(d + os.sep)

    def _rewrite_path_prefix_locked(self, old_prefix: str, new_prefix: str) -> int:
        """把 downloaded[*].path 里的 old_prefix 换成 new_prefix（调用方持锁，不落盘）。"""
        old_abs = os.path.normpath(old_prefix or "")
        new_abs = os.path.normpath(new_prefix or "")
        if not old_abs or not new_abs:
            return 0
        if os.path.normcase(old_abs) == os.path.normcase(new_abs):
            return 0
        changed = 0
        for rec in self._data["downloaded"].values():
            p = rec.get("path") or ""
            if not self._under_prefix(p, old_abs):
                continue
            rel = os.path.relpath(os.path.normpath(p), old_abs)
            rec["path"] = os.path.normpath(os.path.join(new_abs, rel))
            changed += 1
        return changed

    def rewrite_path_prefix(self, old_prefix: str, new_prefix: str) -> int:
        """账号目录搬迁后，把历史下载记录的绝对路径前缀整体换掉。

        不重写的话，目录一改名，downloaded 里几百条 path 全部指向不存在的
        文件，视频库会成片报「文件缺失」。
        """
        with self._lock:
            changed = self._rewrite_path_prefix_locked(old_prefix, new_prefix)
            if changed:
                self.save()
                logger.info("路径前缀 %s -> %s：重写 %d 条下载记录",
                            old_prefix, new_prefix, changed)
            return changed

    def rename_account(self, sec_uid: str, new_nickname: str,
                       old_dir: str | None = None,
                       new_dir: str | None = None,
                       dir_name: str | None = None) -> bool:
        """网端改名后，把该账号所有指向旧昵称的地方统一改为新昵称。

        改名的账号其历史下载记录 author/group 记的是旧名，若只改 accounts.nickname，
        "昵称直连"归属会失效、历史视频在视频库消失。这里一次事务内同步：
          1. accounts[sec_uid].nickname
          2. downloaded[*].author / group（值等于旧名的）
          3. downloaded[*].path 的前缀（当账号目录已随改名搬迁成功时传入）
          4. author_aliases[旧名] = sec_uid（兜底：万一条目用了别名变体仍可归属）
          5. accounts[sec_uid].dir_name（目录名绑定身份：默认目录跟昵称走的账号
             跟着换名，已固定下来的目录（如撞名后缀、历史遗留名）保持不变）
        返回是否真的发生了改名。
        """
        new_nickname = (new_nickname or "").strip()
        if not new_nickname:
            return False
        with self._lock:
            acc = self._data["accounts"].get(sec_uid)
            if not acc:
                return False
            old_nickname = acc.get("nickname") or ""
            if old_nickname == new_nickname:
                return False

            acc["nickname"] = new_nickname
            # 目录名：调用方已算好就直接用；否则只有"目录原本就等于旧昵称"
            # 的账号才跟着改名，固定下来的自定义目录名一律不动。
            if dir_name:
                acc["dir_name"] = dir_name
            elif acc.get("dir_name") in (None, "", old_nickname):
                acc["dir_name"] = new_nickname
            changed = 0
            for rec in self._data["downloaded"].values():
                if rec.get("author") == old_nickname:
                    rec["author"] = new_nickname
                    changed += 1
                if rec.get("group") == old_nickname:
                    rec["group"] = new_nickname
                    changed += 1

            # 目录已成功搬迁时才重写路径前缀：搬失败（文件被占用）时 path 仍指向
            # 旧目录里的真实文件，保持原样才打得开，等下次重试搬完再改。
            repathed = 0
            if old_dir and new_dir:
                repathed = self._rewrite_path_prefix_locked(old_dir, new_dir)

            # 旧名保留为别名，指向本账号：即使有个别记录仍用旧名（如路径作者目录
            # 与昵称不同），仍能通过别名归属，不会因改名脱钩。
            aliases = self._data.setdefault("author_aliases", {})
            if old_nickname:
                aliases[old_nickname] = sec_uid

            self.save()
            logger.info(
                "账号改名 %s -> %s：同步 %d 处下载记录字段、%d 条路径，旧名已保留为别名",
                old_nickname, new_nickname, changed, repathed,
            )
            return True

    def account_count(self) -> int:
        with self._lock:
            return len(self._data["accounts"])

    # ---------- 下载记录 ----------

    def is_downloaded(self, aweme_id: str) -> bool:
        """是否已下载（以有无下载记录为准）。

        视频"下载过"是事实，不因本地文件被移走/删除而否认它：
        - 新作品检测、判重、视频库标红都应以本方法为准；
        - 否则幽灵记录（有记录但文件缺失）会被当成未下载，触发重复下载与新作品误报。
        本地文件是否存在是另一维度的状态，用 file_state() 单独判断。
        """
        with self._lock:
            return aweme_id in self._data["downloaded"]

    # ---------- 本地文件存在性批量预热 ----------

    def clear_fs_cache(self) -> None:
        """丢弃文件存在性缓存（检测缺失 / 下载完成 / 文件变动后调用）。"""
        with self._lock:
            self._fs_cache = None
            self._fs_dirs = set()

    def prefetch_file_states(self, aweme_ids) -> int:
        """按 aweme_id 批量预热本地文件存在性（一个目录一次 scandir）。

        返回缓存到的文件数。慢盘（网络盘/机械盘）上这是视频库加载的主要优化：
        逐条 stat 上千个文件要几十秒，按目录枚举只要几十毫秒。
        只处理传入的 aweme_id，未覆盖的路径仍走后一条 stat 兜底。
        """
        with self._lock:
            dl = self._data["downloaded"]
            parents: dict[str, None] = {}
            for aid in aweme_ids:
                rec = dl.get(aid)
                if not rec:
                    continue
                path = rec.get("path") or ""
                if path:
                    parents[str(Path(path).parent)] = None
            cache: dict[str, int] = {}
            dirs: set[str] = set()
            for d in parents:
                try:
                    with os.scandir(d) as it:
                        for entry in it:
                            try:
                                if entry.is_file(follow_symlinks=False):
                                    cache[str(entry.path).lower()] = entry.stat(
                                        follow_symlinks=False
                                    ).st_size
                            except OSError:
                                continue
                except OSError:
                    continue
                dirs.add(d.lower())
            self._fs_cache = cache
            self._fs_dirs = dirs
            return len(cache)

    def file_state(self, aweme_id: str) -> str:
        """本地文件状态：'none' 无记录 / 'missing' 记录存在但文件缺失 / 'ok' 文件存在。

        与 is_downloaded 分离，供 UI 展示"正常 / 已失效 / 文件缺失"三态，
        文件缺失不影响"是否已下载"的判定。
        """
        with self._lock:
            rec = self._data["downloaded"].get(aweme_id)
            if not rec:
                return "none"
            path = rec.get("path") or ""
            if not path:
                return "missing"
            cache = self._fs_cache
            if cache is not None:
                size = cache.get(str(path).lower())
                if size is not None:
                    return "ok" if size > 0 else "missing"
                # 该目录已扫过、表里没有 → 文件确实不在了（省掉一次 stat）
                if str(Path(path).parent).lower() in self._fs_dirs:
                    return "missing"
            try:
                p = Path(path)
                return "ok" if p.exists() and p.is_file() and p.stat().st_size > 0 else "missing"
            except OSError:
                return "missing"

    def is_downloaded_physical(self, aweme_id: str) -> bool:
        """双重校验判重：仅当有下载记录且记录 path 对应物理文件存在时视为已下载。

        记录存在但物理文件缺失（幽灵记录）返回 False，允许重新下载；
        重新下载成功后会经 register_downloaded 更新 path 指向新文件。
        """
        with self._lock:
            rec = self._data["downloaded"].get(aweme_id)
            if not rec:
                return False
            path = rec.get("path") or ""
            if not path:
                return False
            try:
                p = Path(path)
                return p.exists() and p.is_file() and p.stat().st_size > 0
            except OSError:
                return False

    def register_downloaded(
        self,
        aweme_id: str,
        path: str,
        size: int = 0,
        title: str = "",
        author: str = "",
        group: str = "",
        create_time: int = 0,
    ) -> None:
        """登记下载记录。

        create_time 是作品在网端的真实发布时间（秒），与 ts（本地下载时间）分开存：
        视频库"发布时间"列必须显示前者，不能用下载时间冒充。
        老记录没有该字段，视频库会显示「—」，可用 backfill_download_create_times()
        或重新检查账号补全。
        """
        with self._lock:
            self._data["downloaded"][aweme_id] = {
                "path": path,
                "size": size,
                "ts": time.time(),
                "title": title,
                "author": author,
                "group": group,
                "create_time": int(create_time or 0),
            }
            # 新文件刚落地：丢掉存在性缓存，下次 file_state 走一次真实 stat
            self._fs_cache = None
            self._fs_dirs = set()
            self.save()

    def bulk_register_downloaded(self, records: list[dict]) -> int:
        """批量登记下载记录（历史数据导入用）。

        逐条走 register_downloaded 会每次 save() 整个库（O(n²)），导入数万条时不可用；
        这里只在末尾写盘一次。已存在的 aweme_id 会被覆盖（以本次导入为准）。
        """
        added = 0
        with self._lock:
            for rec in records:
                aid = str(rec.get("aweme_id") or "")
                if not aid:
                    continue
                self._data["downloaded"][aid] = {
                    "path": rec.get("path", ""),
                    "size": int(rec.get("size") or 0),
                    "ts": float(rec.get("ts") or time.time()),
                    "title": rec.get("title", ""),
                    "author": rec.get("author", ""),
                    "group": rec.get("group", ""),
                    "create_time": int(rec.get("create_time") or 0),
                }
                added += 1
            self.save()
        return added

    def backfill_download_create_times(self, mapping: dict[str, int]) -> int:
        """用网端/缓存拿到的真实发布时间补全历史下载记录。

        只填空缺（0 或缺失），不覆盖已有值；返回实际写入条数。
        """
        if not mapping:
            return 0
        filled = 0
        with self._lock:
            for aid, ct in mapping.items():
                ct = int(ct or 0)
                if ct <= 0:
                    continue
                rec = self._data["downloaded"].get(str(aid))
                if not rec or rec.get("create_time"):
                    continue
                rec["create_time"] = ct
                filled += 1
            if filled:
                self.save()
        return filled

    def remove_downloaded(self, aweme_id: str) -> bool:
        with self._lock:
            if aweme_id in self._data["downloaded"]:
                del self._data["downloaded"][aweme_id]
                self._fs_cache = None
                self._fs_dirs = set()
                self.save()
                return True
            return False

    def get_downloaded(self, aweme_id: str) -> dict | None:
        with self._lock:
            rec = self._data["downloaded"].get(aweme_id)
            return dict(rec) if rec else None

    def all_downloaded(self) -> list[tuple[str, dict]]:
        with self._lock:
            return [(aid, dict(rec)) for aid, rec in self._data["downloaded"].items()]

    def downloaded_count(self) -> int:
        with self._lock:
            return len(self._data["downloaded"])


# 全局单例
library = LibraryStore()
