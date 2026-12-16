"""作品身份（平台 + 作品 ID）归一与目标匹配。

为什么需要它（2026-09-13 实证）：

1. **域名级匹配对多租户平台既漏判又误判。** 头条号/百家号/知乎专栏/抖音/
   快手/B站都是"整站一个域名、千万篇作品"。只按域名判定，会把同平台任意
   其他人的文章算成"我们被引用了"；这正是 2026-09-06 真实 SERP 复核里发现
   的同型缺陷。

2. **同一篇作品在不同入口下路径完全不同。** 数据仓库记的是
   ``https://www.toutiao.com/item/1875477285597321/``，而文心给出的来源是
   ``https://m.toutiao.com/w/1875477285597321/``——域名不同、路径也不同，
   但它们是同一篇微头条。只比对"路径 + 查询串"（`serp_probe` 里那套）同样
   会漏判，必须下沉到"平台 + 作品 ID"这一层。

3. A hostname-only match can confuse another publisher's work with the selected
   brand's work. Counts must be tied to an exact work identity, not a domain-level
   guess. Missing identity evidence is inconclusive, not a negative result.

匹配语义：

* 能解析出作品身份的目标（多租户平台作品）——**必须**平台与作品 ID 同时
  相等才算命中，绝不退回域名比较。
* 解析不出作品身份的目标（例如自建站整站）——退回域名/
  子域名比较，这类域名本来就只承载自己的内容，不存在多租户误判。

本模块只做纯字符串解析，不发网络请求、不读数据库。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

from app.services.citation_article_body import parse_wechat_article_identity

__all__ = [
    "WorkIdentity",
    "extract_work_identity",
    "TargetWorkMatcher",
    "build_target_matcher",
]

# 收录/分享链路常见的追踪参数，比较前一律剔除（百度 mu 属性会多带 wfr/for，
# B站分享链接会多带 vd_source，抖音会多带 sec_uid）。
_TRACKING_QUERY_KEYS = frozenset(
    {
        "wfr", "for", "from", "spm", "refer", "referer", "share_token", "sharer_shareid",
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "vd_source", "sec_uid", "share_source", "timestamp", "unique_id", "modal_id",
    }
)

_DIGITS = re.compile(r"^\d{6,}$")
_BVID = re.compile(r"^BV[0-9A-Za-z]{8,}$")
_TOKEN = re.compile(r"^[0-9A-Za-z_-]{6,}$")


@dataclass(frozen=True)
class WorkIdentity:
    """一篇作品的跨入口稳定身份。"""

    platform: str
    work_id: str

    def as_tuple(self) -> tuple[str, str]:
        return (self.platform, self.work_id)


def _host_of(url: str) -> str:
    value = (url or "").strip()
    if not value:
        return ""
    if not value.startswith(("http://", "https://")):
        value = "https://" + value
    try:
        host = (urlparse(value).hostname or "").lower()
    except ValueError:
        return ""
    return host


def _parts_of(url: str) -> tuple[str, list[str], dict[str, str]]:
    value = (url or "").strip()
    if not value:
        return "", [], {}
    if not value.startswith(("http://", "https://")):
        value = "https://" + value
    try:
        parsed = urlparse(value)
    except ValueError:
        return "", [], {}
    host = (parsed.hostname or "").lower()
    segments = [segment for segment in parsed.path.split("/") if segment]
    query = {
        key.lower(): value
        for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if key.lower() not in _TRACKING_QUERY_KEYS
    }
    return host, segments, query


def _host_matches(host: str, suffix: str) -> bool:
    return host == suffix or host.endswith("." + suffix)


def _after(segments: list[str], *names: str) -> str:
    """取路径中 ``names`` 任一段之后的那一段。"""
    lowered = [segment.lower() for segment in segments]
    for name in names:
        if name in lowered:
            index = lowered.index(name)
            if index + 1 < len(segments):
                return segments[index + 1]
    return ""


def extract_work_identity(url: str) -> WorkIdentity | None:
    """从公开作品链接解析出 ``(platform, work_id)``。

    解析不出（不是已知多租户平台、或是后台通用页/占位链接如
    ``mp.toutiao.com/profile_v4/weitoutiao``、``/article/toutiao-art-123``）
    时返回 ``None``，由调用方决定退回域名比较还是判为不可用。
    """

    host, segments, query = _parts_of(url)
    if not host:
        return None

    if _host_matches(host, "toutiao.com"):
        # 微头条 /w/<id>、/item/<id>；长文 /article/<id>、/i<id>、/a<id>。
        candidate = _after(segments, "w", "item", "article", "video", "group")
        if not candidate and segments:
            tail = segments[-1]
            if tail[:1] in {"i", "a"} and tail[1:].isdigit():
                candidate = tail[1:]
        if not candidate:
            candidate = query.get("item_id", "") or query.get("group_id", "")
        # 头条作品 ID 一律是纯数字；`toutiao-art-1787034343` 这类占位值必须
        # 判为无身份，否则占位链接会互相"命中"。
        if candidate and _DIGITS.match(candidate):
            return WorkIdentity("toutiao", candidate)
        return None

    if _host_matches(host, "baijiahao.baidu.com") or _host_matches(host, "mbd.baidu.com"):
        candidate = query.get("id", "")
        if candidate and _DIGITS.match(candidate):
            return WorkIdentity("baijiahao", candidate)
        return None

    if _host_matches(host, "zhihu.com"):
        candidate = _after(segments, "p")
        if candidate and _DIGITS.match(candidate):
            return WorkIdentity("zhihu", candidate)
        question = _after(segments, "question")
        answer = _after(segments, "answer")
        if question and answer and _DIGITS.match(question) and _DIGITS.match(answer):
            return WorkIdentity("zhihu", f"{question}-{answer}")
        return None

    if _host_matches(host, "bilibili.com"):
        for segment in segments:
            if _BVID.match(segment):
                return WorkIdentity("bilibili", segment)
        candidate = _after(segments, "video")
        if candidate and candidate.lower().startswith("av") and candidate[2:].isdigit():
            return WorkIdentity("bilibili", candidate.lower())
        return None

    if _host_matches(host, "douyin.com") or _host_matches(host, "iesdouyin.com"):
        # 覆盖 www.douyin.com/{video,note,article}/<id> 与分享域
        # www.iesdouyin.com/share/video/<id>：`_after` 在整条路径里找关键字，
        # 所以 /share/video/<id> 会命中 "video" 后的那一段。
        candidate = _after(segments, "video", "note", "article")
        if candidate and _DIGITS.match(candidate):
            return WorkIdentity("douyin", candidate)
        return None

    if _host_matches(host, "kuaishou.com"):
        candidate = _after(segments, "short-video", "video", "f")
        if candidate and _TOKEN.match(candidate):
            return WorkIdentity("kuaishou", candidate)
        return None

    if _host_matches(host, "channels.weixin.qq.com"):
        candidate = query.get("feedid", "")
        if candidate:
            return WorkIdentity("channels", candidate)
        return None

    if _host_matches(host, "mp.weixin.qq.com"):
        if query.get("__biz") or query.get("mid") or query.get("idx"):
            try:
                article_identity, _ = parse_wechat_article_identity(str(url).strip())
            except ValueError:
                return None
            return WorkIdentity("wechat", article_identity)
        candidate = _after(segments, "s")
        if candidate and _TOKEN.match(candidate):
            return WorkIdentity("wechat", candidate)
        sn = query.get("sn", "")
        if sn:
            return WorkIdentity("wechat", sn)
        return None

    return None


@dataclass(frozen=True)
class AuthorIdentity:
    """作者个人主页/空间身份。"""

    platform: str
    author_id: str

    def as_tuple(self) -> tuple[str, str]:
        return self.platform, self.author_id


def extract_author_identity(url: str) -> AuthorIdentity | None:
    """从作者个人主页/空间链接解析出 ``(platform, author_id)``。

    支持：
    - 今日头条作者主页：toutiao.com/c/user/token/<token>/ 或 toutiao.com/c/user/<id>/
    - 哔哩哔哩个人空间：space.bilibili.com/<uid>
    - 知乎个人主页：zhihu.com/people/<user_slug>
    """
    host, segments, query = _parts_of(url)
    if not host:
        return None

    if _host_matches(host, "toutiao.com"):
        token = _after(segments, "token")
        if token:
            return AuthorIdentity("toutiao", token)
        user = _after(segments, "user")
        if user and user != "token":
            return AuthorIdentity("toutiao", user)
        return None

    if _host_matches(host, "bilibili.com") and _host_matches(host, "space.bilibili.com"):
        if segments and segments[0].isdigit():
            return AuthorIdentity("bilibili", segments[0])
        return None

    if _host_matches(host, "zhihu.com"):
        people = _after(segments, "people")
        if people:
            return AuthorIdentity("zhihu", people)
        return None

    return None


class TargetWorkMatcher:
    """把一组"我们自己的作品链接"编译成可复用的匹配器。"""

    def __init__(self, target_urls: Iterable[str]):
        self._identities: dict[tuple[str, str], str] = {}
        self._author_identities: dict[tuple[str, str], str] = {}
        self._domains: dict[str, str] = {}
        self._unusable: list[str] = []
        for raw in target_urls or []:
            url = str(raw or "").strip()
            if not url:
                continue
            identity = extract_work_identity(url)
            if identity is not None:
                self._identities.setdefault(identity.as_tuple(), url)
                continue
            author_identity = extract_author_identity(url)
            if author_identity is not None:
                self._author_identities.setdefault(author_identity.as_tuple(), url)
                continue
            host = _host_of(url)
            if not host:
                continue
            if _is_multi_tenant_host(host):
                # 多租户平台但解析不出作品 ID（后台通用页 / 占位链接）：
                # 绝不降级为域名匹配，否则同平台任何人的文章都会算命中。
                self._unusable.append(url)
                continue
            self._domains.setdefault(host, url)

    def __bool__(self) -> bool:
        return bool(self._identities or self._domains)

    @property
    def identity_count(self) -> int:
        return len(self._identities)

    @property
    def domain_count(self) -> int:
        return len(self._domains)


    @property
    def author_identity_count(self) -> int:
        return len(self._author_identities)
    @property
    def unusable_targets(self) -> list[str]:
        """多租户平台上拿不到作品 ID 的目标链接（通常是后台通用 URL）。"""
        return list(self._unusable)

    def match(self, source_url: str) -> dict[str, str] | None:
        """严格按第 173 条契约进行作品级匹配（平台 + 作品 ID，绝不放宽为作者主页或降级域名）。"""
        url = str(source_url or "").strip()
        if not url:
            return None
        identity = extract_work_identity(url)
        if identity is not None:
            target = self._identities.get(identity.as_tuple())
            if target:
                return {
                    "match_kind": "work_identity",
                    "platform": identity.platform,
                    "work_id": identity.work_id,
                    "target_url": target,
                    "source_url": url,
                }
            return None
        if _is_multi_tenant_host(_host_of(url) or ""):
            return None
        host = _host_of(url)
        if not host:
            return None
        for domain, target in self._domains.items():
            if _host_matches(host, domain):
                return {
                    "match_kind": "domain",
                    "platform": "",
                    "work_id": "",
                    "target_url": target,
                    "source_url": url,
                }
        return None

    def first_match(self, source_urls: Iterable[str]) -> dict[str, str] | None:
        for url in source_urls:
            hit = self.match(url)
            if hit is not None:
                return hit
        return None

    def match_author(self, source_url: str) -> dict[str, str] | None:
        """独立作者级主页匹配：仅供作者/品牌级采纳参考，不侵入作品级 match 契约。"""
        url = str(source_url or "").strip()
        if not url:
            return None
        author_ident = extract_author_identity(url)
        if author_ident is not None:
            target = self._author_identities.get(author_ident.as_tuple())
            if target:
                return {
                    "match_kind": "author_identity",
                    "platform": author_ident.platform,
                    "work_id": author_ident.author_id,
                    "target_url": target,
                    "source_url": url,
                }
        return None

    def first_author_match(self, source_urls: Iterable[str]) -> dict[str, str] | None:
        for url in source_urls:
            hit = self.match_author(url)
            if hit is not None:
                return hit
        return None


_MULTI_TENANT_HOSTS = (
    "toutiao.com",
    "baijiahao.baidu.com",
    "mbd.baidu.com",
    "zhihu.com",
    "bilibili.com",
    "douyin.com",
    "iesdouyin.com",
    "kuaishou.com",
    "channels.weixin.qq.com",
    "mp.weixin.qq.com",
)


def _is_multi_tenant_host(host: str) -> bool:
    return any(_host_matches(host, suffix) for suffix in _MULTI_TENANT_HOSTS)


def build_target_matcher(target_urls: Iterable[str]) -> TargetWorkMatcher:
    return TargetWorkMatcher(target_urls)


_INDEXING_PLATFORM_FAMILIES = {
    "toutiao_long": "toutiao",
    "toutiao_micro": "toutiao",
    "wechat_channels": "channels",
}
_INDEXING_URL_TRACKING_KEYS = frozenset({
    "wfr", "for", "from", "spm", "refer", "referer", "vd_source",
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
})


def indexing_work_key(check: dict[str, Any]) -> tuple:
    """Stable indexing subject; unknown URLs never fall back to a domain."""
    platform = str(check.get("platform") or "web").strip().casefold()
    platform = _INDEXING_PLATFORM_FAMILIES.get(platform, platform)
    url = str(check.get("target_url") or "").strip()
    identity = extract_work_identity(url)
    if identity is not None:
        platform = identity.platform if platform == "web" else platform
        return (platform, "work", *identity.as_tuple())
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("No public URL identity")
        port = parts.port
        host = parts.hostname.casefold()
        if ":" in host:
            host = f"[{host}]"
        if port is not None and (parts.scheme, port) not in {("http", 80), ("https", 443)}:
            host += f":{port}"
        query = urlencode(sorted(
            (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key.casefold() not in _INDEXING_URL_TRACKING_KEYS
        ))
        canonical = urlunsplit((parts.scheme.casefold(), host, parts.path or "/", query, ""))
        return (platform, "url", canonical)
    except ValueError:
        return (platform, "unknown", check.get("id"))


def group_indexing_checks(checks: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Read-only primary/legacy grouping, preserving all original conclusions."""
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for check in checks:
        row = dict(check)
        groups.setdefault((row.get("project_id"), *indexing_work_key(row)), []).append(row)
    result = []
    for rows in groups.values():
        rows.sort(key=lambda row: int(row["id"]))
        primary = dict(rows[0])
        completed = [row for row in rows if row.get("status") == "completed"]
        outcomes = {bool(row.get("is_indexed")) for row in completed}
        # A completed human conclusion supersedes its historical machine label.
        # Only contradictory completed conclusions keep the work unresolved.
        conflict = len(outcomes) > 1 or (not completed and any(
            row.get("review_status") == "conflict" or row.get("machine_status") == "conflict"
            for row in rows
        ))
        outcome = "conflict" if conflict else ("indexed" if outcomes == {True} else (
            "not_indexed" if outcomes == {False} else "unknown"
        ))
        settled = outcome in {"indexed", "not_indexed"}
        pending_review = not settled and any(
            row.get("review_status") == "pending" and row.get("machine_status") == "evidence_found"
            for row in rows
        )
        waiting_human = conflict or any(row.get("status") == "waiting_human" for row in rows)
        evidence_rows = [
            row for row in rows if row.get("machine_status") in {"evidence_found", "evidence_not_found"}
        ]
        evidence_row = next(
            (row for row in evidence_rows if row.get("machine_status") == "evidence_found"),
            evidence_rows[0] if evidence_rows else primary,
        )
        primary.update(
            primary_check_id=int(primary["id"]),
            related_check_ids=[int(row["id"]) for row in rows],
            duplicate_check_ids=[int(row["id"]) for row in rows[1:]],
            indexing_outcome=outcome,
            confirmed_check_ids=[int(row["id"]) for row in completed],
            confirmed_is_indexed=(outcome == "indexed") if outcome in {"indexed", "not_indexed"} else None,
            work_status="completed" if settled else ("waiting_human" if waiting_human else primary.get("status")),
            work_pending_review=pending_review,
            work_evidence_ready=bool(evidence_rows),
            evidence_check_id=int(evidence_row["id"]),
            work_machine_status="conflict" if conflict else evidence_row.get("machine_status", "unprobed"),
            work_review_status="pending" if pending_review else (
                completed[0].get("review_status", "") if settled else primary.get("review_status", "")
            ),
        )
        result.append(primary)
    return result
