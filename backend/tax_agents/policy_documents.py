"""官方政策原文抓取与条款解析 — 给事实核查提供可引用的判据原文。

三条纪律：
1. **只抓官方域名**（支持 profile authority_domains 或默认官方白名单），不跟随站外跳转。
2. **失败一律 fail-open**：返回 None，事实核查照常进行、字段落"未核实"，绝不因为网络问题阻断创作流水线。
3. **不推断**：解析不出来的字段返回空字符串，不由代码猜测有效性或替代文件。
"""

from __future__ import annotations

import hashlib
import html as _html
import json
import logging
import re
from html.parser import HTMLParser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse, urljoin

from .data_paths import POLICY_CACHE_DIR as _DEFAULT_CACHE_DIR

logger = logging.getLogger(__name__)

# 默认官方发文主体的域名白名单（gov.cn 及其子域）
DEFAULT_OFFICIAL_HOSTS = (
    "fgk.chinatax.gov.cn",
    "chinatax.gov.cn",
    "mof.gov.cn",
    "samr.gov.cn",
    "gov.cn",
)

OFFICIAL_HOSTS = DEFAULT_OFFICIAL_HOSTS

_FETCH_TIMEOUT_SECONDS = 10.0
_CACHE_TTL_SECONDS = 30 * 24 * 3600
PARSER_VERSION = "policy-evidence-v4"
# 问答/通报等官方页没有「一、」「第一条」编号，条款切不出来但正文仍是原文；
# 保留全文供事实核查引用，避免把已读的官方答复当成空文档丢弃。
MAX_FULL_TEXT_CHARS = 6000
_MAX_BYTES = 2 * 1024 * 1024
_USER_AGENT = "Mozilla/5.0 (compatible; enterprise-geo-policy-fetch/1.0)"

# 「财政部 税务总局公告2023年第19号」「财税〔2023〕19号」「国家税务总局公告2026年第10号」
_DOC_NUMBER_RE = re.compile(
    r"[\u4e00-\u9fff \u3000]{0,40}(?:公告\d{4}年第\d+号|〔\d{4}〕\d+号)"
)
_ISSUED_DATE_RE = re.compile(r"成文日期[:：]\s*(\d{4}-\d{2}-\d{2})")
_CLAUSE_CN_RE = re.compile(r"^([一二三四五六七八九十]+)、\s*(.+)$")
_CLAUSE_ARTICLE_RE = re.compile(r"^第([一二三四五六七八九十百零]+)条\s*(.+)$")
_EFFECTIVE_FROM_RE = re.compile(
    r"自(\d{4})年(\d{1,2})月(\d{1,2})日起(?:施行|执行|实施)"
)
_EXECUTION_RE = re.compile(r"(执行至\d{4}年\d{1,2}月\d{1,2}日|有效期至\d{4}年\d{1,2}月\d{1,2}日)")

_TAG_RE = re.compile(r"<script.*?</script>|<style.*?</style>", re.S)


def is_official_url(url: str, custom_hosts: tuple[str, ...] | list[str] | None = None) -> bool:
    """链接是否属于官方发文域名白名单。"""
    from .supplemental_search import safe_public_url
    if not safe_public_url(url):
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    hosts = custom_hosts if custom_hosts is not None else OFFICIAL_HOSTS
    return any(host == h or host.endswith("." + h) for h in hosts)


def canonical_official_url(url: str) -> str:
    """把门户站的法规库链接改写成法规库本站链接。"""
    try:
        parts = urlparse(url)
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    if host in {"www.chinatax.gov.cn", "chinatax.gov.cn"} and parts.path.startswith("/zcfgk/"):
        return urlunparse(("https", "fgk.chinatax.gov.cn", parts.path, parts.params, parts.query, parts.fragment))
    return url


class _PolicyHTML(HTMLParser):
    """Small DOM for body scoping; inline nodes never introduce line breaks."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self, source: str):
        super().__init__(convert_charrefs=True)
        self.root = {"tag": "root", "attrs": {}, "children": []}
        self.stack = [self.root]
        self.nodes = []
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = {"tag": tag, "attrs": dict(attrs), "children": []}
        self.stack[-1]["children"].append(node)
        self.nodes.append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index]["tag"] == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1]["children"].append(data)


def _node_lines(node: dict) -> list[str]:
    blocks = {"p", "div", "section", "article", "body", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol", "table", "tr", "td", "th", "blockquote", "br", "hr"}
    excluded = {"script", "style", "nav", "footer", "aside", "form", "button", "noscript", "head"}
    chunks = []

    def visit(value):
        if isinstance(value, str):
            chunks.append(re.sub(r"\s+", " ", value))
            return
        tag = value["tag"]
        classes = set((value["attrs"].get("class") or "").lower().split())
        classes.add((value["attrs"].get("id") or "").lower())
        if tag in excluded or classes & {"related", "related-links", "related_links", "footer", "copyright"}:
            return
        if tag in blocks:
            chunks.append("\n")
        for child in value["children"]:
            visit(child)
        if tag in blocks:
            chunks.append("\n")

    visit(node)
    return [re.sub(r"[ \t\xa0\u2002\u2003]+", " ", line).strip()
            for line in "".join(chunks).split("\n") if line.strip()]


def _plain_lines(html: str) -> list[str]:
    return _node_lines(_PolicyHTML(html).root)


def _visible_nodes(node):
    """Traverse article candidates without re-entering excluded page furniture."""
    if isinstance(node, str):
        return
    classes = set((node["attrs"].get("class") or "").lower().split())
    classes.add((node["attrs"].get("id") or "").lower())
    if node["tag"] in {"script", "style", "nav", "footer", "aside", "form", "head", "noscript"} or classes & {
        "related", "related-links", "related_links", "footer", "copyright",
    }:
        return
    yield node
    for child in node["children"]:
        yield from _visible_nodes(child)


def _article_lines(document: _PolicyHTML) -> tuple[list[str], bool]:
    # Select only one body when the page duplicates desktop/mobile versions.
    selectors = (
        lambda n: (n["attrs"].get("id") or "").lower() == "ucap-content",
        lambda n: "arc_cont" in (n["attrs"].get("class") or "").lower().split(),
        lambda n: bool({"trs_editor", "trs_ueditor"} & set((n["attrs"].get("class") or "").lower().split())),
        lambda n: n["tag"] == "article" or "content" in (n["attrs"].get("class") or "").lower().split(),
    )
    nodes = list(_visible_nodes(document.root))
    for selector_index, selector in enumerate(selectors):
        for node in nodes:
            if selector(node):
                lines = _node_lines(node)
                if selector_index < len(selectors) - 1 or node["tag"] == "article" or any(
                    _CLAUSE_CN_RE.match(line) or _CLAUSE_ARTICLE_RE.match(line) for line in lines
                ):
                    return lines, True
    # Unknown layouts retain numbered lines only: unscoped page text is not
    # sufficient evidence that a paragraph belongs to the preceding policy.
    return _node_lines(document.root), False


def _is_fgk_document_url(url: str) -> bool:
    # FGK is the fiscal law library; its header selectors are tax-only and
    # never apply to other profiles' custom authority hosts.
    if not is_official_url(url):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.hostname == "fgk.chinatax.gov.cn" and parsed.path.startswith("/zcfgk/")


def _fgk_document_title(document: _PolicyHTML, url: str) -> str:
    """FGK laws can have a title while the document-number h5 is empty."""
    if not _is_fgk_document_url(url):
        return ""
    titles = []
    for node in _visible_nodes(document.root):
        if "detials" not in (node["attrs"].get("class") or "").lower().split():
            continue
        children = [n for n in node["children"] if isinstance(n, dict)]
        article_roots = [n for n in children if "arctips" in (n["attrs"].get("class") or "").lower().split()]
        if len(article_roots) != 1 or not any(
            "arc_cont" in (n["attrs"].get("class") or "").lower().split()
            for n in _visible_nodes(article_roots[0])
        ):
            continue
        titles.extend(" ".join(_node_lines(n)) for n in children if n["tag"] == "h3")
    return titles[0] if len(titles) == 1 and 6 <= len(titles[0]) <= 120 else ""


def _document_validity(document: _PolicyHTML, url: str, document_number: str) -> tuple[str, dict]:
    """Read the FGK document header only; body references cannot set its status."""
    if not _is_fgk_document_url(url):
        return "", {}
    roots = [n for n in _visible_nodes(document.root)
             if "arctips" in (n["attrs"].get("class") or "").lower().split()]
    candidates = []
    for root in roots:
        nodes = list(_visible_nodes(root))
        bodies = [i for i, n in enumerate(nodes)
                  if "arc_cont" in (n["attrs"].get("class") or "").lower().split()]
        if len(bodies) != 1:
            continue
        numbers = [line for node in nodes[:bodies[0]] if node["tag"] == "h5"
                   for line in _node_lines(node) if _DOC_NUMBER_RE.fullmatch(line)]
        # FGK puts this document's number in the h5 immediately inside arctips.
        # Laws may omit it; an unrelated page-level number must never receive
        # this header's status, including when the actual header has no number.
        if numbers != ([document_number] if document_number else []):
            continue
        for node in nodes[:bodies[0]]:
            if node["tag"] != "p" or "arc_date" not in (node["attrs"].get("class") or "").split():
                continue
            for child in node["children"]:
                if isinstance(child, dict) and child["tag"] == "span" and "xg" in (child["attrs"].get("class") or "").split():
                    candidates.append(" ".join(_node_lines(child)))
    # Even two conflicting/duplicated metadata blocks cannot silently choose one.
    mapping = {"全文有效": "现行有效", "现行有效": "现行有效", "部分失效": "部分废止",
               "部分废止": "部分废止", "全文失效": "全文失效", "全文废止": "全文失效"}
    if len(candidates) != 1 or candidates[0] not in mapping:
        return "", {}
    raw = candidates[0]
    return mapping[raw], {"text": raw, "source_url": url, "scope": "document_header",
                          "selector": ".arctips p.arc_date > span.xg"}


def _body_paragraphs(lines: list[str]) -> tuple[list[dict[str, str]], bool]:
    """Keep complete original paragraphs only, before signature and related links."""
    paragraphs = []
    total = 0
    for index, line in enumerate(lines):
        if _signature_at(lines, index) or line in {
            "特此公告。", "特此公告", "附件下载：", "附件下载", "相关文章：", "相关文章",
            "相关链接", "相关政策", "相关解读", "相关阅读",
        }:
            break
        size = len(line) + (1 if paragraphs else 0)
        if total + size > MAX_FULL_TEXT_CHARS:
            return paragraphs, True
        paragraphs.append({"text": line})
        total += size
    return paragraphs, False


def _signature_at(lines: list[str], index: int) -> bool:
    issuer = r"[\u4e00-\u9fff ]{1,50}(?:部|总局|局|厅|人民政府|委员会)"
    date = r"\d{4}年\d{1,2}月\d{1,2}日[。]?"
    if not re.fullmatch(issuer, lines[index]):
        return False
    for following in lines[index + 1:index + 4]:
        if re.fullmatch(date, following):
            return True
        if not re.fullmatch(issuer, following):
            break
    return False


def parse_policy_document(html: str, *, url: str = "") -> dict[str, Any]:
    """从政策法规库页面解析判据字段；解析不到的字段留空，不猜测。"""
    document = _PolicyHTML(html)
    lines = _node_lines(document.root)

    document_number = ""
    number_index = -1
    for index, line in enumerate(lines):
        if len(line) > 60:
            continue
        match = _DOC_NUMBER_RE.search(line)
        if match and line.strip() == match.group(0).strip():
            document_number = line.strip()
            number_index = index
            break

    title = ""
    if number_index > 0:
        candidate = lines[number_index - 1]
        if 6 <= len(candidate) <= 120:
            title = candidate
    if not title:
        title = _fgk_document_title(document, url)

    issued_date = ""
    for line in lines:
        match = _ISSUED_DATE_RE.search(line)
        if match:
            issued_date = match.group(1)
            break

    clauses: list[dict[str, str]] = []
    execution_period = ""
    effective_from = ""
    body_lines, scoped_body = _article_lines(document)
    if document_number and document_number in body_lines:
        body_lines = body_lines[body_lines.index(document_number) + 1:]
    for index, line in enumerate(body_lines):
        # Normative trailing paragraphs precede the signature; a cited document
        # at the start of a continuation is not an end-of-body signal.
        if clauses and (line in {"特此公告。", "特此公告", "相关链接", "相关政策", "相关解读", "相关文章", "相关阅读"}
                        or (document_number and line == document_number)
                        or _signature_at(body_lines, index)):
            break
        match = _CLAUSE_CN_RE.match(line) or _CLAUSE_ARTICLE_RE.match(line)
        if match:
            label = match.group(1)
            body = match.group(2).strip()
            if not body:
                continue
            marker = f"第{label}条" if _CLAUSE_ARTICLE_RE.match(line) else f"{label}、"
            clauses.append({"clause": marker, "text": body})
        elif clauses and scoped_body:
            clauses[-1]["text"] += "\n" + line
        found = _EXECUTION_RE.search(line)
        if found and not execution_period:
            execution_period = found.group(1)
        start = _EFFECTIVE_FROM_RE.search(line)
        if start and not effective_from:
            effective_from = f"{start.group(1)}-{int(start.group(2)):02d}-{int(start.group(3)):02d}"

    validity_status, validity_evidence = _document_validity(document, url, document_number)
    paragraphs, body_truncated = ([], False)
    body_scope = "official_article" if scoped_body and is_official_url(url) else ""
    if not clauses and body_scope:
        paragraphs, body_truncated = _body_paragraphs(body_lines)
    return {
        "url": url,
        "title": title,
        "document_number": document_number,
        "issued_date": issued_date,
        "effective_from": effective_from,
        "execution_period": execution_period,
        "validity_status": validity_status,
        "validity_evidence": validity_evidence,
        "body_scope": body_scope,
        "body_paragraphs": paragraphs,
        "body_truncated": body_truncated,
        "clauses": list({(item["clause"], item["text"]): item for item in clauses}.values()),
        "full_text": (
            ""
            if clauses
            else "\n".join(p["text"] for p in paragraphs) if body_scope
            else "\n".join(body_lines).strip()[:MAX_FULL_TEXT_CHARS]
        ),
        "parser_version": PARSER_VERSION,
    }


def _cache_path(url: str, cache_dir: Path | None = None) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
    target_dir = cache_dir or _DEFAULT_CACHE_DIR
    return target_dir / f"{digest}.json"


def _read_cache(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) and payload.get("parser_version") == PARSER_VERSION else None


def _is_fresh(payload: dict[str, Any], now: float) -> bool:
    fetched_at = payload.get("fetched_at")
    if not isinstance(fetched_at, str):
        return False
    try:
        stamp = datetime.fromisoformat(fetched_at)
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (now - stamp.timestamp()) < _CACHE_TTL_SECONDS


def fetch_policy_document(
    url: str,
    *,
    refresh: bool = False,
    cache_dir: Path | None = None,
    custom_hosts: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any] | None:
    """抓取并解析官方政策原文；命中缓存直接返回，任何失败返回 None。"""
    url = canonical_official_url(url)
    if not is_official_url(url, custom_hosts=custom_hosts):
        return None

    path = _cache_path(url, cache_dir=cache_dir)
    cached = _read_cache(path)
    now = datetime.now(timezone.utc).timestamp()
    if cached is not None and not refresh and _is_fresh(cached, now):
        return cached

    try:
        import httpx

        final_url = url
        for _ in range(4):
            response = httpx.get(
                final_url,
                timeout=_FETCH_TIMEOUT_SECONDS,
                follow_redirects=False,
                headers={"User-Agent": _USER_AGENT},
            )
            if response.status_code in {301, 302, 303, 307, 308}:
                target = canonical_official_url(urljoin(final_url, response.headers.get("location", "")))
                if not is_official_url(target) or target == final_url:
                    return cached
                final_url = target
                continue
            break
        if response.status_code != 200 or len(response.content) > _MAX_BYTES:
            return cached
        parsed = parse_policy_document(response.text, url=final_url)
    except Exception as exc:  # 网络波动不得影响创作流水线
        logger.warning("policy_documents: 抓取失败 %s (%s)", url, exc)
        return cached

    if not parsed["clauses"] and not parsed["document_number"]:
        return cached

    parsed["fetched_at"] = datetime.now(timezone.utc).isoformat()
    try:
        target_dir = cache_dir or _DEFAULT_CACHE_DIR
        target_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        logger.warning("policy_documents: 缓存写入失败 %s (%s)", path, exc)
    return parsed


def official_urls_in_markdown(
    text: str,
    custom_hosts: tuple[str, ...] | list[str] | None = None,
) -> list[str]:
    """从知识库卡片里抽出官方原文链接，保持出现顺序且去重。"""
    urls: list[str] = []
    seen: set[str] = set()
    for raw in re.findall(r"https?://[^\s)\]\"'>，。；]+", text or ""):
        url = raw.rstrip(".,;")
        if url in seen or not is_official_url(url, custom_hosts=custom_hosts):
            continue
        seen.add(url)
        urls.append(url)
    return urls


_SEARCH_ENDPOINT = "https://www.chinatax.gov.cn/search5/search/s"
_SEARCH_SITE_CODE = "bm29000002"
_SEARCH_TIMEOUT_SECONDS = 12.0
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_QUERY_SPLIT_RE = re.compile(r"[：:，,。.？?！!、；;（）()【】\[\]\s]+")
_MIN_KEYWORD_LEN = 4


def _keyword_ladder(query: str) -> list[str]:
    raw = (query or "").strip()
    if not raw:
        return []
    ladder: list[str] = []

    def _push(word: str):
        word = re.sub(r"[0-9A-Za-z]+$", "", word.strip()).strip()
        if len(word) >= _MIN_KEYWORD_LEN and word not in ladder:
            ladder.append(word)

    _push(raw)
    segments = [seg for seg in _QUERY_SPLIT_RE.split(raw) if seg]
    for segment in segments:
        _push(segment)
    if segments:
        head = segments[0]
        for size in (14, 12, 10, 8, 6, _MIN_KEYWORD_LEN):
            if len(head) > size:
                _push(head[:size])
    return ladder


def search_official_documents(query: str, *, limit: int = 3) -> list[dict[str, str]]:
    """按关键词到官方站内检索真实存在的发文。"""
    for keyword in _keyword_ladder(query):
        hits = _search_once(keyword, limit=limit)
        if hits:
            return hits
    return []


def _search_once(keyword: str, *, limit: int) -> list[dict[str, str]]:
    try:
        import httpx

        response = httpx.post(
            _SEARCH_ENDPOINT,
            data={
                "siteCode": _SEARCH_SITE_CODE,
                "searchWord": keyword,
                "column": "税收政策",
                "uc": "1",
                "left_right_index": "0",
            },
            headers={
                "User-Agent": _USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Referer": "https://www.chinatax.gov.cn/search5/html/searchResult.html",
            },
            timeout=_SEARCH_TIMEOUT_SECONDS,
        )
        if response.status_code != 200:
            return []
        payload = response.json()
    except Exception as exc:
        logger.warning("policy_documents: 站内检索失败 %s (%s)", keyword, exc)
        return []

    result_all = payload.get("searchResultAll")
    if not isinstance(result_all, dict) or result_all.get("status") != 1000:
        return []

    hits: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in result_all.get("searchTotal") or []:
        if not isinstance(item, dict):
            continue
        url = canonical_official_url(str(item.get("url") or "").strip())
        if not url or url in seen or not is_official_url(url):
            continue
        seen.add(url)
        hits.append(
            {
                "url": url,
                "title": _html.unescape(_HTML_TAG_RE.sub("", str(item.get("title") or ""))).strip(),
                "published_at": str(item.get("pubDate") or ""),
            }
        )
        if len(hits) >= limit:
            break
    return hits


def search_supplemental_official_documents(query: str, *, limit: int = 3) -> list[dict]:
    """Discovery only. Snippets never become official clauses without a body fetch."""
    from .supplemental_search import get_search_client, build_official_query
    if not query or limit <= 0:
        return []
    try:
        receipt = get_search_client().search(build_official_query(query), count=10)
        if receipt.get("status") != "ok":
            return []
        hits = []
        seen = set()
        for row in receipt.get("results", []):
            url = canonical_official_url(row.get("url", ""))
            if is_official_url(url) and url not in seen:
                seen.add(url)
                hits.append({**row, "url": url, "provider": "deepseek_search_api", "evidence_type": "search_result", "observed_at": receipt.get("observed_at", "")})
                if len(hits) >= limit:
                    break
        return hits
    except Exception:
        return []
