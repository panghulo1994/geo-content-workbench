"""发布后可见度观测点的唯一口径：节点定义、窗口容差、分层分桶。

为什么单独一个模块
------------------
2026-09-18 盘查发现：复测计划把 ``retest_interval`` 写进了子任务 metadata，但
**全仓没有任何地方读它** —— D0/D7/D14/D30 的结果混在同一个池子里算命中率，
把「发布当天、索引结构上还不可能建立」的 D0 一起摊进了分母。度量口径必须有
一个所有读侧共用的定义，否则每个读侧都会各自拍一套。

节点为什么全取 7 的倍数
----------------------
D7 / D14 / D28 都是 7 的倍数 ⇒ 每个观测点都落在**该作品发布日的同一个周几**，
三个点等距（7/14 天），跨作品横向比较时不会掺入周内流量波动。D30 不是
（30 = 4 周 + 2 天），会让第三个点漂到另一个周几、且 D14→D30 间隔变成 16 天。
2026-09-18 起新建计划用 D28；**历史上已排期的 D30 计划保持原样不动**，因此
分析一律按 ``measured_age_days`` 实测天数分桶，不按节点标签（``age_bucket``）。

窗口容差
--------
观测点到期当天没跑到就永久作废，是 2026-09-14 那 107 条
``expired_window_missed`` 的真实死因（机器睡眠、人在忙都会毁掉一个观测点）。
现在给每个节点 ``WINDOW_TOLERANCE_DAYS`` 天容差：容差内跑到仍然有效，
并把真实年龄记进 ``measured_age_days``，用实测天数补回精度损失。

D0 的定位
---------
D0 = 发布当天。此刻搜索引擎索引与模型联网检索都还不可能覆盖这篇新内容，
所以它**只能当基线**（测「改造前模型怎么答」），绝不能进命中率分母。
注意：``metric_truth.OBSERVED_METRIC_SQL`` 的 ``is_baseline`` 过滤只作用于
``kind='metric'`` 记录，对诊断记录一行都不管，所以诊断侧必须靠这里的
``excluded_from_rates`` 标记显式排除。
"""

from __future__ import annotations

from typing import Any

# 固定观测点。D30 是 2026-09-18 之前建的历史节点，保留是为了让存量计划仍能
# 被识别与分桶；新建计划不再使用它（见 FIXED_INTERVALS）。
INTERVAL_DAYS: dict[str, int] = {
    "D0": 0,
    "D7": 7,
    "D14": 14,
    "D28": 28,
    "D30": 30,
    "D56": 56,
    "D84": 84,
}

# 新建计划的默认节点：D0 基线 + 三个固定观测点，30 天内出结论。
DEFAULT_INTERVALS: tuple[str, ...] = ("D0", "D7", "D14", "D28")

# 结论期的最后一个固定观测点。条件延长只从它触发，避免 D7/D14 各延长一次。
TERMINAL_FIXED_INTERVALS: frozenset[str] = frozenset({"D28", "D30"})

# 条件延长节点：只有出现过命中信号的选题才延到 8 周 / 12 周（仍是 7 的倍数）。
EXTENSION_INTERVALS: tuple[str, ...] = ("D56", "D84")

# 观测窗口容差（天）。到期后 N 天内跑到仍算有效观测。
WINDOW_TOLERANCE_DAYS = 2

# 基线节点：不进任何命中率分母。
BASELINE_INTERVALS: frozenset[str] = frozenset({"D0"})

BASELINE_EXCLUSION_REASON = (
    "D0 是发布当天的基线观测：此刻搜索引擎索引与模型联网检索都还不可能覆盖这篇"
    "新内容，命中在结构上不可能为真，计入分母只会稀释真实命中率。"
    "它的用途是与 D7/D14/D28 对照，不是业务指标。"
)


def is_baseline_interval(interval: Any) -> bool:
    return isinstance(interval, str) and interval in BASELINE_INTERVALS


def age_bucket(measured_age_days: Any) -> str:
    """把实测年龄归进最近的固定观测点，容差之外记 ``other``。

    按实测天数而不是节点标签分桶，这样 D28 与历史 D30 自然落进同一个桶，
    两套标签并存也不会打架；容差内的早到/迟到也不会被当成另一个观测点。
    """

    if isinstance(measured_age_days, bool) or not isinstance(measured_age_days, int):
        return "unknown"
    if measured_age_days < 0:
        return "other"
    for interval in ("D0", "D7", "D14", "D28", "D56", "D84"):
        nominal = INTERVAL_DAYS[interval]
        if abs(measured_age_days - nominal) <= WINDOW_TOLERANCE_DAYS:
            return interval
    return "other"


def is_within_tolerance(nominal_days: Any, measured_age_days: Any) -> bool:
    if isinstance(nominal_days, bool) or not isinstance(nominal_days, int):
        return False
    if isinstance(measured_age_days, bool) or not isinstance(measured_age_days, int):
        return False
    return abs(measured_age_days - nominal_days) <= WINDOW_TOLERANCE_DAYS


def observation_window_of(metadata: dict[str, Any] | None) -> str:
    """诊断记录属于哪个观测窗口：优先用实测年龄，退回节点标签。

    两者都取不到就返回 ``unknown`` —— 普通诊断（非复测派生）本来就没有观测点，
    不能被硬塞进某个桶里。
    """

    if not isinstance(metadata, dict):
        return "unknown"
    bucket = age_bucket(metadata.get("measured_age_days"))
    if bucket not in {"unknown", "other"}:
        return bucket
    interval = metadata.get("retest_interval")
    if isinstance(interval, str) and interval in INTERVAL_DAYS:
        return interval
    return bucket


def excluded_from_rates(metadata: dict[str, Any] | None) -> bool:
    """该诊断记录是否被排除在命中率之外（显式标记优先于节点推断）。"""

    if not isinstance(metadata, dict):
        return False
    if metadata.get("excluded_from_rates") is True:
        return True
    return is_baseline_interval(metadata.get("retest_interval"))
