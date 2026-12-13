# -*- coding: utf-8 -*-
"""统一 HTTP 会话层：浏览器级传输指纹 + 全进程单一身份。

为什么需要这一层（2026-12-12 实测结论）：

1. ``requests`` 走 OpenSSL + HTTP/1.1，TLS 指纹（JA3/JA4）与真实 Chrome 完全不同。
   抖音对 ``/aweme/post/`` 的定向拒绝（HTTP 444）用参数、Cookie、签名都解释不通——
   同一时刻详情接口 22 次全 200，只有主页列表被拒，剩下的差异就在传输层。
   ``curl_cffi`` 走 libcurl-impersonate，能复刻 Chrome 的 TLS / HTTP2 / HTTP3 指纹。
2. 身份必须自洽。下载器过去用 ``User-Agent: Mozilla/5.0``，同一个 IP 下并排出现
   「完整 Chrome UA」和「Mozilla/5.0」两种身份，是最容易被抓的矛盾。
3. 中文路径下 libcurl 加载 CA 证书会失败（``curl: (77) error adding trust anchors``），
   因为路径里有非 ASCII 字符。这里启动时把证书复制到纯 ASCII 临时路径。
4. ``curl_cffi`` 缺失时回退 ``requests``：功能不变、指纹退化，日志里明说，不让打包
   或环境问题变成启动失败。

对外只暴露 ``HttpSession``，异常统一抛 ``requests.RequestException``，
这样上层 ``except requests.RequestException`` 的老代码一行都不用改。
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile

import requests

logger = logging.getLogger(__name__)

# 选 chrome152 而不是 chrome：
# - impersonate="chrome" 在 curl_cffi 0.17 里映射到 **macOS + Chrome 154**，
#   与 Windows 登录态（pc_libra_divert=Windows / os_name=Windows）直接矛盾；
# - chrome152 是本机支持的、Windows + HTTP/3 的最新目标。
# UA 必须与 impersonate 的版本号严格一致，否则 TLS 指纹与声明身份又打架。
IMPERSONATE = "chrome152"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)
BROWSER_VERSION = "152.0.0.0"
SEC_CH_UA = '"Chromium";v="152", "Not?A_Brand";v="24", "Google Chrome";v="152"'

# XHR 请求的默认头（真实浏览器发 fetch/XHR 时就是这一组）
DEFAULT_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Sec-Ch-Ua": SEC_CH_UA,
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "Origin": "https://www.douyin.com",
    "Referer": "https://www.douyin.com/",
}

_CA_NAME = "douyin_ca.pem"

_backend_logged = False


def _log_backend_once(backend: str) -> None:
    """把"当前用的是哪种指纹"记一次日志。

    排查风控时第一个要确认的就是这条：如果这里显示 requests 回退模式，
    说明 curl_cffi 没生效（多半是打包漏了 _wrapper.pyd），参数调得再对也没用。
    """
    global _backend_logged
    if _backend_logged:
        return
    _backend_logged = True
    if backend.startswith("curl_cffi"):
        logger.info("HTTP 指纹：%s（TLS / HTTP2 / HTTP3 与浏览器一致）", backend)
    else:
        logger.warning(
            "HTTP 指纹：requests 回退模式 —— curl_cffi 未生效，传输层仍是 Python 特征，"
            "风控概率明显更高"
        )


def ascii_ca_bundle() -> str | None:
    """把 certifi 的 CA 包复制到纯 ASCII 路径并返回。

    libcurl 用 ``CURLOPT_CAINFO`` 打开证书文件时，若路径含非 ASCII 字符
    （本项目常放在 ``D:\\Work Buddy-AI\\cn\\下载器项目\\...``），会直接报
    ``curl: (77) error adding trust anchors``，请求全部失败。复制到系统临时目录
    即可绕开；按大小判等，证书升级后自动重拷。
    """
    try:
        import certifi

        src = certifi.where()
    except Exception:  # noqa: BLE001
        return None
    dst = os.path.join(tempfile.gettempdir(), _CA_NAME)
    try:
        if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(src):
            shutil.copyfile(src, dst)
        return dst
    except OSError as exc:
        logger.warning("CA 证书复制失败（将退回系统默认校验）: %s", exc)
        return None


class HttpSession:
    """带浏览器传输指纹的会话。

    与 ``requests.Session`` 的区别只有三点：TLS/h2 指纹、Cookie 走 jar 自动吸收
    ``Set-Cookie``、异常统一。其余用法保持一致（``.get()`` / ``.headers``）。
    """

    def __init__(
        self,
        cookie: str = "",
        timeout: float = 15.0,
        impersonate: str = IMPERSONATE,
    ) -> None:
        self.timeout = timeout
        self.headers: dict[str, str] = dict(DEFAULT_HEADERS)
        self.backend = "requests"
        self._cffi = None
        self._verify: str | bool = True

        # import curl_cffi 时会执行 curl.py 里的 _default_cacert()，它调
        # ssl.get_default_verify_paths()；PyInstaller 冻结环境里这一步会抛
        # "returned a result with an error set"（打包版 OpenSSL 拿不到默认
        # 证书路径），于是整个 curl_cffi 被判为不可用、静默回退 requests。
        # 提前把证书复制到 ASCII 路径并写进环境变量：_default_cacert() 第 1 步
        # 就直接返回该文件，不会再去碰那个会抛错的函数。
        _ca = ascii_ca_bundle()
        if _ca:
            os.environ["CURL_CA_BUNDLE"] = _ca
            os.environ["SSL_CERT_FILE"] = _ca

        try:
            from curl_cffi import requests as cffi_requests

            self._cffi = cffi_requests
            self._session = cffi_requests.Session(impersonate=impersonate)
            self.backend = f"curl_cffi/{impersonate}"
            self._verify = _ca or True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "curl_cffi 不可用（%s），退回 requests：功能正常但 TLS 指纹仍是 Python 的，"
                "风控概率高于指纹模拟模式",
                exc,
            )
            self._session = requests.Session()
            self._verify = True

        if cookie:
            self.set_cookie_string(cookie)
        _log_backend_once(self.backend)

    # ---------- Cookie ----------

    def set_cookie_string(self, cookie: str) -> None:
        """把 ``k=v; k2=v2`` 写入 jar（归属 .douyin.com 域）。"""
        self._session.cookies.clear()
        for part in (cookie or "").split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            k, _, v = part.partition("=")
            self.set_cookie(k.strip(), v.strip())

    def set_cookie(self, name: str, value: str) -> None:
        try:
            if self._cffi is not None:
                self._session.cookies.set(name, value, domain=".douyin.com")
            else:
                self._session.cookies.set(name, value, domain=".douyin.com")
        except Exception:  # noqa: BLE001
            # 某些实现不接受 domain 关键字：退回先 set 再改 domain 的写法
            try:
                self._session.cookies.set(name, value)
                for ck in self._session.cookies:
                    if ck.name == name:
                        ck.domain = ".douyin.com"
            except Exception as exc:  # noqa: BLE001
                logger.debug("设置 cookie %s 失败: %s", name, exc)

    def get_cookie(self, name: str) -> str:
        try:
            return str(self._session.cookies.get(name) or "")
        except Exception:  # noqa: BLE001
            return ""

    def cookie_dict(self) -> dict[str, str]:
        try:
            return {str(k): str(v) for k, v in dict(self._session.cookies).items()}
        except Exception:  # noqa: BLE001
            return {}

    def cookie_header(self) -> str:
        """导出 ``k=v; k2=v2``，供签名模块使用。顺序与 jar 内一致。"""
        return "; ".join(f"{k}={v}" for k, v in self.cookie_dict().items())

    # ---------- 请求 ----------

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        stream: bool = False,
        allow_redirects: bool = True,
    ):
        merged = dict(self.headers)
        if headers:
            merged.update(headers)
        kwargs = {
            "headers": merged,
            "timeout": timeout or self.timeout,
            "stream": stream,
            "allow_redirects": allow_redirects,
        }
        if self._cffi is not None:
            kwargs["verify"] = self._verify
            try:
                return self._session.get(url, **kwargs)
            except self._cffi.RequestsError as exc:
                raise requests.RequestException(str(exc)) from exc
        try:
            return self._session.get(url, **kwargs)
        except requests.RequestException:
            raise

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:  # noqa: BLE001
            pass


def session_for_download(timeout: float = 30.0) -> HttpSession:
    """下载 CDN 直链专用的会话：同一份 UA / 指纹，但不带 douyin Cookie。

    真实浏览器拉视频是独立的 media 请求，不携带站点 Cookie；带上去反而异常。
    """
    return HttpSession(cookie="", timeout=timeout)
