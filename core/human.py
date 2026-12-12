# -*- coding: utf-8 -*-
"""人类行为节奏模型：重尾间隔 + 昼夜节律。

机器流量的破绽不在「快」，而在「均匀」和「从不休息」：

- 固定区间 ``uniform(2, 4)`` 是矩形分布。真实操作是重尾的——多数间隔很短，
  偶尔发呆十几秒。矩形分布在统计上一眼就是脚本，均匀分布比快更可疑。
- 7×24 匀速跑，真人只在活跃时段出现。凌晨 3 点和晚上 8 点用同一个速率，
  等于自报「我不睡觉」。

这里只提供纯函数，是否使用由调用方决定（用户手动操作不应被节律拖慢）。
"""

from __future__ import annotations

import math
import random
import time

# 每小时的活跃倍率（1.0 = 正常，越小越不活跃）。
# 依据国内短视频常见使用曲线：7-9 点起量、午间小高峰、19-23 点绝对高峰、2-6 点几乎无人。
_HOUR_FACTOR = (
    0.12, 0.06, 0.04, 0.04, 0.05, 0.10,   # 00-05
    0.25, 0.50, 0.75, 0.90, 1.00, 1.05,   # 06-11
    0.95, 0.85, 0.80, 0.85, 0.90, 1.00,   # 12-17
    1.10, 1.25, 1.25, 1.20, 1.00, 0.55,   # 18-23
)

# 夜间间隔最多放大到这个倍数，避免一次刷新被拖成几十小时
_MAX_STRETCH = 25.0


def human_delay(median: float, sigma: float = 0.55, cap: float = 6.0) -> float:
    """对数正态间隔（秒）。

    ``median`` 是分布中位数，不是平均值；``sigma`` 越大尾巴越长。
    默认 0.55 时约 68% 落在 0.57x~1.75x，偶发 3x 以上的「走神」停顿。
    """
    if median <= 0:
        return 0.0
    value = random.lognormvariate(math.log(median), sigma)
    lo = median * 0.35
    hi = median * cap
    # 越界用反射而不是硬截断：直接 clip 会把所有越界样本堆在下界上
    # （实测 4000 次里有 121 次恰好在 1.05s），本身又成了新的固定档位。
    if value < lo:
        value = lo + (lo - value)
    elif value > hi:
        value = hi - (value - hi)
    return float(min(max(value, lo), hi))


def hour_factor(ts: float | None = None) -> float:
    """当前小时的活跃倍率（0.04~1.25）。"""
    hour = time.localtime(ts if ts is not None else time.time()).tm_hour
    return _HOUR_FACTOR[hour % 24]


def night_rest(ts: float | None = None) -> bool:
    """是否处于该睡觉的时段（凌晨 1-6 点）。后台自动任务应暂停或降频。"""
    hour = time.localtime(ts if ts is not None else time.time()).tm_hour
    return 1 <= hour <= 6


def paced_delay(
    median: float,
    respect_hours: bool = True,
    sigma: float = 0.55,
    cap: float = 6.0,
) -> float:
    """带昼夜节律的间隔：夜间把间隔拉长（最多 25 倍），白天保持原样。

    ``respect_hours=False`` 用于用户手动触发的操作——人在现场时不该被节律拖慢。
    """
    delay = human_delay(median, sigma=sigma, cap=cap)
    if not respect_hours:
        return delay
    factor = hour_factor()
    if factor < 1.0:
        delay = min(delay / max(factor, 0.04), median * _MAX_STRETCH)
    return delay


def session_plan(rng: random.Random | None = None) -> tuple[int, float]:
    """一次后台刷新会话的规模：返回（账号数, 会话时长上限秒）。

    真浏览不会一次翻完 200 个账号。一批 8~15 个、20~40 分钟收工，
    批与批之间休息，比「11 分钟连刷 218 个」自然得多。
    """
    r = rng or random
    return r.randint(8, 15), r.uniform(20 * 60, 40 * 60)


def rest_gap(rng: random.Random | None = None) -> float:
    """两批之间的休息时长（秒）：30~90 分钟。"""
    r = rng or random
    return r.uniform(30 * 60, 90 * 60)


def seconds_until(hour: int = 7, minute: int = 0) -> float:
    """距离下一个 ``hour:minute`` 还有多少秒（已过则算明天）。"""
    now = time.time()
    lt = time.localtime(now)
    target = time.mktime(
        (lt.tm_year, lt.tm_mon, lt.tm_mday, hour, minute, 0, 0, 0, -1)
    )
    if target <= now:
        target += 86400
    return max(target - now, 60.0)
