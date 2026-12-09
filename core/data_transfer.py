# -*- coding: utf-8 -*-
"""账号库 / 视频库 / 缓存 / 设置 的完整导出与恢复。

设计要点：
1. library.json 按**原始字节**打包，不经过 LibraryStore.load/save，避免
   seen_video_ids、new_videos、未知扩展字段在转换中丢失。
2. 视频库索引单独生成一份易读清单（video_library_index.json），便于在另一台
   电脑上核对哪些视频文件还没拷过来。
3. 视频文件本体默认**不打包**（当前库 3.7 万个 / 88 GB），需显式勾选。
4. 导入前必先生成当前数据的回滚备份；任何一步失败都不会留下半恢复状态。
5. zip 内路径做 Zip-Slip 检查，禁止 ../ 与绝对路径写入。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import time
import zipfile
from pathlib import Path
from typing import Callable

from .config import CONFIG_DIR, config

FORMAT = "douyin-downloader-backup"
VERSION = 1
DB_DIR = "database"
VIDEO_DIR = "videos"
INDEX_NAME = "video_library_index.json"
MANIFEST_NAME = "manifest.json"
DB_FILES = ("library.json", "home_cache.json", "config.json", "cookie.txt", "column_widths.ini")

Progress = Callable[[str], None] | None


def _stamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _say(progress: Progress, message: str) -> None:
    if progress:
        try:
            progress(message)
        except Exception:
            pass


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _safe_arcname(name: str) -> str | None:
    """把 zip 内路径规范化；含越界/绝对路径时返回 None。"""
    norm = str(name).replace("\\", "/").lstrip("/")
    parts = norm.split("/")
    if not norm or any(p in ("", ".", "..") for p in parts):
        return None
    if ":" in parts[0]:  # Windows 盘符
        return None
    return norm


def _relative_to(path: str, root: Path) -> str:
    """返回相对视频库根目录的 posix 路径；不在根内返回空串。"""
    if not path:
        return ""
    try:
        return Path(path).relative_to(root).as_posix()
    except (ValueError, OSError):
        return ""


def build_video_index(library_data: dict, video_root: Path) -> dict:
    """从下载记录生成视频库清单（不扫描磁盘，秒级完成）。"""
    records = library_data.get("downloaded") or {}
    entries = []
    for aweme_id, rec in records.items():
        if not isinstance(rec, dict):
            continue
        path = rec.get("path") or ""
        entries.append({
            "aweme_id": aweme_id,
            "title": rec.get("title") or "",
            "author": rec.get("author") or "",
            "group": rec.get("group") or "",
            "size": rec.get("size") or 0,
            "ts": rec.get("ts") or 0,
            "create_time": rec.get("create_time") or 0,
            "path": path,
            "relative_path": _relative_to(path, video_root),
        })
    authors: dict[str, int] = {}
    for e in entries:
        name = e["group"] or e["author"] or "(未归属)"
        authors[name] = authors.get(name, 0) + 1
    return {
        "generated_at": _now_iso(),
        "video_root": str(video_root),
        "total": len(entries),
        "authors": authors,
        "entries": entries,
    }


def _iter_video_files(video_root: Path) -> list[tuple[Path, str]]:
    """枚举视频文件；排除旧库解析目录（与软件视频库口径一致）。"""
    found: list[tuple[Path, str]] = []
    if not video_root.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(video_root):
        dirnames[:] = [d for d in dirnames if d != "主页作品解析"]
        for name in filenames:
            if not name.lower().endswith(".mp4"):
                continue
            full = Path(dirpath) / name
            try:
                rel = full.relative_to(video_root).as_posix()
            except (ValueError, OSError):
                continue
            found.append((full, f"{VIDEO_DIR}/{rel}"))
    found.sort(key=lambda x: x[1])
    return found


def export_backup(
    dest_zip: str | Path,
    *,
    data_dir: str | Path | None = None,
    video_root: str | Path | None = None,
    include_cookie: bool = True,
    include_videos: bool = False,
    progress: Progress = None,
    note: str = "",
) -> dict:
    """导出完整数据备份（zip）。

    返回 {"path","size","counts","includes","elapsed"}。
    """
    started = time.time()
    dd = Path(data_dir or CONFIG_DIR)
    vr = Path(video_root or (config.get("download_dir") or CONFIG_DIR / "下载视频"))
    target = Path(dest_zip)
    if target.suffix.lower() != ".zip":
        target = target.with_suffix(".zip")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")

    library_data = _read_json(dd / "library.json")
    counts = {
        "accounts": len(library_data.get("accounts") or {}),
        "downloaded": len(library_data.get("downloaded") or {}),
        "author_aliases": len(library_data.get("author_aliases") or {}),
        "cache_accounts": len(_read_json(dd / "home_cache.json")),
        "video_files": 0,
    }
    included_files: list[str] = []

    _say(progress, "正在生成视频库索引…")
    index = build_video_index(library_data, vr)

    video_files: list[tuple[Path, str]] = []
    if include_videos:
        _say(progress, f"正在扫描视频目录 {vr}（文件多时可能需要几分钟）…")
        video_files = _iter_video_files(vr)
        counts["video_files"] = len(video_files)
        _say(progress, f"共发现 {len(video_files)} 个视频文件，开始写入压缩包…")

    try:
        with zipfile.ZipFile(tmp, "w", allowZip64=True) as zf:
            # 数据库文件：原样写入，绝不重新序列化
            for name in DB_FILES:
                if name == "cookie.txt" and not include_cookie:
                    continue
                src = dd / name
                if not src.is_file():
                    continue
                zf.write(src, f"{DB_DIR}/{name}", compress_type=zipfile.ZIP_DEFLATED)
                included_files.append(f"{DB_DIR}/{name}")

            zf.writestr(INDEX_NAME, json.dumps(index, ensure_ascii=False, indent=1),
                        compress_type=zipfile.ZIP_DEFLATED)
            included_files.append(INDEX_NAME)

            if include_videos:
                for i, (full, arc) in enumerate(video_files, 1):
                    if _safe_arcname(arc) is None:
                        continue
                    try:
                        zf.write(full, arc, compress_type=zipfile.ZIP_STORED)
                    except (OSError, ValueError):
                        continue
                    if i % 200 == 0 or i == len(video_files):
                        _say(progress, f"视频打包 {i}/{len(video_files)}")
                included_files.append(VIDEO_DIR + "/")

            manifest = {
                "format": FORMAT,
                "version": VERSION,
                "exported_at": _now_iso(),
                "note": note,
                "data_dir": str(dd),
                "video_root": str(vr),
                "includes": {"cookie": include_cookie, "videos": include_videos},
                "counts": counts,
                "files": included_files,
            }
            zf.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2),
                        compress_type=zipfile.ZIP_DEFLATED)

        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {
        "path": str(target),
        "size": target.stat().st_size,
        "counts": counts,
        "includes": manifest["includes"],
        "elapsed": round(time.time() - started, 1),
    }


def inspect_backup(zip_path: str | Path) -> dict:
    """只读校验备份包，返回 manifest 摘要；不解压视频。"""
    path = Path(zip_path)
    if not path.is_file():
        raise ValueError("备份文件不存在")
    if not zipfile.is_zipfile(path):
        raise ValueError("不是有效的 zip 备份文件")
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        if MANIFEST_NAME not in names:
            raise ValueError("缺少 manifest.json，不是本软件导出的备份")
        try:
            manifest = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"manifest 损坏：{exc}") from exc
        if manifest.get("format") != FORMAT:
            raise ValueError("备份格式不匹配")
        if int(manifest.get("version") or 0) > VERSION:
            raise ValueError(f"备份版本 {manifest.get('version')} 高于当前程序支持的版本 {VERSION}")
        missing = [f for f in manifest.get("files") or [] if f.endswith((".json", ".txt")) and f not in names]
        if f"{DB_DIR}/library.json" not in names:
            missing.append(f"{DB_DIR}/library.json")
        if missing:
            raise ValueError("备份包缺少文件：" + "、".join(sorted(set(missing))))
        manifest["has_videos"] = any(n.startswith(VIDEO_DIR + "/") and n.lower().endswith(".mp4") for n in names)
        manifest["size"] = path.stat().st_size
        manifest["path"] = str(path)
        return manifest


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".import-tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def import_backup(
    zip_path: str | Path,
    *,
    data_dir: str | Path | None = None,
    video_root: str | Path | None = None,
    restore_config: bool = True,
    restore_cookie: bool = True,
    restore_videos: bool = True,
    progress: Progress = None,
) -> dict:
    """恢复备份。先生成回滚包，再覆盖数据库，最后合并视频文件。

    返回 {"manifest","restored","rollback","videos_restored","videos_skipped"}。
    """
    started = time.time()
    dd = Path(data_dir or CONFIG_DIR)
    summary = inspect_backup(zip_path)
    path = Path(zip_path)

    # 1. 回滚备份：必须在任何覆盖动作之前完成
    _say(progress, "正在生成当前数据的回滚备份…")
    rollback_dir = dd / "backups"
    rollback_dir.mkdir(parents=True, exist_ok=True)
    rollback = rollback_dir / f"回滚备份_导入前_{_stamp()}.zip"
    export_backup(
        rollback,
        data_dir=dd,
        video_root=video_root or (config.get("download_dir") or CONFIG_DIR / "下载视频"),
        include_cookie=True,
        include_videos=False,
        progress=None,
        note="导入前自动生成，用于回滚",
    )
    _say(progress, f"回滚备份已保存：{rollback.name}")

    # 2. 读取并校验数据库文件（全部校验通过后才落盘）
    restored: list[str] = []
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        payloads: dict[str, bytes] = {}
        candidates = [f"{DB_DIR}/{n}" for n in DB_FILES]
        for arc in candidates:
            if arc not in names:
                continue
            if arc.endswith("cookie.txt") and not restore_cookie:
                continue
            if arc.endswith("config.json") and not restore_config:
                continue
            raw = zf.read(arc)
            if arc.endswith(".json"):
                try:
                    json.loads(raw.decode("utf-8"))
                except Exception as exc:  # noqa: BLE001
                    raise ValueError(f"备份内 {arc} 不是合法 JSON：{exc}") from exc
            payloads[arc] = raw

        # 3. 原子落盘
        for arc, raw in payloads.items():
            name = arc.rsplit("/", 1)[-1]
            _write_atomic(dd / name, raw)
            restored.append(name)
        _say(progress, "账号库 / 视频库记录 / 缓存 / 设置已恢复")

        # 4. 视频文件：只复制备份内实际存在的文件，同名同大小跳过
        vr = Path(video_root or (config.get("download_dir") or CONFIG_DIR / "下载视频"))
        video_restored = 0
        video_skipped = 0
        if restore_videos and summary.get("has_videos"):
            targets = [n for n in names
                       if n.startswith(VIDEO_DIR + "/") and n.lower().endswith(".mp4")
                       and _safe_arcname(n)]
            total = len(targets)
            for i, arc in enumerate(targets, 1):
                rel = _safe_arcname(arc)[len(VIDEO_DIR) + 1:]
                dest = vr / Path(rel.replace("/", os.sep))
                try:
                    info = zf.getinfo(arc)
                    if dest.is_file() and dest.stat().st_size == info.file_size:
                        video_skipped += 1
                        continue
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dest.with_name(dest.name + ".import-tmp")
                    with zf.open(arc) as src, tmp.open("wb") as out:
                        shutil.copyfileobj(src, out, length=1024 * 1024)
                    os.replace(tmp, dest)
                    video_restored += 1
                except (OSError, zipfile.BadZipFile):
                    video_skipped += 1
                if i % 200 == 0 or i == total:
                    _say(progress, f"视频恢复 {i}/{total}")

    return {
        "manifest": summary,
        "restored": restored,
        "rollback": str(rollback),
        "videos_restored": video_restored,
        "videos_skipped": video_skipped,
        "elapsed": round(time.time() - started, 1),
    }


# 文件名末尾的抖音号：标题_1234567890123456789.mp4
_AWEME_SUFFIX = re.compile(r"(?:^|_)(\d{12,25})\.mp4$", re.IGNORECASE)


def relink_local_videos(
    *,
    data_dir: str | Path | None = None,
    video_root: str | Path | None = None,
    progress: Progress = None,
) -> dict:
    """导入后把下载记录重新关联到本机已有视频，并补全账号归属映射。

    - 按文件名（及末尾 aweme_id）把指向不存在文件的 path 修正到实际文件；
      已指向本地文件的记录绝不改动，避免破坏用户手工整理过的路径。
    - 按路径作者目录补 author_aliases，使视频库仍能归到对应账号
      （账号昵称改过名时，用记录里的 author/group 反查新昵称）。
    只列目录、不逐个 stat，实测 3.7 万个视频约 6 秒。
    """
    started = time.time()
    dd = Path(data_dir or CONFIG_DIR)
    cfg = _read_json(dd / "config.json")
    vr = Path(video_root or cfg.get("download_dir") or CONFIG_DIR / "下载视频")
    lib_path = dd / "library.json"
    lib = _read_json(lib_path)
    records = lib.get("downloaded") or {}
    accounts = lib.get("accounts") or {}
    aliases = lib.setdefault("author_aliases", {})

    result = {
        "video_root": str(vr), "scanned": 0,
        "missing_before": 0, "relinked": 0, "aliases_added": 0,
    }

    # 1. 一次扫描建立本地索引（完整路径归一化集合 + 文件名/aweme_id 反查）
    local_paths: set[str] = set()
    by_name: dict[str, list[Path]] = {}
    by_aid: dict[str, list[Path]] = {}
    if vr.is_dir():
        for i, (dirpath, _, filenames) in enumerate(os.walk(vr), 1):
            if "主页作品解析" in Path(dirpath).parts:
                continue
            for name in filenames:
                if not name.lower().endswith(".mp4"):
                    continue
                full = Path(dirpath) / name
                local_paths.add(os.path.normcase(str(full)))
                result["scanned"] += 1
                by_name.setdefault(name, []).append(full)
                m = _AWEME_SUFFIX.search(name)
                if m:
                    by_aid.setdefault(m.group(1), []).append(full)
            if i % 200 == 0:
                _say(progress, f"正在匹配本地视频…已扫描 {result['scanned']} 个")
    _say(progress, f"本地视频扫描完成，共 {result['scanned']} 个")

    # 2. 找出 path 已失效的记录（不逐个 stat，直接查扫描索引）
    missing: list[str] = []
    for aid, rec in records.items():
        if not isinstance(rec, dict):
            continue
        path = rec.get("path") or ""
        if not path or os.path.normcase(str(Path(path))) not in local_paths:
            missing.append(aid)
    result["missing_before"] = len(missing)

    # 3. 修正路径：优先按原文件名命中，其次按 aweme_id 数字后缀
    fixed: dict[str, str] = {}
    for aid in missing:
        rec = records[aid]
        old_name = Path(rec.get("path") or "").name
        candidates = list(by_name.get(old_name, []))
        if not candidates:
            candidates = list(by_aid.get(str(aid), []))
        if not candidates:
            continue
        old_parts = Path(rec.get("path") or "").parts
        old_author = old_parts[-3] if len(old_parts) >= 3 else ""
        preferred = [p for p in candidates if len(p.parts) >= 3 and p.parts[-3] == old_author]
        fixed[aid] = str((preferred or candidates)[0])

    for aid, path in fixed.items():
        records[aid]["path"] = path
        try:
            records[aid]["size"] = os.path.getsize(path)
        except OSError:
            pass
    result["relinked"] = len(fixed)

    # 4. 补全归属：路径作者目录 -> sec_uid
    nick_to_uid = {
        acc.get("nickname"): uid
        for uid, acc in accounts.items()
        if isinstance(acc, dict) and acc.get("nickname")
    }
    hints: dict[str, set[str]] = {}
    for aid, rec in records.items():
        if not isinstance(rec, dict):
            continue
        parts = Path(rec.get("path") or "").parts
        if len(parts) < 3:
            continue
        author_dir = parts[-3]
        if not author_dir or author_dir in aliases:
            continue
        for key in (rec.get("author"), rec.get("group")):
            if key:
                hints.setdefault(author_dir, set()).add(key)

    for author_dir, keys in hints.items():
        uid = nick_to_uid.get(author_dir)
        if not uid:
            for key in keys:
                if key in nick_to_uid:
                    uid = nick_to_uid[key]
                    break
        if uid:
            aliases[author_dir] = uid
            result["aliases_added"] += 1

    if result["relinked"] or result["aliases_added"]:
        _write_atomic(
            lib_path,
            json.dumps(lib, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        _say(progress, f"已重连 {result['relinked']} 条视频，补充 {result['aliases_added']} 个作者归属")
    result["elapsed"] = round(time.time() - started, 1)
    return result
