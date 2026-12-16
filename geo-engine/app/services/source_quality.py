"""非来源链接判据 + 来源可信度标注（采集侧丢弃与读取侧标注共用一套规则）。

真实事故（2026-09-13 复盘）：文心 15 条 diagnostic 里 **13 条**的唯一"来源"是
页脚免责声明里的《用户协议》
（`https://aisearch.cdn.bcebos.com/homepage/privacy/newest-term.html`），并且已经
被送进 AI 裁判，裁判据此写出"参考来源仅为无效的《用户协议》"——引用与信源维度
的结论因此全部不可用。根因是适配器整页扫 `a[href]` 采来源，把页脚法务链接当引用。

判据必须**窄**：只认法务/协议/备案类的路径与标题。财税来源里「税收协定」
「征管协议」「合作协议」是正当业务文档，绝不能因为带"协议"两个字被丢掉，所以
标题判据只匹配完整的法务词组，URL 判据只看**路径**、不看查询串。
"""
from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import urlparse

# 只匹配 URL 路径（小写）。查询串里出现这些词不算——真实来源的跟踪参数里
# 什么都可能带。
NON_SOURCE_PATH_MARKERS: tuple[str, ...] = (
    "newest-term",
    "/privacy",
    "/user-agreement",
    "/useragreement",
    "/user_agreement",
    "/service-agreement",
    "/terms-of-service",
    "/terms.html",
    "/tos.html",
    "/legal/terms",
    "/disclaimer",
    "/beian",
)

NON_SOURCE_HOSTS: tuple[str, ...] = (
    "beian.miit.gov.cn",
    "beian.gov.cn",
)

# 完整词组，避免误伤「税收协定」「征管协议」这类真业务来源。
NON_SOURCE_TITLE_MARKERS: tuple[str, ...] = (
    "用户协议",
    "用户服务协议",
    "服务协议",
    "隐私政策",
    "隐私协议",
    "免责声明",
    "使用条款",
    "内容由AI生成",
    "ICP备",
    "备案号",
)


def non_source_reason(url: str, title: str = "") -> str | None:
    """判定该链接是否属于页面法务/备案类非来源链接；是则返回可审计的理由。"""
    text = (title or "").strip()
    for marker in NON_SOURCE_TITLE_MARKERS:
        if marker in text:
            return f"标题命中法务条款词「{marker}」"
    parsed = urlparse((url or "").strip())
    host = (parsed.netloc or "").lower()
    for blocked in NON_SOURCE_HOSTS:
        if host == blocked or host.endswith("." + blocked):
            return f"域名属备案/法务站点（{blocked}）"
    path = (parsed.path or "").lower()
    for marker in NON_SOURCE_PATH_MARKERS:
        if marker in path:
            return f"URL 路径命中法务条款片段「{marker}」"
    return None


def is_non_source_link(url: str, title: str = "") -> bool:
    return non_source_reason(url, title) is not None


def classify_sources(sources: Iterable[Any]) -> dict[str, Any]:
    """读取侧标注：把已落库的来源里混进来的非来源链接显式点出来。

    历史证据一律不改写（`serialize_record` 在读取时计算这个字段），所以旧记录
    的污染可以被看见、被人工复核，而原始 evidence 保持原样可审计。
    """
    flagged: list[dict[str, str]] = []
    total = 0
    for item in sources or []:
        if not isinstance(item, dict):
            continue
        total += 1
        url = str(item.get("url") or "")
        title = str(item.get("title") or "")
        reason = non_source_reason(url, title)
        if reason is not None:
            flagged.append({"url": url, "title": title, "reason": reason})
    effective = total - len(flagged)
    annotation: dict[str, Any] = {
        "source_count": total,
        "non_source_link_count": len(flagged),
        "non_source_links": flagged,
        "effective_source_count": effective,
        "citation_dimension_reliable": total > 0 and not flagged,
    }
    if flagged:
        annotation["note"] = (
            f"{len(flagged)} 条"
            + ("（全部）" if effective == 0 else "")
            + "「来源」是页面法务/备案链接，不是回答引用；"
            "引用与信源维度的机器结论据此不可用，需人工复核。"
        )
    elif total == 0:
        annotation["note"] = "本次没有采到任何来源，引用与信源维度无可判定依据。"
    return annotation
