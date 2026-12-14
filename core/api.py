# -*- coding: utf-8 -*-
"""抖音 Web API 封装：签名请求、视频信息获取、无水印地址提取。"""

from __future__ import annotations

import logging
import random
import re
import string
import time
from typing import Callable

import requests

from .config import config
from .http import BROWSER_UA, BROWSER_VERSION, HttpSession, SEC_CH_UA
from .models import ItemType, ParseResult, VideoItem
from .sign import DouyinSigner, encode_pairs, pick_uifid

logger = logging.getLogger(__name__)

# 默认 UA。必须与 core/http.py 的 impersonate 版本号一致：
# A-Bogus 按 UA 计算摘要，UA 与 TLS 指纹版本对不上等于自己拆自己的台。
USER_AGENT = BROWSER_UA

_BASE = "https://www.douyin.com"
_API_BASE = f"{_BASE}/aweme/v1/web"

# msToken 是网页端由 webmssdk 生成并随 Cookie/查询参数下发的随机串，
# 格式为 107/128/184 位的 URL-safe base64 字符。2026-12-09 起抖音对
# /aweme/post/ 强制校验：缺失时返回 HTTP 200 + 空响应体（Content-Length: 0），
# 表现为"疑似风控"但签名其实完全正常（详情/资料接口同时段可用）。
_MS_TOKEN_LEN = 107
_MS_TOKEN_ALPHABET = string.ascii_letters + string.digits + "-_"


def gen_ms_token(length: int = _MS_TOKEN_LEN) -> str:
    """生成一个格式合法的 msToken（服务端只校验格式，不校验来源）。"""
    return "".join(random.choices(_MS_TOKEN_ALPHABET, k=length))


# 进程内复用同一个 msToken，模拟浏览器"一个会话一个 token"的行为：
# 每个请求都换新串反而更可疑，且会让主页接口的缓存判断失效。
_MS_TOKEN_TTL = 1800.0
_ms_token_state: dict[str, float | str] = {"value": "", "ts": 0.0}


def current_ms_token() -> str:
    """取当前会话的 msToken，超过 TTL（30 分钟）后再换一个。"""
    now = time.time()
    if not _ms_token_state["value"] or now - float(_ms_token_state["ts"]) > _MS_TOKEN_TTL:
        _ms_token_state["value"] = gen_ms_token()
        _ms_token_state["ts"] = now
        logger.debug("生成新的 msToken（%d 位）", _MS_TOKEN_LEN)
    return str(_ms_token_state["value"])

# 公共查询参数的保守默认值。屏幕尺寸 / CPU 核数 / 内存 / 语言优先取
# browser_fp.json（登录窗口用 JS 采集的真实值）：写死的 2560x1080 / 24 核 / 8G
# 换台机器就与 s_v_web_id 背后的设备画像自相矛盾。
_COMMON_PARAMS = {
    "device_platform": "webapp",
    "aid": "6383",
    "channel": "channel_pc_web",
    "update_version_code": "170400",
    "pc_client_type": "1",
    "pc_libra_divert": "Windows",
    "support_h265": "0",
    "support_dash": "0",
    "cpu_core_num": "24",
    "version_code": "290100",
    "version_name": "29.1.0",
    "cookie_enabled": "true",
    "screen_width": "2560",
    "screen_height": "1080",
    "browser_language": "zh",
    "browser_platform": "Win32",
    "browser_name": "Chrome",
    "browser_online": "true",
    "engine_name": "Blink",
    "engine_version": "140.0.0.0",
    "os_name": "Windows",
    "os_version": "10",
    "device_memory": "8",
    "platform": "PC",
    "downlink": "10",
    "effective_type": "4g",
    "round_trip_time": "0",
}

_VIDEO_HOST_KEYS = ("play_addr", "download_addr")

# 指纹读盘频率：5 分钟一次，避免每个请求都读 JSON
_fp_cache: dict = {"ts": 0.0, "fp": {}}
_FP_TTL = 300.0


def browser_fp() -> dict:
    """登录窗口采集的浏览器指纹（失败时返回空 dict，走默认值）。"""
    now = time.time()
    if now - float(_fp_cache.get("ts") or 0.0) > _FP_TTL:
        try:
            _fp_cache["fp"] = config.load_browser_fp() or {}
        except Exception:  # noqa: BLE001
            _fp_cache["fp"] = {}
        _fp_cache["ts"] = now
    return _fp_cache.get("fp") or {}


def common_params() -> dict[str, str]:
    """公共参数 = 默认值 + 真实指纹，全部转字符串。"""
    p = dict(_COMMON_PARAMS)
    p["browser_version"] = BROWSER_VERSION
    fp = browser_fp()
    screen = fp.get("screen") or {}
    try:
        if screen.get("width") and screen.get("height"):
            p["screen_width"] = str(int(screen["width"]))
            p["screen_height"] = str(int(screen["height"]))
        if fp.get("hardwareConcurrency"):
            p["cpu_core_num"] = str(int(fp["hardwareConcurrency"]))
        if fp.get("deviceMemory"):
            p["device_memory"] = str(int(fp["deviceMemory"]))
    except (TypeError, ValueError):
        pass
    lang = str(fp.get("language") or "")
    if lang:
        p["browser_language"] = lang.split("-")[0]
    return {k: str(v) for k, v in p.items()}


def browser_info() -> str:
    """A-Bogus 的浏览器几何串，与 query 里的 screen_width/height 同口径。"""
    p = common_params()
    try:
        w = int(p.get("screen_width") or 1920)
        h = int(p.get("screen_height") or 1080)
    except ValueError:
        w, h = 1920, 1080
    avail_h = max(h - 40, 600)   # 任务栏高度近似，浏览器 availHeight 的常见值
    return f"{w}|{avail_h}|{w}|{h}|{w}|{w}|{w}|{h}|Win32"


def _cookie_dict(cookie: str) -> dict[str, str]:
    """把 Cookie 字符串解析为字典。"""
    out: dict[str, str] = {}
    for part in cookie.split(";"):
        part = part.strip()
        if "=" in part:
            k, _, v = part.partition("=")
            out[k.strip()] = v.strip()
    return out


class DouyinError(Exception):
    """抖音接口异常。"""

    def __init__(self, message: str, code: str = "UNKNOWN", detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.detail = detail

    def __str__(self) -> str:
        return self.message


class DouyinClient:
    """抖音 Web 客户端。"""

    def __init__(self, cookie: str | None = None, user_agent: str = USER_AGENT,
                 page_pacer: Callable[[], None] | None = None) -> None:
        self.user_agent = user_agent
        # 翻页节流钩子：每页请求前调用一次，由上层注入（见 task_manager._home_fetch）。
        # 节流不能写在 fetch_home 里死等 sleep——夜间倍率、手动豁免、限额状态
        # 都只有任务管理层知道，客户端只负责"该发请求了就叫一下钩子"。
        self._page_pacer = page_pacer
        self.session = HttpSession(
            cookie=(cookie if cookie is not None else config.load_cookie()).strip(),
            timeout=float(config.get("timeout") or 15),
        )
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Sec-Ch-Ua": SEC_CH_UA,
                "Referer": "https://www.douyin.com/",
            }
        )
        # Cookie 全部走 jar：平台会通过 Set-Cookie 轮换 msToken/ttwid，
        # 手工拼字符串既接不住轮换，顺序也和浏览器不一致。
        self._cookie_map = self.session.cookie_dict()
        had_ms_token = bool(self._cookie_map.get("msToken"))
        self._ms_token = self._cookie_map.get("msToken") or current_ms_token()
        if not had_ms_token:
            self.session.set_cookie("msToken", self._ms_token)
            self._cookie_map["msToken"] = self._ms_token
        self.cookie = self.session.cookie_header()
        self._signer = DouyinSigner(self.user_agent, browser_info=browser_info())
        self._uifid = pick_uifid(self._cookie_map) or ""
        logger.debug(
            "DouyinClient 初始化: backend=%s cookie=%s UA=%s uifid=%s msToken=%s",
            self.session.backend,
            "有(%d 字符)" % len(self.cookie) if self.cookie else "无",
            self.user_agent[:60],
            "有" if self._uifid else "无",
            "Cookie 自带" if had_ms_token else "本地生成(107)",
        )

    def _sync_session_cookies(self) -> None:
        """跟随响应 Set-Cookie 更新会话态。

        真实浏览器里 msToken/ttwid 由服务端轮换，客户端每次都跟着换；我们过去
        30 分钟死守一个自己生成的串，与浏览器行为不一致。
        """
        try:
            self._cookie_map = self.session.cookie_dict()
        except Exception:  # noqa: BLE001
            return
        new_tok = self._cookie_map.get("msToken") or ""
        if new_tok and new_tok != self._ms_token:
            logger.debug("msToken 已由服务端轮换（%d 位）", len(new_tok))
            self._ms_token = new_tok
        uifid = pick_uifid(self._cookie_map) or ""
        if uifid and uifid != self._uifid:
            logger.debug("uifid 已更新")
            self._uifid = uifid
        self.cookie = self.session.cookie_header()

    # ---------- 基础请求 ----------

    def _get_json(self, path: str, params: dict, timeout: int | None = None) -> dict:
        """带 A-Bogus + x-secsdk-web-signature 双签名的 GET 请求，返回 JSON。"""
        merged = common_params()
        # 参数值统一转字符串（调用方可能传 int）
        merged.update({k: str(v) for k, v in params.items()})
        # msToken 同时作为查询参数参与签名（与浏览器行为一致，主页列表接口强校验）
        merged.setdefault("msToken", self._ms_token)
        if not self._uifid:
            raise DouyinError(
                "缺少 UIFID Cookie，无法生成 x-secsdk-web-signature。请重新扫码登录后重试",
                code="NO_UIFID",
            )
        # verifyFp / fp 与浏览器指纹一致（Cookie 的 s_v_web_id），可选但建议带
        fp = self._cookie_map.get("s_v_web_id", "")
        if fp:
            merged["verifyFp"] = fp
            merged["fp"] = fp
        # 业务参数 + 公共参数按序生成 a_bogus，再生成 web-signature
        pairs = list(merged.items())
        query, _sig, headers = self._signer.sign(pairs, self._uifid)
        url = f"{_API_BASE}{path}?{query}"
        req_headers = {"Referer": f"{_BASE}/", "x-secsdk-web-expire": headers["x-secsdk-web-expire"]}
        logger.debug(
            "GET %s a_bogus=%s uifid=%s cookie=%s",
            path,
            "有" if "a_bogus" in query else "无",
            "有" if self._uifid else "无",
            "有" if self.cookie else "无",
        )
        try:
            resp = self.session.get(
                url,
                timeout=timeout or config.get("timeout"),
                headers=req_headers,
            )
        except requests.RequestException as exc:
            logger.warning("请求异常 %s: %s", path, exc)
            raise DouyinError(f"网络请求失败: {exc}", code="NETWORK") from exc
        finally:
            # 无论成功失败都同步一次：失败的响应同样可能下发新 msToken
            self._sync_session_cookies()

        logger.debug(
            "响应 %s -> HTTP %d, len=%d, content_type=%s, 摘要=%s",
            path,
            resp.status_code,
            len(resp.content),
            resp.headers.get("Content-Type", ""),
            resp.text[:200].replace("\n", " "),
        )
        if resp.status_code != 200:
            logger.warning(
                "非 200 响应 %s -> HTTP %d, 前 300 字符: %s",
                path,
                resp.status_code,
                resp.text[:300].replace("\n", " "),
            )

        try:
            data = resp.json()
        except ValueError as exc:
            if resp.status_code == 403:
                if self.cookie:
                    raise DouyinError(
                        "接口返回 HTTP 403：已带 Cookie 仍被风控，请稍后重试或重新导入最新 Cookie",
                        code="FORBIDDEN",
                    ) from exc
                raise DouyinError(
                    "接口返回 HTTP 403：未登录被风控拦截。请点击顶部「扫码登录」完成登录后重试",
                    code="FORBIDDEN_NEED_COOKIE",
                ) from exc
            raise DouyinError(
                f"接口返回非 JSON（HTTP {resp.status_code}），可能被风控拦截",
                code="BAD_RESPONSE",
            ) from exc

        status = data.get("status_code", 0)
        if status != 0:
            msg = data.get("status_msg") or data.get("status_code") or str(status)
            if isinstance(msg, (dict, list)):
                msg = str(msg)
            if status in (2001, 2002) or "verify" in str(data.get("verify")) or "captcha" in str(data.get("captcha")):
                raise DouyinError("触发人机验证（验证码），请在设置中导入 Cookie 后重试", code="CAPTCHA", detail=str(data)[:500])
            raise DouyinError(f"接口返回异常状态: {msg}", code=f"STATUS_{status}", detail=str(data)[:500])
        return data

    def resolve_short_url(self, url: str) -> str:
        """解析 v.douyin.com 短链，返回主站 URL（https://www.douyin.com/...）。

        - 短链正常跳转到 www.iesdouyin.com/share/...（抖音官方分享落地页）：
          归一化为主站路径后返回（如 /share/user/x  -> /user/x）。
        - 若最终仍停留在 v.douyin.com 短链域名：说明跳转阶段被拦截（无 Cookie /
          风控），抛 SHORT_URL_BLOCKED。
        """
        logger.debug("短链解析开始: %s  cookie=%s", url, "有" if self.cookie else "无")
        try:
            resp = self.session.get(
                url,
                allow_redirects=True,
                timeout=config.get("timeout"),
                stream=True,
            )
            logger.debug(
                "短链响应: 最终URL=%s  HTTP=%d  redirects=%s",
                resp.url,
                resp.status_code,
                [h.url for h in resp.history] or "无",
            )
            resp.close()
            final = resp.url or url
        except requests.RequestException as exc:
            logger.warning("短链请求异常 %s: %s", url, exc)
            return url

        # 仍停留在短链域名 = 跳转被拦截（无 Cookie / 风控命中）
        if "v.douyin.com" in final:
            logger.warning("短链解析被拦截: %s -> %s", url, final)
            raise DouyinError(
                "短链解析被拦截（仍停留在短链页面）。请点击顶部「扫码登录」完成登录后重试",
                code="SHORT_URL_BLOCKED",
            )

        # iesdouyin.com 是官方分享落地域，把路径归一化为主站格式供后续解析
        final = final.replace("iesdouyin.com", "douyin.com")
        for prefix in ("/share/user/", "/share/video/", "/share/note/", "/share/collection/", "/share/mix/"):
            final = final.replace(prefix, prefix.replace("/share", "", 1))
        logger.info("短链解析成功: %s -> %s", url, final)
        return final

    # ---------- 链接解析 ----------

    def parse_link(self, text: str) -> ParseResult:
        """从文本中提取链接并解析为任务。"""
        link = self._extract_link(text)
        if not link:
            raise DouyinError("未找到有效的抖音链接", code="NO_LINK")
        if "v.douyin.com" in link or "iesdouyin.com" in link:
            link = self.resolve_short_url(link)
        return self._parse_real_url(link)

    @staticmethod
    def _extract_link(text: str) -> str:
        match = re.search(r"https?://[^\s\"'<>，。；、]+", text)
        if not match:
            return ""
        return match.group(0).rstrip(").,;!?】]）")

    def _parse_real_url(self, url: str) -> ParseResult:
        if "/user/" in url:
            sec_uid = self._extract_id(url, "/user/")
            if not sec_uid:
                raise DouyinError("无法从链接中解析用户 ID", code="BAD_LINK")
            return self.fetch_home(sec_uid)
        if "/video/" in url:
            aweme_id = self._extract_id(url, "/video/")
            if not aweme_id:
                raise DouyinError("无法从链接中解析视频 ID", code="BAD_LINK")
            return self.fetch_single(aweme_id)
        if "/note/" in url:
            aweme_id = self._extract_id(url, "/note/")
            if not aweme_id:
                raise DouyinError("无法从链接中解析图文 ID", code="BAD_LINK")
            return self.fetch_single(aweme_id)
        if "/collection/" in url or "/mix/" in url or "mix_id" in url:
            mix_id = self._extract_id(url, "/collection/") or self._extract_id(url, "/mix/")
            if not mix_id:
                raise DouyinError("无法从链接中解析合集 ID", code="BAD_LINK")
            return self.fetch_mix(mix_id)
        raise DouyinError(f"暂不支持的链接类型: {url[:80]}", code="UNSUPPORTED")

    @staticmethod
    def _extract_id(url: str, marker: str) -> str:
        idx = url.find(marker)
        if idx < 0:
            return ""
        tail = url[idx + len(marker):]
        return re.split(r"[/?&#]", tail)[0]

    # ---------- 数据获取 ----------

    def fetch_profile(self, sec_user_id: str, expect_nickname: str = "") -> dict:
        """读取账号资料：作品总数（aweme_count）、抖音号（unique_id）、昵称。

        走已签名的 /user/profile/other/ 轻量接口。返回 dict：
          {"ok": bool, "aweme_count": int|None, "unique_id": str, "nickname": str}
        ok=False 表示接口降级/读取失败/账号易主，调用方不应采信任何字段。

        关键假 0 识别：
        - user.nickname 为空/纯数字串 → 接口降级
        - user.nickname 与库中昵称完全无关（如"福宝"返回"W568486058aa"）
          → sec_uid 已易主或失效，该账号的数据不是目标账号的
        - aweme_count 字段缺失 → 降级
        作品被删除后"网端比本地少"是正常现象，绝不能用本地已下载数抬高总数。

        2026-12-14 起一并返回主页上能直接拿到的账号指标（同一个请求，不额外发请求）：
        follower_count（粉丝）、total_favorited（获赞）、ip_location（IP 属地，
        已去掉"IP属地："前缀）、uid（数字 ID，sec_uid 之外的第二标识）。
        这几项在网络降级/易主时不采信，统一给 None/""，调用方据此跳过写入。
        """

        def _fail(**extra) -> dict:
            """统一的失败/降级返回：字段齐全，调用方不必判断键是否存在。

            state 区分失败性质，调用方据此决定"稍后重试"还是"这个号已经没了"：
              ""        临时失败（限流/网络）——可重试
              "deleted" 账号已注销/封禁（user_deleted、special_state_info）
              "reset"   昵称被平台重置成数字ID（封禁回收后的残留状态）
            """
            out = {
                "ok": False, "aweme_count": None, "unique_id": "", "nickname": "",
                "unique_id_kind": "", "short_id": "",
                "follower_count": None, "total_favorited": None,
                "ip_location": "", "uid": "",
                "state": "", "state_msg": "",
            }
            out.update(extra)
            return out

        try:
            data = self._get_json("/user/profile/other/", {
                "sec_user_id": sec_user_id,
                "publish_video_strategy_type": 2,
            })
            if data.get("status_code") != 0:
                return _fail()
            user = data.get("user") or {}
            nickname = (user.get("nickname") or "").strip()
            # 注销/封禁信号（实测「小鱼吐泡泡」）：user_deleted=True 且
            # special_state_info 直接给出「账号已经注销」。这类号重试一万次也没用，
            # 必须与限流降级区分开，否则补全任务会把它永远留在"待补"里。
            special = user.get("special_state_info")
            special = special if isinstance(special, dict) else {}
            try:
                special_state = int(special.get("special_state") or 0)
            except (TypeError, ValueError):
                special_state = 0
            if user.get("user_deleted") or special_state:
                msg = str(special.get("title") or special.get("content") or "账号已注销")
                logger.info("账号已注销/封禁 %s：%s", sec_user_id[:12], msg)
                return _fail(state="deleted", state_msg=msg, nickname=nickname)
            # 降级响应：昵称缺失或纯数字串（如 W568486058aa 是随机串，非真昵称）。
            # 纯数字昵称 + 资料字段齐全 = 平台把昵称重置成了数字ID（封禁/回收残留），
            # 与"字段残缺的限流响应"不同，单独标 reset。
            if not nickname or nickname.isdigit():
                if nickname and len(user) > 20:
                    return _fail(state="reset", nickname=nickname)
                return _fail(nickname=nickname)
            # 昵称合理性：与实际昵称差异过大视为账号易主/失效
            if expect_nickname:
                expect = (expect_nickname or "").strip()
                # 允许后缀改名（"舒琳🪐" vs "舒琳🪐(10.17🎂)"）与前缀改名，
                # 但要求至少有一个 2 字以上的公共片段；纯 1 字不判定。
                import re
                def chunks(s: str) -> set[str]:
                    cleaned = re.sub(r"[^\w\u4e00-\u9fff]", "", s)
                    return {cleaned[i:i+2] for i in range(len(cleaned) - 1)} or {cleaned}
                # 占位昵称（"用户_xxxxxxxx"，从没成功解析过的账号）不是真实昵称，
                # 拿它做易主比对必然"不符"，会把刚收藏的新账号误判成失效账号。
                placeholder = expect.startswith("用户_")
                if (expect and not placeholder and expect != nickname
                        and not (chunks(expect) & chunks(nickname))):
                    logger.warning(
                        "作品总数读取：昵称不符（库=%r 网=%r），判定账号易主/失效 %s",
                        expect, nickname, sec_user_id[:12],
                    )
                    return _fail(nickname=nickname)
                if placeholder and expect != nickname:
                    logger.info("作品总数读取：库中昵称是占位名 %r，网端为 %r，按同一账号处理",
                                expect, nickname)
            if "aweme_count" not in user:
                return _fail(nickname=nickname)
            # IP 属地原样是 "IP属地：安徽"，入库前去掉前缀，只留地区名。
            ip_raw = str(user.get("ip_location") or "").strip()
            ip_clean = re.sub(r"^IP\s*属地\s*[:：]\s*", "", ip_raw).strip()
            # 抖音号有两种：自定义 unique_id（可含字母）与系统分配的 short_id（纯数字，
            # "0" 表示无）。主页上只有一个「抖音号」，设了自定义就用自定义，否则显示
            # 数字短ID。旧实现只读 unique_id，把「didiu笛笛」(short_id=60776249) 这类
            # 只设了数字短ID 的账号误判成"号主未设置"。
            unique_id = str(user.get("unique_id") or "").strip()
            short_id = str(user.get("short_id") or "").strip()
            if short_id in ("", "0"):
                short_id = ""
            display_id = unique_id or short_id
            id_kind = "custom" if unique_id else ("short" if short_id else "")
            return {
                "ok": True,
                "aweme_count": int(user.get("aweme_count") or 0),
                # unique_id 统一成"主页显示的那个抖音号"；来源见 unique_id_kind
                "unique_id": display_id,
                "unique_id_kind": id_kind,
                "short_id": short_id,
                "nickname": nickname,
                # 降级保护：拿不到就给 None，绝不写 0（0 粉丝和"没取到"是两回事）
                "follower_count": (int(user["follower_count"])
                                   if user.get("follower_count") is not None else None),
                "total_favorited": (int(user["total_favorited"])
                                    if user.get("total_favorited") is not None else None),
                "ip_location": ip_clean,
                "uid": str(user.get("uid") or "").strip(),
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取账号资料失败 %s: %s", sec_user_id[:12], exc)
            return _fail()

    def fetch_profile_count(self, sec_user_id: str, expect_nickname: str = "") -> int | None:
        """读取账号当前真实作品总数（aweme_count）；降级/失败/易主返回 None。

        兼容旧调用，内部复用 fetch_profile()，与抖音号补全共用同一套降级判定。
        """
        info = self.fetch_profile(sec_user_id, expect_nickname)
        return info["aweme_count"] if info["ok"] else None

    def fetch_home(self, sec_user_id: str, max_cursor: int = 0, limit: int | None = None,
                   probe_size: bool = True, stop_on_seen: set[str] | None = None,
                   max_pages: int = 0, want_ids: set[str] | None = None,
                   empty_stop: int = 0, time_budget: float = 0.0,
                   expected_total: int = 0) -> ParseResult:
        """获取用户主页全部作品（分页拉取）。

        抖音在风控/登录态失效时会返回三种"假成功"响应：
        - {"status_code":0}（17 字节，既无 aweme_list 也无 has_more）
        - {"status_code":0,"aweme_list":[],"has_more":1,"not_login_module":{...}}
        - {"status_code":0,"aweme_list":null,...}
        旧逻辑把缺失 has_more 的响应当成"没有更多了"，把首页条数（甚至 0）
        当作作品总数写回账号库。现在统一按降级空页处理：保留上一页游标与
        has_more，指数退避重试；仍失败则标记 incomplete=True，由调用方保留
        历史总数，绝不用 0/6 这种截断值覆盖。

        另有一类合法空页：aweme_list 为空但 max_cursor 正常推进、has_more=1，
        这是作品不可见/已删除时的正常分页，必须继续翻；只有游标卡住或字段
        缺失才算降级。两类空页分开计数，避免主页只拉到一部分就提前结束。

        ``stop_on_seen``：增量模式。传入已见作品 id 集合，当某一页的作品**全部**
        已在集合里时就停——更早的只会更旧，继续翻纯属浪费请求。这比"最多翻 N 页"
        安全：正常账号 1 页收工，某天爆发更 30 条会自动多翻一页，首次/长期未检测
        的账号依然一路翻到底，不会漏。停下时置 ``stopped_early=True``，
        与"真拉完"（has_more=False）区分开。

        ``max_pages``：硬性页数上限，0 表示不限制。仅用于"分批续拉"场景。

        ``want_ids`` / ``empty_stop``：定向刷新模式（只为主页里的某几条作品补直链）。
        集齐 ``want_ids`` 就停，不必为了 3 条直链把整个账号翻到底；连续
        ``empty_stop`` 页合法空页也停，剩下没找到的由调用方走详情接口兜底。
        这两个参数只影响"何时停"，不影响任何计数与缓存判据。

        ``time_budget``：单次拉取的墙钟上限（秒），0 表示不限制。给风控兜底——
        实测过同一账号被空页一路带到 2022 年、连发 250+ 次 /aweme/post/，
        页数上限按条数算不出来，只有时间能兜住。

        ``expected_total``：网端作品总数（profile 的 aweme_count 或账号库上次值）。
        给了就按"取满即停"走：去重后条数达到该值就不再往下翻。它同时是空尾判定的
        依据——条数明显不足时不会被"平均每页条数低"误判成翻到底（见下方空尾判定）。
        """
        count = 18
        started_at = time.time()
        found_ids: set[str] = set()
        result = ParseResult(
            item_type=ItemType.HOME_POSTS,
            key=sec_user_id,
            max_cursor=max_cursor,
            has_more=True,
        )
        # 空页/降级响应重试参数：2s -> 5s -> 10s -> 20s
        max_empty_retries = 4
        empty_wait = 2.0
        empty_backoff = 2.5
        empty_wait_cap = 20.0
        empty_retries = 0
        # 合法空页（有 aweme_list 字段、游标前进、has_more=1）不是风控降级：
        # 抖音在作品不可见/已删除时会返回空列表但仍推进游标，这种页必须继续翻。
        # 只在连续空页过多时用较高上限兜底，避免无限翻页。
        max_soft_empty_pages = 60
        soft_empty_streak = 0
        # 稀疏账号判定用的两个计数（2026-12-14 新增，见下方空尾判定）。
        # pages_with_data：真正返回作品的页数；empty_streak：连续无作品页数
        # （合法空页与重试后的降级空响应都算）。
        pages_with_data = 0
        empty_streak = 0
        cur_cursor = max_cursor
        pages_fetched = 0

        # 分页拉全量（首页与后续页用同一套判定，避免首页降级被当成正常结果）
        while True:
            if time_budget and time.time() - started_at > time_budget:
                result.incomplete = True
                result.has_more = True
                logger.warning(
                    "主页拉取超过 %.0fs 时间预算（已 %d 页 / %d 条），停止翻页",
                    time_budget, pages_fetched, len(result.videos),
                )
                break
            if pages_fetched and getattr(self, "_page_pacer", None) is not None:
                # 页与页之间也要走人类节奏。原来只有进入本函数前节流一次，
                # 内部仍是 0.5s 一页——实测出现过 1 秒 1 次、连发 88 次的情况。
                self._page_pacer()
            # 空尾判定（2026-12-14 修订）。旧口径是"翻过 10 页且平均不足 7 条/页
            # 就判空尾"，它误伤了"平台每页本来就只给 9 条、中间还夹几页空/降级响应"
            # 的账号：实测账号「0 0」(aweme_count=160) 每页 9 条，第 10 页累计 60 条
            # (60/10=6.0) 即被判"进入空尾"，用户看到的现象就是"网端 160 只拉到 60"。
            # 真正的空尾特征是**连续多页毫无数据**，而不是平均条数低——稀疏账号的
            # 有效页产出依然正常（9 条/页），只是夹了空页把平均值拉下去。故改为：
            # 连续空页 >= 10，或累计条数平均不到 2 条/页（零星残页），才认定翻到底。
            if pages_fetched >= 10:
                sparse_tail = (
                    empty_streak >= 10
                    or len(found_ids) < pages_fetched * 2
                )
                if sparse_tail:
                    result.incomplete = True
                    result.has_more = True
                    # tail_exhausted 与 incomplete 的区别：前者是"平台在这个位置不给
                    # 数据了"，后者还可能是限流截断。调用方按"本次是否比上次多"再判
                    # 一次，才不会把已经拉到的账号永远当"未拉完"反复重翻。
                    result.tail_exhausted = True
                    logger.warning(
                        "主页翻到第 %d 页累计 %d 条（有效页 %d、连续空页 %d），"
                        "判定进入空尾，停止翻页",
                        pages_fetched, len(result.videos), pages_with_data, empty_streak,
                    )
                    break
            # 极端兜底：有效页极少却一直 has_more，防止被空页带到几年前的远古区间。
            # 原来的"平均 < 7 条/页"在这里兼任页数上限，改判据后必须单独兜一层。
            # 48 页 × 正常 18 条/页 = 864 条，覆盖库内最大账号（727 条）；稀疏号
            # 9 条/页 × 48 = 432 条，也够用，同时不至于为"平台只给前几页"的账号
            # 空耗上百次请求。
            if pages_fetched >= 48:
                result.incomplete = True
                result.has_more = True
                result.tail_exhausted = True
                logger.warning(
                    "主页翻到第 %d 页仍未到底（累计 %d 条），触及页数上限，停止翻页",
                    pages_fetched, len(result.videos),
                )
                break
            cursor_before = cur_cursor
            data = self._get_json("/aweme/post/", {
                "sec_user_id": sec_user_id,
                "max_cursor": cur_cursor,
                "count": count,
            })
            pages_fetched += 1
            raw_list = data.get("aweme_list")
            # 字段缺失或显式 null 都是降级响应：没有 aweme_list 不能证明"没有作品"
            degraded = raw_list is None
            aweme_list = raw_list or []

            if not result.nickname and aweme_list:
                result.nickname = (aweme_list[0].get("author") or {}).get("nickname", "")

            # 「需登录」引导：aweme_list 为空但带 not_login_module.guide_login_tip_exist
            # （典型 504 字节响应）。这不是限流降级——游客态下该账号作品就是不给，
            # 退避重试再多也只会拿到 17 字节的 {"status_code":0}，白等 40 秒。
            # 标记 login_required 让上层直接提示"重新扫码登录"。
            if (not degraded and not aweme_list
                    and (data.get("not_login_module") or {}).get("guide_login_tip_exist")):
                result.login_required = True
                result.has_more = False
                if result.videos:
                    result.incomplete = True  # 拉到一半被拦，保留已拉到的
                logger.warning(
                    "账号 %s 主页返回「需登录」引导（guide_login_tip_exist=true），"
                    "当前 Cookie 未登录/已失效，作品不可见", sec_user_id[:12],
                )
                break

            if degraded:
                logger.warning(
                    "主页响应降级（无 aweme_list），游标=%s，当前已拉 %d 条",
                    cur_cursor, len(result.videos),
                )
            else:
                # 只有响应完整时才允许更新游标与 has_more；
                # 降级响应不带这两个字段，覆盖会把游标打回 0 并误判为拉完。
                if "max_cursor" in data:
                    result.max_cursor = data.get("max_cursor") or 0
                if "has_more" in data:
                    result.has_more = bool(data.get("has_more"))
                cur_cursor = result.max_cursor

            if aweme_list:
                # 去重后的真实条数：置顶/重复返回会让 len(videos) 虚高，
                # 判断"是否取满网端总数"必须按 id 去重。
                found_ids.update(str((v or {}).get("aweme_id") or "") for v in aweme_list)
                found_ids.discard("")

            result.videos.extend(
                self._to_video_item(v, probe_size=probe_size) for v in aweme_list if v
            )

            # 取满即停：网端总数已知（profile aweme_count 或账号库上次值）时，
            # 去重条数达到该值就没必要再往下翻——这类账号 has_more 常年为 1，
            # 一直翻只会多打几十次请求。
            if expected_total >= 20 and len(found_ids) >= expected_total:
                result.has_more = True
                logger.info(
                    "主页已取满网端作品总数 %d 条（%d 页，去重后 %d 条），停止翻页",
                    expected_total, pages_fetched, len(found_ids),
                )
                break

            # 定向刷新：需要补链的作品都出现了，停止翻页（不再为 3 条直链扫全量）
            if want_ids and aweme_list:
                if want_ids.issubset(found_ids):
                    result.stopped_early = True
                    result.has_more = True
                    logger.debug(
                        "主页定向刷新：%d 条目标全部命中（%d 页，累计 %d 条）",
                        len(want_ids), pages_fetched, len(result.videos),
                    )
                    break

            # 增量模式：整页都是见过的作品 → 更早的只会更旧，直接停。
            # 注意只判"整页无新"，单条新作品就继续翻，避免置顶/删除导致漏抓。
            if stop_on_seen and aweme_list:
                page_ids = {str((v or {}).get("aweme_id") or "") for v in aweme_list}
                page_ids.discard("")
                if page_ids and page_ids.issubset(stop_on_seen):
                    result.stopped_early = True
                    result.has_more = True
                    logger.debug(
                        "主页增量停止：本页 %d 条全部已见（游标=%s，累计 %d 条）",
                        len(page_ids), cur_cursor, len(result.videos),
                    )
                    break

            if max_pages and pages_fetched >= max_pages:
                # 硬上限：留游标给下一次续拉，标记未拉完而不是拉完
                result.incomplete = True
                result.has_more = True
                break

            if aweme_list:
                # 本页有数据：空页计数清零，按常规 0.5s 间隔继续翻页
                empty_retries = 0
                soft_empty_streak = 0
                pages_with_data += 1
                empty_streak = 0
            elif not degraded and not result.has_more:
                # 完整响应 + 空列表 + has_more=false：接口明确没有更多，正常结束
                break
            elif degraded or cur_cursor == cursor_before:
                # 真降级（无 aweme_list）或空页但游标卡住：退避后重试同一游标。
                # 只有这一类才计入重试上限，不能把"拉到一半"误判为拉完。
                empty_retries += 1
                empty_streak += 1
                if empty_retries >= max_empty_retries:
                    result.incomplete = True
                    result.has_more = False
                    logger.warning(
                        "主页连续 %d 次空响应/降级响应（游标=%s），已达重试上限，"
                        "标记未拉完（当前 %d 条）",
                        empty_retries, cur_cursor, len(result.videos),
                    )
                    break
                wait = min(empty_wait * (empty_backoff ** (empty_retries - 1)), empty_wait_cap)
                logger.info(
                    "主页空/降级响应（第 %d 次），%.1fs 后重试游标=%s（当前 %d 条）",
                    empty_retries, wait, cur_cursor, len(result.videos),
                )
                time.sleep(wait)
                continue
            else:
                # 合法空页：aweme_list 为空但 max_cursor 正常前进、has_more=1。
                # 抖音对不可见/已删除作品会这样返回，必须继续翻页；旧逻辑把它
                # 当成降级，连续 4 页就提前结束，导致主页作品只拉到一部分。
                soft_empty_streak += 1
                empty_retries = 0
                empty_streak += 1
                result.soft_empty_pages = soft_empty_streak
                if empty_stop and soft_empty_streak >= empty_stop:
                    # 定向刷新不需要把空页扫到底：没命中的目标交给详情接口，
                    # 比再发几十次主页请求划算得多。
                    # 必须标 stopped_early：这一页为止并不是"主页到底"，只是
                    # 定向提前收工。漏标会让这 N 条被当成完整列表写进缓存，
                    # 视频库拿去核对时把本地作品整批误判"网端失效"。
                    result.stopped_early = True
                    logger.debug(
                        "主页定向刷新：连续 %d 页空页，已收 %d 条，停止翻页",
                        soft_empty_streak, len(result.videos),
                    )
                    break
                if soft_empty_streak >= max_soft_empty_pages:
                    result.incomplete = True
                    result.has_more = False
                    logger.warning(
                        "主页连续 %d 页合法空列表（游标=%s），防止无限翻页提前结束"
                        "（当前 %d 条）",
                        soft_empty_streak, cur_cursor, len(result.videos),
                    )
                    break
                logger.debug(
                    "主页合法空页（第 %d 页），游标推进至 %s，继续翻页（当前 %d 条）",
                    soft_empty_streak, cur_cursor, len(result.videos),
                )
                time.sleep(0.5)
                continue

            if not result.has_more:
                break
            if limit is not None and len(result.videos) >= limit:
                break
            time.sleep(0.5)
        return result

    def fetch_mix(self, mix_id: str) -> ParseResult:
        """获取合集全部视频。"""
        count = 20
        max_cursor = 0
        params = {"mix_id": mix_id, "max_cursor": max_cursor, "count": count}
        data = self._get_json("/mix/aweme/", params)

        aweme_list = data.get("aweme_list") or []
        result = ParseResult(item_type=ItemType.MIX, key=mix_id, max_cursor=data.get("max_cursor", 0), has_more=bool(data.get("has_more")))
        if aweme_list:
            result.description = (aweme_list[0].get("mix_info") or {}).get("mix_name", "") or (data.get("mix_info") or {}).get("mix_name", "")
            if not result.description:
                result.description = (aweme_list[0].get("author") or {}).get("nickname", "")
        result.videos = [self._to_video_item(v) for v in aweme_list if v]

        while result.has_more:
            page_params = {"mix_id": mix_id, "max_cursor": result.max_cursor, "count": count}
            data = self._get_json("/mix/aweme/", page_params)
            more = data.get("aweme_list") or []
            result.videos.extend(self._to_video_item(v) for v in more if v)
            result.max_cursor = data.get("max_cursor", 0)
            result.has_more = bool(data.get("has_more"))
            if not more:
                break
            time.sleep(0.5)
        return result

    def fetch_single(self, aweme_id: str) -> ParseResult:
        """获取单个视频信息。"""
        params = {"aweme_id": aweme_id}
        data = self._get_json("/aweme/detail/", params)
        aweme = data.get("aweme_detail") or {}
        if not aweme:
            # 平台明确给了 filter_detail（如 status_self_see / 已删除）才算真失效；
            # 否则只是一次坏响应，不能据此把作品永久剔除。
            filt = data.get("filter_detail") or {}
            msg = str(filt.get("detail_msg") or "")
            reason = str(filt.get("filter_reason") or "")
            # filter_detail 本身带 aweme_id 就已经是"平台过滤"的确证：真实响应长这样
            # {"aweme_detail":null,"filter_detail":{"aweme_id":"...","filter_reason":""}}
            # filter_reason 为空只表示平台没给原因，不代表这次请求失败。只认 msg/reason
            # 有文字会把私密/仅自己可见的作品误判成 BAD_RESPONSE，于是永远下不了、
            # 也永远不被标记跳过，账号库的「新作品」就一直挂着。
            if filt.get("aweme_id") or msg or reason:
                raise DouyinError(
                    msg or reason or "作品不可观看（私密/仅自己可见）", code="NOT_FOUND"
                )
            raise DouyinError("接口未返回作品详情", code="BAD_RESPONSE")
        result = ParseResult(item_type=ItemType.SINGLE, key=aweme_id)
        item = self._to_video_item(aweme)
        result.nickname = item.author
        result.description = item.title
        result.videos = [item]
        return result

    # ---------- 数据转换 ----------

    def _to_video_item(self, aweme: dict, probe_size: bool = True) -> VideoItem:
        aweme_id = str(aweme.get("aweme_id") or "")
        desc = (aweme.get("desc") or "").strip() or "无标题"
        author = (aweme.get("author") or {}).get("nickname", "")
        url = self._get_play_url(aweme)
        cover = ""
        video = aweme.get("video") or {}
        cover_info = video.get("cover") or {}
        if cover_info.get("url_list"):
            cover = cover_info["url_list"][0]
        duration = int(video.get("duration", 0) or 0) // 1000
        size = 0
        if url and probe_size:
            try:
                head = self.session.head(url, allow_redirects=True, timeout=15)
                size = int(head.headers.get("Content-Length", 0) or 0)
            except Exception:
                size = 0
        return VideoItem(
            aweme_id=aweme_id,
            title=desc,
            author=author,
            url=url,
            cover_url=cover,
            create_time=int(aweme.get("create_time", 0) or 0),
            size=size,
            duration=duration,
            # 图文/静态照片配音频：只有 images 非空才明确标记。
            # url_checked 只在图文时置 True（图文确实没有视频直链）；
            # 普通视频接口暂时没给直链 ≠ "确认无直链"，必须留给补链流程，
            # 否则整批新作品会被当成图文过滤掉。
            is_image_post=bool(aweme.get("images")),
            url_checked=bool(aweme.get("images")),
        )

    def _get_play_url(self, aweme: dict) -> str:
        """提取无水印播放地址：优先 play_addr，回退 download_addr。"""
        video = aweme.get("video") or {}
        # 优先取 play_addr
        for key in ("play_addr", "download_addr"):
            addr = video.get(key) or {}
            url_list = addr.get("url_list") or []
            if not url_list:
                continue
            for raw in url_list:
                url = raw
                # 无水印：playwm -> play
                url = url.replace("playwm", "play")
                # 去掉 url 中的无效符号（部分地址带 \\ 前缀或 \u0026）
                url = url.replace("\\u0026", "&").replace("\\/", "/")
                if url.startswith("//"):
                    url = "https:" + url
                return url
        # 备用：bit_rate 里取 play_addr
        for bit in video.get("bit_rate") or []:
            addr = bit.get("play_addr") or {}
            url_list = addr.get("url_list") or []
            if url_list:
                return url_list[0].replace("playwm", "play")
        # 图文：images 无视频
        return ""


client_factory = DouyinClient
