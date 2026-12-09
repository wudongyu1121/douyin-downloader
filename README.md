# 抖音批量下载工具（Douyin Downloader）

一个用 Python + PySide6 自研的抖音桌面下载器：把账号主页、合集、单个视频链接丢进去，批量抓取**无水印**原片，并在本地维护一份可以长期追踪的账号库 / 视频库。

签名、解析、下载、库管理都是自己实现的，不是反编译第三方工具箱；代码结构与数据格式都摊开在仓库里。

![界面预览](assets/gui_preview.png)

## 能做什么

**下载**
- 主页全部作品、视频合集、单个视频；支持 `v.douyin.com` 短链与整段分享口令文本
- 默认取无水印播放直链（`playwm` → `play`）
- 多线程并发（1–5 可调）、断点续传（`.part`）、失败指数退避重试
- 直链带时效：下载前按账号批量换新链，403 后自动再刷一次重下

**账号库 / 视频库**
- 账号库记录作品总数、网端视频 / 图文数、网端失效数、本地视频数、新作品数
- 视频库按账号合并展示，区分「未下载 / 已下载 / 文件缺失 / 网端失效」，并给出本地文件状态
- 图文（静态照片 + 音频）与视频分开计数，不会混进下载列表
- 支持检查账号：发现新增作品，也能发现网端已删的作品（本地有副本的会标注，不会莫名消失）

**其它**
- 内置浏览器扫码登录，Cookie 持久化（也可手动粘贴）
- 便携数据目录 `DouyinDownloader_Data/`，随程序走，不写注册表
- 一键打包：文件夹版（启动快）与单文件版（便于拷贝）

## 快速开始

```bash
# 需要 Python 3.10+
pip install -r requirements.txt

python main.py
```

第一次启动会在项目根目录生成 `DouyinDownloader_Data/`，里面放 `config.json`、`cookie.txt`、`library.json` 与日志。

## 打包 exe

```bash
# 文件夹版（启动 1~2 秒，日常用）
pyinstaller DouyinDownloader_onedir.spec -y

# 单文件版（方便拷到别的机器，启动较慢，需先 pip install pyinstaller）
build.bat
```

## 目录结构

```
main.py                   程序入口（日志、字体、主窗口）
core/
  api.py                  抖音接口：主页翻页、合集、单视频、直链提取
  sign.py                 a_bogus / x-secsdk-web-signature 签名
  downloader.py           并发下载、断点续传、重试
  models.py               VideoItem / ParseResult / 文件名规则 / 图文判定
  library.py              账号库 + 下载记录持久化（library.json）
  task_manager.py         解析、入列、下载编排、直链保鲜
  config.py               便携配置目录与读写
  cookiejar.py            内置浏览器 Cookie 收集
  data_transfer.py        数据导入导出
gui/                      主窗口、登录窗口
tests/test_core_logic.py  纯逻辑冒烟测试（不联网）
docs/specs/               设计文档
assets/                   图标与预览图
```

## 数据格式

`library.json` 两份主数据：

```jsonc
{
  "accounts":   { "<sec_uid>": { "nickname": "...", "new_videos": [] } },
  "downloaded": { "<aweme_id>": { "path": "", "size": 0, "ts": 0, "create_time": 0 } }
}
```

下载落盘：`<下载目录>/<账号目录>/(主页作品|合集名|单视频)/<标题>_<aweme_id>.mp4`。

文件名同时按**字符**和 **UTF-8 字节**收口（≤240 字节）：SMB / NAS 映射盘对单文件名限 255 字节，
只按字符截断时中文标题很容易越界，写入会抛 `OSError [Errno 22] Invalid argument`。

## 测试

```bash
python tests/test_core_logic.py
```

只跑纯逻辑：签名输出格式、分享文本提链、链接分类、文件名清洗与字节收口、图文判定、配置读写，不发起任何网络请求。

## 已知限制 / 风险

- 依赖平台接口行为，抖音改版会影响解析；接口偶发风控（HTTP 200 返回非 JSON）时会退避重试，不是崩溃
- 接口需要 Cookie 才能稳定返回数据；提示「人机验证」时请重新登录或导入最新 Cookie
- 直链带签名时效，缓存放久了必须刷新，否则 403
- 只做单机 GUI，不做云端同步；`library.json` 是全量重写，别同时开两个实例

## 免责声明

本项目仅供**个人学习与技术研究**使用。请勿用于批量转载、二次分发、商业用途，或任何侵犯他人著作权、违反平台服务条款的行为。下载内容的使用权归原作者与平台所有，使用者需自行承担因使用本工具产生的一切法律责任，作者不对任何滥用行为负责。

## License

[MIT](LICENSE)
