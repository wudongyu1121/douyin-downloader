# 抖音下载器 v2 设计：便携数据目录 + 账号库 + 增量下载 + 视频库维护

日期：2026-09-18

## 目标
1. 所有数据（配置/Cookie/日志/账号库/下载记录）集中到 exe 旁 `DouyinDownloader_Data\` 便携文件夹
2. 收藏主页账号，启动时增量检查新作品并在界面列出（不弹通知）
3. 增量下载：已下载视频不重复下载（aweme_id 记录 + 同名文件兜底）
4. 视频库维护：按账号查看已下载视频、检测缺失、打开目录、删除记录
5. 保持文件名规则 `标题.mp4` 不变，旧下载目录继续使用（同名文件跳过，零重下）

## 数据布局
```
DouyinDownloader_Data\
  config.json       配置（下载目录/并发数等）
  cookie.txt        Cookie（扫码登录写入）
  library.json      账号库 + 已下载记录
  logs\             滚动日志
```
- 数据根目录定位：打包后 = exe 所在目录/DouyinDownloader_Data；源码运行 = 项目根/DouyinDownloader_Data
- 首次启动迁移：`%APPDATA%\DouyinDownloader` 存在且新目录无 cookie.txt/config.json 时自动复制（保留旧目录）
- 下载目录默认：迁移时沿用旧 config 的 download_dir；全新安装默认 数据目录/下载视频；设置中可浏览更改

## library.json 结构
```json
{
  "accounts": {
    "<sec_uid>": {
      "nickname": "账号昵称",
      "added_at": 123,
      "last_check_at": 123,
      "last_count": 118,
      "new_videos": [{"aweme_id": "...", "title": "...", "create_time": 123}]
    }
  },
  "downloaded": {
    "<aweme_id>": {"path": "D:\\...\\xxx.mp4", "size": 123, "ts": 123}
  }
}
```

## 增量判定（三重）
1. aweme_id 已在 downloaded 记录 → 已下载
2. 未记录但同名文件已存在（预计保存路径 size>0）→ 视为已下载并补登记
3. 其余为新增，进入下载列表

## 新作品检查
- 启动时后台遍历收藏账号：fetch_home 拉取，遇已下载即停（最多 3 页，覆盖约 54 条）
- 更新账号库 new_videos / last_count / last_check_at
- 界面「账号库」标签页展示，可勾选新作品下载；不弹系统通知

## GUI 改动
- 新增「账号库」标签页：账号表格（昵称/新作品数/上次检查/操作）、收藏当前解析的主页、检查更新、删除账号、下载新作品
- 新增「视频库」标签页：已下载视频表格（账号/标题/大小/状态/路径）、打开文件夹、删除文件+记录、检测缺失、统计
- 「基础」设置页增加数据目录只读展示

## 代码改动
- 新增 core/library.py：LibraryStore（JSON 读写、账号增删查、下载记录登记/查询、首启迁移）
- 改 core/config.py：CONFIG_DIR 指向便携数据目录；下载目录默认逻辑
- 改 core/task_manager.py：解析后增量过滤、下载成功登记、check_accounts 账号检查
- 改 gui/main_window.py：账号库页、视频库页、设置页微调、启动触发检查
- 改 main.py：日志路径跟随数据目录

## 测试
1. library.json 读写/迁移逻辑（单测）
2. 真实 Cookie：旧目录 118 条全部判为已下载；新作品为 0；账号库增删查
3. 打包 exe 验证便携目录创建与迁移


---

## 实现完成记录（2026-09-18 18:25）

v2 功能已全部实现并通过冒烟测试：

- 数据布局：exe 旁 `DouyinDownloader_Data\`（config.json / cookie.txt / library.json / logs\ / webprofile\），首启动自动从 `%APPDATA%\DouyinDownloader` 迁移（实测旧目录 config/cookie/logs/webprofile 全部复制成功）
- 账号库：core/library.py `LibraryStore`，收藏/删除/更新/新作品记录；实测增删查、判重、记录登记/移除全部通过
- 增量下载：task_manager `prepare_items` 三重判重（已登记 aweme_id / 同名文件 / 新条目），实测 5 条中 2 条待下载、3 条跳过
- 新作品检查：`check_account`/`check_all_accounts` 启动自动检查，实测统计 2 条新作品正确入库
- 视频库：GUI「视频库」标签页集中维护（标题/账号/大小/状态/路径、打开文件夹/删除/缺失检测）
- GUI：新增「账号库」「视频库」标签页，主窗口 v2.0；offscreen 冒烟通过（三主标签 + 三设置标签渲染正常）
- 打包：PyInstaller onefile 重新构建 `dist\DouyinDownloader.exe`（205.6MB）


## 真实数据验证记录（2026-09-18 23:50）

使用真实 Cookie（6555 字符）+ 真实账号主页完成端到端验证：

- fetch_home 真实链路：双签名下正常返回昵称「🐟明天不长痘」、57 条作品（has_more=True）
- check_account：新账号全部未下载 → 统计 new_count=57，正确入库（library.json 10015 字节）
- 增量判重：模拟登记前 20 条已下载后 prepare_items → 57 条中 37 条待下载、20 条跳过
- 二次 check_account：前 20 条已下载 → 停止统计，new_count=0
- 结论：账号库/增量/新作品统计在真实 Cookie 与真实接口下全部符合预期

注意：旧下载目录 U:\douyin 当前不存在（U 盘在线但无该目录），「旧目录 118 条全判已下载」无法实机复验；同名文件判重逻辑已在隔离副本中单测通过，实机迁移后首次启动即可验证。
