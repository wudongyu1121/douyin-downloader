# -*- coding: utf-8 -*-
"""抖音 Web 端签名（A-Bogus + x-secsdk-web-signature）。

- A-Bogus：改编自 Evil0ctal/Douyin_TikTok_Download_API（bdms v1.0.1.19-fix.01 逆向），
  SM3 双哈希 + 自定义 RC4 + s4 自定义 Base64，输出 192 字符签名。
- x-secsdk-web-signature：bdms 的 webSignUrl 注册函数，纯函数
  md5(f"{uifid}_{timestamp}_{SALT}_{query}")，SALT 取自
  runtime_bundler_34.js（@byted/secsdk-strategy v1.0.40）。

抖音核心 Web 接口（/aweme/v1/web/aweme/post/ 等）2026-09 起同时校验
a_bogus 与 x-secsdk-web-signature，X-Bogus 已不足以通过风控。
"""

from __future__ import annotations

from .aBogus import ABogus
from .websign import (
    SIGNATURE_PARAM,
    encode_pairs,
    pick_uifid,
    sign as sign_web,
)

__all__ = ["DouyinSigner", "pick_uifid", "encode_pairs"]

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)


class DouyinSigner:
    """抖音 Web 双签名器。

    - user_agent 必须与请求实际发送的 UA 一致（a_bogus 的摘要链绑定 UA）
    - browser_info 为浏览器几何信息串，需与 query 中 screen_width/height
      等字段口径一致；服务端接受非精确值（自洽即可）
    """

    def __init__(self, user_agent: str = _DEFAULT_USER_AGENT,
                 browser_info: str = "") -> None:
        self.user_agent = user_agent
        self._abogus = ABogus(
            user_agent,
            # 几何串默认值与 query 的 screen_width/height 同口径（1920x1080）；
            # 调用方传入真实指纹时以传入值为准，避免签名与参数互相矛盾。
            browser_info=browser_info or "1920|1040|1920|1080|1920|1920|1920|1080|Win32",
        )

    def sign(
        self,
        pairs: list[tuple[str, str]],
        uifid: str,
        *,
        timestamp: int | None = None,
    ) -> tuple[str, str, dict[str, str]]:
        """对参数列表依次生成 a_bogus 与 x-secsdk-web-signature。

        Returns:
            (query, signature, headers)
            - query: 含 a_bogus / uifid / timestamp / x-secsdk-web-signature
              的完整查询串（已按 URLSearchParams 规则编码）
            - signature: 32 位 hex
            - headers: 含 x-secsdk-web-expire
        """
        encoded = encode_pairs(pairs)
        ab_value = self._abogus.get_value(encoded)
        pairs_with_ab = list(pairs) + [("a_bogus", ab_value)]
        return sign_web(pairs_with_ab, uifid, timestamp=timestamp)


# 兼容旧引用：外部统一走 DouyinSigner
XBogus = DouyinSigner
