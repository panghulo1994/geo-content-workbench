"""
GEO 核心正文服务模块 (citation_article_body.py)
包含:
1. 规范化文章身份 (parse_article_identity)
2. 工业级提取器 (HardenedWeChatParser 与 extract_article_hardened)
3. 数据库原子存储与关联服务 (store_article_snapshot_and_link)
4. 归档与离线重放验证 (replay_archived_snapshot)
"""

import datetime
import gzip
import hashlib
import json
import os
import re
import urllib.parse
import zlib
from html.parser import HTMLParser
from typing import Optional, Dict, Any, Tuple
import sqlite3
from pathlib import Path
from contextlib import contextmanager

VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
BLOCK_TAGS = {"p", "section", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "table", "blockquote"}

SYSTEM_NOISE_LINES = {
    "预览时标签不可点", "收录于合集", "微信公众平台", "阅读原文",
    "轻点两下取消赞", "轻点两下取消在看", "分享", "留言", "收藏", "听过", "赞", "在看"
}

def parse_wechat_article_identity(url: str) -> Tuple[str, str]:
    """Validate an article URL before using it as a durable identity or fetch target."""
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        raise ValueError('invalid article URL')
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme not in {'http','https'} or parsed.netloc.lower() != 'mp.weixin.qq.com'
            or not re.fullmatch(r'/s(?:/[A-Za-z0-9_-]+)?', parsed.path)):
        raise ValueError('not a public WeChat article URL')
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    keys = {'__biz','mid','idx'}
    if keys.intersection(qs) and (not {'__biz','mid'}.issubset(qs) or
            any(len(qs[k]) != 1 for k in keys.intersection(qs))):
        raise ValueError('ambiguous article identity')
    biz = qs.get("__biz", [""])[0]
    mid = qs.get("mid", [""])[0]
    idx = qs.get("idx", [""])[0]
    if biz and mid:
        if not re.fullmatch(r'[A-Za-z0-9_+/=-]+', biz) or not mid.isascii() or not mid.isdigit() or int(mid) < 1:
            raise ValueError('invalid article identity')
        idx = idx or '1'
        if not idx.isascii() or not idx.isdigit() or int(idx) < 1:
            raise ValueError('invalid article index')
        canonical = 'https://mp.weixin.qq.com/s?' + urllib.parse.urlencode(
            {'__biz':biz,'mid':str(int(mid)),'idx':str(int(idx))})
        return 'wechat:' + hashlib.sha256(canonical.encode()).hexdigest(), canonical
    if keys.intersection(qs):
        raise ValueError('empty article identity')
    tracking = {'scene','from','isappinstalled','subscene','clicktime','enterid','sessionid','ascene','wx_header','devicetype','version','lang','nettype'}
    query = urllib.parse.urlencode(sorted((k,v) for k,values in qs.items() if k not in tracking for v in values))
    if parsed.path == '/s' and not query:
        raise ValueError('article identity missing')
    canonical = urllib.parse.urlunsplit(('https','mp.weixin.qq.com',parsed.path,query,''))
    return 'wechat_unresolved:' + hashlib.sha256(canonical.encode()).hexdigest(), canonical

def parse_toutiao_article_identity(url: str) -> Tuple[str, str, str]:
    """
    解析并校验今日头条长文 / 微头条 URL 身份：
    返回 (article_identity, canonical_url, content_kind)
    """
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        raise ValueError("invalid article URL")
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc.lower()
    if parsed.scheme not in {"http", "https"} or not (
        host == "toutiao.com" or host.endswith(".toutiao.com")
    ):
        raise ValueError("not a public Toutiao URL")
    path = parsed.path or ""
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    # 显式排除作者主页、话题、搜索、视频及创作后台
    if re.search(r"/(?:c/user|user/token|search|hashtag|video|ixigua)/", path, re.IGNORECASE) or host.startswith("mp."):
        raise ValueError("non-article Toutiao URL")

    m_micro = re.search(r"^/w/(\d{10,22})/?$", path)
    if m_micro:
        item_id = str(int(m_micro.group(1)))
        return (
            f"toutiao:{item_id}",
            f"https://www.toutiao.com/w/{item_id}/",
            "micro",
        )

    m_ambig = re.search(r"^/(?:item|group|i)/(\d{10,22})/?$", path)
    if m_ambig:
        item_id = str(int(m_ambig.group(1)))
        # /item/ 与 /group/ 既可能是长文也可能是微头条，规范 URL 先保留原始通用形态，内容形态标记为 ambiguous，由响应 JSON 自动定型
        return (
            f"toutiao:{item_id}",
            f"https://www.toutiao.com/item/{item_id}/",
            "ambiguous",
        )

    m_art = re.search(r"^/article/(\d{10,22})/?$", path) or re.search(
        r"^/a(\d{10,22})/?$", path
    )
    if m_art:
        item_id = str(int(m_art.group(1)))
        return (
            f"toutiao:{item_id}",
            f"https://www.toutiao.com/article/{item_id}/",
            "article",
        )

    # 兼容移动端详情 API URL: /i{id}/info/... 或 /w/i{id}/info/...
    m_info_micro = re.search(r"^/w/i(\d{10,22})/info/", path)
    if m_info_micro:
        item_id = str(int(m_info_micro.group(1)))
        return (
            f"toutiao:{item_id}",
            f"https://www.toutiao.com/w/{item_id}/",
            "micro",
        )
    m_info_art = re.search(r"^/i(\d{10,22})/info/", path)
    if m_info_art:
        item_id = str(int(m_info_art.group(1)))
        return (
            f"toutiao:{item_id}",
            f"https://www.toutiao.com/article/{item_id}/",
            "article",
        )

    for key in ("thread_id", "weitoutiao_id"):
        vals = qs.get(key) or []
        if len(vals) == 1 and vals[0].isascii() and vals[0].isdigit() and len(vals[0]) >= 10:
            item_id = str(int(vals[0]))
            return (
                f"toutiao:{item_id}",
                f"https://www.toutiao.com/w/{item_id}/",
                "micro",
            )
    for key in ("group_id", "item_id", "article_id"):
        vals = qs.get(key) or []
        if len(vals) == 1 and vals[0].isascii() and vals[0].isdigit() and len(vals[0]) >= 10:
            item_id = str(int(vals[0]))
            return (
                f"toutiao:{item_id}",
                f"https://www.toutiao.com/article/{item_id}/",
                "article",
            )

    raise ValueError("not a supported Toutiao article or micro-post URL")


def parse_article_identity(url: str, platform_tag: Optional[str] = None) -> Dict[str, str]:
    """
    统一的多平台作品身份解析分发器。
    返回 dict:
      - platform_tag: 'wechat' | 'toutiao'
      - content_kind: 'article' | 'micro'
      - article_identity: 唯一身份键
      - canonical_url: 规范化 URL
    """
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        raise ValueError("invalid article URL")
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc.lower()
    inferred = platform_tag
    if not inferred:
        if host == "mp.weixin.qq.com":
            inferred = "wechat"
        elif host == "toutiao.com" or host.endswith(".toutiao.com"):
            inferred = "toutiao"
        else:
            raise ValueError("unsupported article platform")

    if inferred == "wechat":
        identity, canonical = parse_wechat_article_identity(url)
        return {
            "platform_tag": "wechat",
            "content_kind": "article",
            "article_identity": identity,
            "canonical_url": canonical,
        }
    if inferred == "toutiao":
        identity, canonical, content_kind = parse_toutiao_article_identity(url)
        return {
            "platform_tag": "toutiao",
            "content_kind": content_kind,
            "article_identity": identity,
            "canonical_url": canonical,
        }
    raise ValueError(f"unsupported platform_tag: {inferred}")


def build_toutiao_fetch_url(url: str) -> Tuple[str, str, str]:
    """根据头条原 URL 生成移动端详情 JSON 接口 URL，返回 (fetch_url, article_identity, content_kind)。"""
    info = parse_article_identity(url, platform_tag="toutiao")
    item_id = info["article_identity"].split(":", 1)[1]
    content_kind = info["content_kind"]
    # 2026-10-12 实查 /w/i{id}/info/v2/ 返回通用 404；长文与微头条详情都在 /i{id}/info/v2/。
    return f"https://m.toutiao.com/i{item_id}/info/v2/", info["article_identity"], content_kind


def validate_citation_source(connection, url, source_type, ordinary_source_id=None,
                             baseline_snapshot_id=None, baseline_source_index=None):
    original_info = parse_article_identity(url)
    original_identity = original_info['article_identity']
    platform_tag = original_info['platform_tag']
    if source_type == 'ordinary':
        if (type(ordinary_source_id) is not int or ordinary_source_id < 1 or
                baseline_snapshot_id is not None or baseline_source_index is not None):
            raise ValueError('invalid ordinary source parameters')
        row = connection.execute('SELECT url FROM geo_citation_sources WHERE id=?',(ordinary_source_id,)).fetchone()
        if not row or parse_article_identity(row[0], platform_tag=platform_tag)['article_identity'] != original_identity:
            raise ValueError('ordinary source absent or URL mismatch')
    elif source_type == 'baseline':
        if (ordinary_source_id is not None or not isinstance(baseline_snapshot_id,str) or not baseline_snapshot_id or
                type(baseline_source_index) is not int or baseline_source_index < 0):
            raise ValueError('invalid baseline source parameters')
        row = connection.execute('''SELECT b.snapshot_json FROM industry_baseline_snapshots b
            JOIN industry_baseline_attempts a ON a.attempt_id=b.attempt_id
            JOIN industry_baseline_slots s ON s.slot_id=a.slot_id
            WHERE b.snapshot_id=? AND s.selected_snapshot_id=b.snapshot_id AND s.status='valid' ''',
            (baseline_snapshot_id,)).fetchone()
        if not row:
            raise ValueError('baseline snapshot is not selected valid evidence')
        try:
            data = json.loads(row[0])
            sources = data['sources']
            source = sources[baseline_source_index]
            if (data.get('quality_accepted') is not True or not isinstance(sources,list) or
                    not isinstance(source,dict) or
                    parse_article_identity(source['url'], platform_tag=platform_tag)['article_identity'] != original_identity):
                raise ValueError('baseline URL mismatch')
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError('invalid baseline snapshot sources') from exc
    else:
        raise ValueError('unknown citation source type')

@contextmanager
def _article_savepoint(connection):
    connection.execute('SAVEPOINT citation_article_store')
    try:
        yield
    except BaseException:
        connection.execute('ROLLBACK TO citation_article_store')
        connection.execute('RELEASE citation_article_store')
        raise
    else:
        connection.execute('RELEASE citation_article_store')

class HardenedWeChatParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_target_container = False
        self.container_found = False
        self.container_root_tag = None
        self.tag_stack = []
        self.container_closed_properly = False
        self.structural_warning = False

        self.in_title = False
        self.title_stack = []
        self.in_author = False
        self.author_stack = []
        self.skip_depth = 0

        self.title_parts = []
        self.author_parts = []
        self.content_chunks = []
        self.image_count = 0

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        attr_dict = {k.lower(): (v or "") for k, v in attrs}

        if t in ("script", "style", "noscript", "svg", "iframe"):
            self.skip_depth += 1
            return

        elem_id = attr_dict.get("id", "")
        elem_cls = attr_dict.get("class", "")

        if not self.in_title and (elem_id == "activity-name" or "rich_media_title" in elem_cls):
            self.in_title = True
            self.title_stack = [t]
        elif self.in_title and t not in VOID_TAGS:
            self.title_stack.append(t)

        if not self.in_author and elem_id == "js_name":
            self.in_author = True
            self.author_stack = [t]
        elif self.in_author and t not in VOID_TAGS:
            self.author_stack.append(t)

        if not self.container_found:
            if elem_id == "js_content" or ("rich_media_content" in elem_cls and "js_underline_content" in elem_cls):
                self.in_target_container = True
                self.container_found = True
                self.container_root_tag = t
                self.tag_stack = [t]
                return
        elif self.in_target_container:
            if t not in VOID_TAGS:
                self.tag_stack.append(t)

            if t == "img":
                self.image_count += 1
            elif t in BLOCK_TAGS or t == "br":
                self.content_chunks.append("\n")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg", "iframe"):
            if self.skip_depth > 0:
                self.skip_depth -= 1
            return

        if self.in_title and t not in VOID_TAGS:
            if self.title_stack and self.title_stack[-1] == t:
                self.title_stack.pop()
            elif t in self.title_stack:
                while self.title_stack and self.title_stack[-1] != t:
                    self.title_stack.pop()
                if self.title_stack:
                    self.title_stack.pop()
            if not self.title_stack:
                self.in_title = False

        if self.in_author and t not in VOID_TAGS:
            if self.author_stack and self.author_stack[-1] == t:
                self.author_stack.pop()
            elif t in self.author_stack:
                while self.author_stack and self.author_stack[-1] != t:
                    self.author_stack.pop()
                if self.author_stack:
                    self.author_stack.pop()
            if not self.author_stack:
                self.in_author = False

        if self.in_target_container:
            if t in VOID_TAGS:
                return

            if len(self.tag_stack) == 1:
                if t == self.container_root_tag:
                    self.tag_stack.pop()
                    self.in_target_container = False
                    self.container_closed_properly = True
                else:
                    self.structural_warning = True
            elif len(self.tag_stack) > 1:
                if self.tag_stack[-1] == t:
                    self.tag_stack.pop()
                    if t in BLOCK_TAGS:
                        self.content_chunks.append("\n")
                elif t in self.tag_stack[1:]:
                    self.structural_warning = True
                    while len(self.tag_stack) > 1 and self.tag_stack[-1] != t:
                        self.tag_stack.pop()
                    if len(self.tag_stack) > 1 and self.tag_stack[-1] == t:
                        self.tag_stack.pop()
                    if t in BLOCK_TAGS:
                        self.content_chunks.append("\n")
                elif t == self.container_root_tag:
                    self.structural_warning = True
                    self.tag_stack.clear()
                    self.in_target_container = False
                    self.container_closed_properly = True
                else:
                    self.structural_warning = True

    def handle_data(self, data):
        if self.skip_depth > 0:
            return
        if self.in_title:
            self.title_parts.append(data)
        if self.in_author:
            self.author_parts.append(data)
        if self.in_target_container:
            self.content_chunks.append(data)

class HardenedToutiaoHtmlParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tag_stack = []
        self.content_chunks = []
        self.image_count = 0
        self.skip_depth = 0
        self.structural_warning = False

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg", "iframe"):
            self.skip_depth += 1
            return
        if self.skip_depth > 0:
            return
        if t not in VOID_TAGS:
            self.tag_stack.append(t)
        if t == "img":
            self.image_count += 1
        elif t in BLOCK_TAGS or t == "br":
            self.content_chunks.append("\n")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg", "iframe"):
            if self.skip_depth > 0:
                self.skip_depth -= 1
            return
        if self.skip_depth > 0:
            return
        if t in VOID_TAGS:
            return
        if self.tag_stack and self.tag_stack[-1] == t:
            self.tag_stack.pop()
            if t in BLOCK_TAGS:
                self.content_chunks.append("\n")
        elif t in self.tag_stack:
            self.structural_warning = True
            while self.tag_stack and self.tag_stack[-1] != t:
                self.tag_stack.pop()
            if self.tag_stack:
                self.tag_stack.pop()
            if t in BLOCK_TAGS:
                self.content_chunks.append("\n")
        else:
            self.structural_warning = True

    def handle_data(self, data):
        if self.skip_depth > 0:
            return
        self.content_chunks.append(data)

def strip_scripts_and_styles(html_text: str) -> str:
    clean = re.sub(r"<script.*?</script>", " ", html_text, flags=re.DOTALL | re.IGNORECASE)
    clean = re.sub(r"<style.*?</style>", " ", clean, flags=re.DOTALL | re.IGNORECASE)
    clean = re.sub(r"<noscript.*?</noscript>", " ", clean, flags=re.DOTALL | re.IGNORECASE)
    clean = re.sub(r"<svg.*?</svg>", " ", clean, flags=re.DOTALL | re.IGNORECASE)
    return clean

def extract_article_hardened(html_text: str, final_url: str = "", fallback_title: str = "", is_truncated: bool = False) -> Dict[str, Any]:
    if not html_text:
        return {"status": "empty_html", "reason": "empty_response", "completeness": "empty"}

    if final_url and ("/mp/wappoc_appmsgcaptcha" in final_url or "wappoc_appmsgcaptcha" in final_url):
        return {
            "status": "blocked_or_invalid",
            "reason": "anti_bot_challenge_captcha_redirect",
            "completeness": "blocked"
        }

    visible_html = strip_scripts_and_styles(html_text)

    has_explicit_error_page = False
    error_reason = None
    error_classes = re.findall(r'''\bclass\s*=\s*["']([^"']*)["']''',visible_html,re.IGNORECASE)
    if any({'weui-msg','weui_msg','icon_area'}.intersection(value.split()) for value in error_classes):
        if "链接已过期" in visible_html:
            has_explicit_error_page = True
            error_reason = "expired_link"
        elif "参数错误" in visible_html:
            has_explicit_error_page = True
            error_reason = "param_error"
        elif "该内容已被发布者删除" in visible_html or "该内容因违规无法查看" in visible_html or "此内容已被发布者删除" in visible_html:
            has_explicit_error_page = True
            error_reason = "deleted_or_banned"
        elif "请在微信客户端打开链接" in visible_html:
            has_explicit_error_page = True
            error_reason = "client_only_required"
        elif "操作过于频繁" in visible_html or "环境异常" in visible_html:
            has_explicit_error_page = True
            error_reason = "anti_bot_challenge"

    if has_explicit_error_page:
        return {
            "status": "blocked_or_invalid",
            "reason": error_reason,
            "completeness": "blocked"
        }

    parser = HardenedWeChatParser()
    parser.feed(html_text)

    raw_content = "".join(parser.content_chunks)
    lines = []
    for line in raw_content.splitlines():
        s = re.sub(r"\s+", " ", line).strip()
        if s and s not in SYSTEM_NOISE_LINES:
            lines.append(s)

    clean_text = "\n".join(lines)
    page_title = "".join(parser.title_parts).strip() or fallback_title
    author_name = "".join(parser.author_parts).strip() or None

    if not parser.container_found:
        visible_text = re.sub(r'<[^>]*>', ' ', visible_html)
        if any(token in visible_text for token in ('操作过于频繁','访问过于频繁','环境异常','验证码','完成验证','安全验证')):
            return {'status':'blocked_or_invalid','reason':'anti_bot_challenge','completeness':'blocked','page_title':page_title}
        if "链接已过期" in visible_html[:2000]:
            return {"status": "blocked_or_invalid", "reason": "expired_link", "completeness": "blocked", "page_title": page_title}
        if "参数错误" in visible_html[:2000]:
            return {"status": "blocked_or_invalid", "reason": "param_error", "completeness": "blocked", "page_title": page_title}
        return {
            "status": "no_article_container",
            "reason": "missing_js_content",
            "completeness": "missing",
            "page_title": page_title,
            "image_count": parser.image_count
        }

    non_ws_text = re.sub(r"\s+", "", clean_text)
    char_count = len(non_ws_text)
    chinese_char_count = len(re.findall(r"[\u4e00-\u9fa5]", clean_text))
    paragraph_count = len(lines)

    if parser.structural_warning:
        completeness = 'structural_warning'
    elif not parser.container_closed_properly:
        completeness = 'truncated_container_warning' if is_truncated else 'unclosed_container_warning'
    elif char_count < 80 and parser.image_count >= 2:
        completeness = "image_heavy_article"
    elif char_count < 80:
        completeness = "short_snippet_or_notice"
    else:
        completeness = "full"

    full_text_sha256 = hashlib.sha256(clean_text.encode("utf-8")).hexdigest() if clean_text else None

    return {
        "status": "extracted",
        "completeness": completeness,
        "page_title": page_title,
        "author_name": author_name,
        "char_count_no_ws": char_count,
        "chinese_char_count": chinese_char_count,
        "paragraph_count": paragraph_count,
        "image_count": parser.image_count,
        "container_closed_properly": parser.container_closed_properly,
        "structural_warning": parser.structural_warning,
        "full_text_sha256": full_text_sha256,
        "full_text": clean_text
    }
def _collect_toutiao_candidate_ids(node: Any, keys: Tuple[str, ...]) -> list[str]:
    out: list[str] = []
    if isinstance(node, dict):
        for k in keys:
            v = node.get(k)
            if v is None or isinstance(v, (dict, list, bool)):
                continue
            sv = str(v).strip()
            if sv.isascii() and sv.isdigit() and 10 <= len(sv) <= 22:
                out.append(str(int(sv)))
    return out


def _has_toutiao_restriction_flag(node: Any) -> Optional[str]:
    if not isinstance(node, dict):
        return None
    for key in (
        "is_deleted",
        "is_restricted",
        "need_login",
        "need_pay",
        "is_paid",
        "is_preview",
        "ban_status",
    ):
        val = node.get(key)
        if val is True or (isinstance(val, int) and val > 0) or (isinstance(val, str) and val.strip().lower() in ("1", "true", "yes")):
            return key
    return None


def _parse_toutiao_html_fragment(html_content: str) -> Tuple[str, int, bool]:
    parser = HardenedToutiaoHtmlParser()
    try:
        parser.feed(html_content)
        leftover = getattr(parser, "rawdata", "") or ""
        parser.close()
        html_broken = (
            parser.structural_warning
            or len(parser.tag_stack) > 0
            or parser.skip_depth > 0
            or ("<" in leftover)
        )
    except Exception:
        html_broken = True
    raw_content = "".join(parser.content_chunks)
    if "<" in raw_content or ">" in raw_content:
        if re.search(r"<[A-Za-z/!][^>]*$", raw_content):
            html_broken = True
    lines = []
    for line in raw_content.splitlines():
        s = re.sub(r"\s+", " ", line).strip()
        if s:
            lines.append(s)
    return "\n".join(lines), parser.image_count, html_broken


def _toutiao_envelope_block(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """旧接口用 message=success/ok；现行详情接口用 success=true 且没有 message。两者冲突时拒绝。"""
    message = data.get("message")
    success = data.get("success")
    message_ok = message in ("success", "ok")
    if message is not None and not message_ok:
        return {"status": "blocked_or_invalid", "reason": f"api_message_{message}", "completeness": "blocked"}
    if success is False:
        return {"status": "blocked_or_invalid", "reason": "api_success_false", "completeness": "blocked"}
    if message_ok or success is True:
        return None
    return {"status": "blocked_or_invalid", "reason": f"api_message_{message}", "completeness": "blocked"}


def extract_toutiao_article_hardened(
    data: Dict[str, Any], raw_url: str = "", fallback_title: str = "", is_truncated: bool = False
) -> Dict[str, Any]:
    """
    解析今日头条长文 (m.toutiao.com/i{id}/info/v2/ 响应 JSON)
    """
    if not isinstance(data, dict):
        return {"status": "fetch_error", "reason": "invalid_json_response", "completeness": "empty"}
    blocked = _toutiao_envelope_block(data)
    if blocked:
        return blocked
    article_data = data.get("data")
    if not isinstance(article_data, dict):
        return {"status": "no_article_container", "reason": "missing_data_node", "completeness": "missing"}

    restricted_flag = _has_toutiao_restriction_flag(article_data)
    if restricted_flag:
        return {
            "status": "blocked_or_invalid",
            "reason": f"restricted_payload:{restricted_flag}",
            "completeness": "blocked",
        }

    candidate_ids = _collect_toutiao_candidate_ids(article_data, ("gid", "group_id", "item_id", "id", "thread_id"))
    unique_ids = list(dict.fromkeys(candidate_ids))
    if len(unique_ids) > 1:
        return {
            "status": "blocked_or_invalid",
            "reason": f"conflicting_article_ids:{','.join(unique_ids)}",
            "completeness": "blocked",
        }
    resp_gid = unique_ids[0] if unique_ids else ""

    html_content = article_data.get("content") or ""
    raw_title = (article_data.get("title") or "").strip()
    page_title = raw_title or fallback_title
    author_name = (
        article_data.get("source")
        or article_data.get("user_info", {}).get("name")
        or article_data.get("media_user", {}).get("screen_name")
    )
    published_at_raw = article_data.get("publish_time") or article_data.get("sub_abstract_time")
    published_at = str(published_at_raw) if published_at_raw else None

    if not html_content:
        return {
            "status": "no_article_container",
            "reason": "empty_content_field",
            "completeness": "missing",
            "page_title": page_title,
            "author_name": author_name,
            "published_at": published_at,
            "title_source": "extracted" if raw_title else ("source_citation" if fallback_title else "none"),
            "article_gid": resp_gid,
            "content_kind": "article",
        }

    clean_text, image_count, html_broken = _parse_toutiao_html_fragment(html_content)

    non_ws_text = re.sub(r"\s+", "", clean_text)
    char_count = len(non_ws_text)
    chinese_char_count = len(re.findall(r"[\u4e00-\u9fa5]", clean_text))
    paragraph_count = len(clean_text.splitlines()) if clean_text else 0

    if is_truncated:
        completeness = "truncated_container_warning"
    elif html_broken:
        completeness = "short_snippet_or_notice"
    elif char_count < 80 and image_count >= 2:
        completeness = "image_heavy_article"
    elif char_count < 80:
        completeness = "short_snippet_or_notice"
    else:
        completeness = "full"

    full_text_sha256 = hashlib.sha256(clean_text.encode("utf-8")).hexdigest() if clean_text else None

    return {
        "status": "extracted",
        "completeness": completeness,
        "content_kind": "article",
        "page_title": page_title,
        "author_name": author_name,
        "published_at": published_at,
        "char_count_no_ws": char_count,
        "chinese_char_count": chinese_char_count,
        "paragraph_count": paragraph_count,
        "image_count": image_count,
        "container_closed_properly": (not html_broken) and (not is_truncated),
        "structural_warning": html_broken or bool(is_truncated),
        "full_text_sha256": full_text_sha256,
        "full_text": clean_text,
        "title_source": "extracted" if raw_title else ("source_citation" if fallback_title else "none"),
        "article_gid": resp_gid,
    }


def extract_toutiao_micro_hardened(
    data: Dict[str, Any], raw_url: str = "", fallback_title: str = "", is_truncated: bool = False
) -> Dict[str, Any]:
    """
    解析今日头条微头条（现行详情为 m.toutiao.com/i{id}/info/v2/，响应含 thread）
    微头条通常无独立标题，正文在 thread.thread_base.content 或 thread.content 中。
    严禁无标题时伪造虚假标题，若无独立标题则采用 fallback_title (标记 title_source='source_citation') 或 None。
    """
    if not isinstance(data, dict):
        return {"status": "fetch_error", "reason": "invalid_json_response", "completeness": "empty"}
    blocked = _toutiao_envelope_block(data)
    if blocked:
        return blocked
    thread_data = data.get("data")
    if not isinstance(thread_data, dict):
        return {"status": "no_article_container", "reason": "missing_data_node", "completeness": "missing"}

    thread_obj = thread_data.get("thread") if isinstance(thread_data.get("thread"), dict) else thread_data
    thread_base = thread_obj.get("thread_base") if isinstance(thread_obj.get("thread_base"), dict) else {}

    for obj in (thread_base, thread_obj, thread_data):
        restricted_flag = _has_toutiao_restriction_flag(obj)
        if restricted_flag:
            return {
                "status": "blocked_or_invalid",
                "reason": f"restricted_payload:{restricted_flag}",
                "completeness": "blocked",
            }

    candidate_ids = (
        _collect_toutiao_candidate_ids(thread_base, ("gid", "id", "thread_id", "group_id", "item_id"))
        + _collect_toutiao_candidate_ids(thread_obj, ("gid", "thread_id", "id", "group_id", "item_id"))
        + _collect_toutiao_candidate_ids(thread_data, ("gid", "id", "thread_id", "group_id", "item_id"))
    )
    unique_ids = list(dict.fromkeys(candidate_ids))
    if len(unique_ids) > 1:
        return {
            "status": "blocked_or_invalid",
            "reason": f"conflicting_article_ids:{','.join(unique_ids)}",
            "completeness": "blocked",
        }
    resp_gid = unique_ids[0] if unique_ids else ""

    content = (thread_base.get("content") or thread_obj.get("content") or "").strip()
    author_name = (
        thread_base.get("user", {}).get("name")
        or thread_obj.get("user_info", {}).get("name")
        or thread_data.get("source")
    )
    create_time = thread_base.get("create_time") or thread_obj.get("create_time")
    published_at = str(create_time) if create_time else None

    if not content:
        raw_title = (thread_base.get("title") or thread_obj.get("title") or "").strip()
        return {
            "status": "no_article_container",
            "reason": "empty_content_field",
            "completeness": "missing",
            "page_title": raw_title or fallback_title or "",
            "author_name": author_name,
            "published_at": published_at,
            "title_source": "extracted" if raw_title else ("source_citation" if fallback_title else "none"),
            "article_gid": resp_gid,
            "content_kind": "micro",
        }

    has_html_markup = bool(re.search(r"<[A-Za-z!/][^>]*>", content) or re.search(r"<[A-Za-z/!][^>]*$", content))
    if has_html_markup:
        clean_text, image_count, html_broken = _parse_toutiao_html_fragment(content)
    else:
        image_count = 0
        html_broken = False
        lines = []
        for line in content.splitlines():
            s = re.sub(r"[ \t]+", " ", line).strip()
            if s:
                lines.append(s)
        clean_text = "\n".join(lines)

    raw_title = (thread_base.get("title") or thread_obj.get("title") or "").strip()
    norm_title = re.sub(r"\s+", "", raw_title)
    norm_body = re.sub(r"\s+", "", clean_text)
    is_mirror_title = bool(norm_title and norm_body and (norm_title == norm_body or norm_body.startswith(norm_title)))
    if raw_title and not is_mirror_title:
        page_title = raw_title
        title_source = "extracted"
    elif fallback_title:
        page_title = fallback_title
        title_source = "source_citation"
    else:
        page_title = ""
        title_source = "none"

    non_ws_text = re.sub(r"\s+", "", clean_text)
    char_count = len(non_ws_text)
    chinese_char_count = len(re.findall(r"[\u4e00-\u9fa5]", clean_text))
    paragraph_count = len(clean_text.splitlines()) if clean_text else 0

    if is_truncated:
        completeness = "truncated_container_warning"
    elif html_broken:
        completeness = "short_snippet_or_notice"
    elif chinese_char_count < 10:
        completeness = "short_snippet_or_notice"
    else:
        completeness = "full"

    full_text_sha256 = hashlib.sha256(clean_text.encode("utf-8")).hexdigest() if clean_text else None

    return {
        "status": "extracted",
        "completeness": completeness,
        "content_kind": "micro",
        "page_title": page_title,
        "author_name": author_name,
        "published_at": published_at,
        "char_count_no_ws": char_count,
        "chinese_char_count": chinese_char_count,
        "paragraph_count": paragraph_count,
        "image_count": image_count,
        "container_closed_properly": (not html_broken) and (not is_truncated),
        "structural_warning": html_broken or bool(is_truncated),
        "full_text_sha256": full_text_sha256,
        "full_text": clean_text,
        "title_source": title_source,
        "article_gid": resp_gid,
    }


def _store_article_snapshot_and_link(
    connection: sqlite3.Connection,
    url: str,
    final_url: str,
    title: str,
    source_type: str,
    ordinary_source_id: Optional[int] = None,
    baseline_snapshot_id: Optional[str] = None,
    baseline_source_index: Optional[int] = None,
    extraction_result: Optional[Dict[str, Any]] = None,
    raw_html_sha256: Optional[str] = None,
    raw_archive_path: Optional[str] = None,
    charset: str = "utf-8",
    status_code: int = 200,
    is_truncated: bool = False,
    fetched_at: Optional[str] = None,
    platform_tag: Optional[str] = None,
    raw_format: str = "html",
) -> Tuple[int, int]:
    """
    存储正文快照并建立双入口关联。
    支持 wechat 与 toutiao 多平台。
    返回 (article_id, snapshot_id)。
    完全在现有事务中执行，不破坏原子性。
    """
    now_str = fetched_at or datetime.datetime.now(datetime.timezone.utc).isoformat()
    target_url = final_url if (extraction_result and extraction_result.get('status') == 'extracted' and final_url) else url
    parsed_id = parse_article_identity(target_url, platform_tag=platform_tag)
    orig_id = parse_article_identity(url, platform_tag=platform_tag)
    identity = parsed_id["article_identity"]
    canonical_url = orig_id["canonical_url"] if orig_id["article_identity"] == identity else parsed_id["canonical_url"]
    plat = parsed_id["platform_tag"]
    explicit_kind = extraction_result.get("content_kind") if isinstance(extraction_result, dict) else None
    if explicit_kind in ("article", "micro"):
        content_kind = explicit_kind
    else:
        content_kind = orig_id["content_kind"] if orig_id["content_kind"] in ("article", "micro") else parsed_id["content_kind"]
        if content_kind not in ("article", "micro"):
            if extraction_result and extraction_result.get("status") == "extracted":
                content_kind = "micro" if extraction_result.get("title_source") == "source_citation" else "article"
            else:
                content_kind = "article"
    if content_kind == "micro" and plat == "toutiao" and "/w/" not in canonical_url:
        gid = identity.split(":", 1)[-1]
        canonical_url = f"https://www.toutiao.com/w/{gid}/"

    author_name = extraction_result.get("author_name") if extraction_result else None
    page_title = extraction_result.get("page_title") if extraction_result else title
    title_src = extraction_result.get("title_source", "extracted" if page_title else "none") if extraction_result else "extracted"
    published_at = extraction_result.get("published_at") if extraction_result else None
    row = connection.execute(
        "SELECT id, content_kind, title_source FROM citation_articles WHERE article_identity = ?",
        (identity,)
    ).fetchone()
    if row:
        article_id = row[0]
        if explicit_kind in ("article", "micro") and extraction_result and extraction_result.get("status") == "extracted":
            if row[1] != content_kind or row[2] == "none":
                connection.execute(
                    """
                    UPDATE citation_articles
                    SET content_kind = ?, canonical_url = ?,
                        title = CASE WHEN title_source = 'none' AND ? != '' THEN ? ELSE title END,
                        title_source = CASE WHEN title_source = 'none' THEN ? ELSE title_source END,
                        author_name = COALESCE(author_name, ?),
                        published_at = COALESCE(published_at, ?)
                    WHERE id = ?
                    """,
                    (
                        content_kind,
                        canonical_url,
                        page_title or title or "",
                        page_title or title or "",
                        title_src,
                        author_name,
                        published_at,
                        article_id,
                    ),
                )
    else:
        cur = connection.execute(
            """
            INSERT INTO citation_articles (
                platform_tag, content_kind, article_identity, canonical_url,
                title, title_source, author_name, published_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (plat, content_kind, identity, canonical_url, page_title or title or "", title_src, author_name, published_at, now_str)
        )
        article_id = cur.lastrowid

    # 2. 检查尝试序号 (追加式)
    seq_row = connection.execute(
        "SELECT MAX(attempt_seq) FROM citation_article_snapshots WHERE article_id = ?",
        (article_id,)
    ).fetchone()
    next_seq = (seq_row[0] or 0) + 1

    # 3. 插入快照
    st = extraction_result.get("status", "unknown") if extraction_result else "unknown"
    comp = extraction_result.get("completeness", "unknown") if extraction_result else "unknown"
    err = extraction_result.get("reason") if extraction_result else None
    ft = extraction_result.get("full_text") if extraction_result else None
    ft_sha = extraction_result.get("full_text_sha256") if extraction_result else None
    cc = extraction_result.get("char_count_no_ws") if extraction_result else None
    zh_cc = extraction_result.get("chinese_char_count") if extraction_result else None
    p_cnt = extraction_result.get("paragraph_count") if extraction_result else None
    img_cnt = extraction_result.get("image_count") if extraction_result else None

    snap_cur = connection.execute(
        """
        INSERT INTO citation_article_snapshots (
            article_id, attempt_seq, fetch_url, final_url, status_code, charset,
            raw_html_sha256, raw_archive_path, full_text, full_text_sha256,
            char_count, chinese_char_count, paragraph_count, image_count,
            completeness, fetch_status, error_reason, is_truncated, fetched_at,
            raw_format
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            article_id, next_seq, url, final_url or url, status_code, charset,
            raw_html_sha256, raw_archive_path, ft, ft_sha,
            cc, zh_cc, p_cnt, img_cnt,
            comp, st, err, 1 if is_truncated else 0, now_str,
            raw_format
        )
    )
    snapshot_id = snap_cur.lastrowid

    # 4. 建立来源关联 (若尚未关联)
    if source_type == "ordinary" and ordinary_source_id:
        link_exists = connection.execute(
            "SELECT id FROM citation_source_article_links WHERE ordinary_source_id = ? AND article_id = ?",
            (ordinary_source_id, article_id)
        ).fetchone()
        if not link_exists:
            connection.execute(
                """
                INSERT INTO citation_source_article_links (source_type, ordinary_source_id, article_id, linked_at)
                VALUES ('ordinary', ?, ?, ?)
                """,
                (ordinary_source_id, article_id, now_str)
            )
    elif source_type == "baseline" and baseline_snapshot_id:
        link_exists = connection.execute(
            "SELECT id FROM citation_source_article_links WHERE baseline_snapshot_id = ? AND baseline_source_index = ? AND article_id = ?",
            (baseline_snapshot_id, baseline_source_index, article_id)
        ).fetchone()
        if not link_exists:
            connection.execute(
                """
                INSERT INTO citation_source_article_links (source_type, baseline_snapshot_id, baseline_source_index, article_id, linked_at)
                VALUES ('baseline', ?, ?, ?, ?)
                """,
                (baseline_snapshot_id, baseline_source_index, article_id, now_str)
            )

    return article_id, snapshot_id


MAX_REPLAY_RESPONSE_BYTES = 3 * 1024 * 1024


def _local_absolute_archive_path(path: Path) -> bool:
    return path.is_absolute() and not path.drive.startswith(chr(92)) and not str(path).startswith('//')


def resolve_citation_archive(path: Path, root: Path) -> Path:
    """Resolve a recorded archive path to its current readable location.

    Recorded raw_archive_path values are historical evidence and stay untouched;
    bytes relocated by the workspace unification resolve through the exact-path +
    stored-sha relocation manifest (tax_agents.evidence_relocation contract,
    shared with the cloud source-sync reader and the evidence-file/screenshot
    routes). Links and reparse points are rejected; missing stays missing.
    """
    if not _local_absolute_archive_path(Path(path)) or not _local_absolute_archive_path(Path(root)):
        raise ValueError('network/device archive paths are forbidden')
    try:
        from tax_agents.evidence_relocation import resolve_evidence_path
    except ImportError as exc:
        raise ValueError('evidence relocation contract unavailable') from exc
    return resolve_evidence_path(str(path), root)


def configured_wechat_archive_root(connection) -> Optional[str]:
    """Only persisted consumer roots authorize compatibility replay; never guess."""
    roots = set()
    try:
        for table, clause in (('citation_body_fetch_platform_control', "platform_tag='wechat'"),
                              ('citation_body_fetch_control', 'id=1')):
            exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if exists:
                row = connection.execute(f'SELECT archive_root FROM {table} WHERE {clause}').fetchone()
                if row and row[0]:
                    root = Path(row[0])
                    if not _local_absolute_archive_path(root):
                        return None
                    resolved = root.resolve(strict=True)
                    if not resolved.is_dir():
                        return None
                    roots.add(str(resolved))
    except (OSError, ValueError, RuntimeError):
        return None
    return next(iter(roots)) if len(roots) == 1 else None


def prove_wechat_body_after_response_limit(expected: Dict[str, Any], *, archive_root: Optional[str]) -> bool:
    """Prove closed body from bounded archived HTML without changing immutable rows.

    The fetch-size flag describes the response, whose tail may contain scripts
    after js_content. A proof never relaxes JSON or an actually truncated body.
    """
    if expected.get('platform_tag') != 'wechat' or expected.get('raw_format') != 'html' or not archive_root:
        return False
    try:
        root = Path(archive_root)
        path = Path(expected.get('raw_archive_path') or '')
        if not _local_absolute_archive_path(root) or not _local_absolute_archive_path(path):
            return False
        root = root.resolve(strict=True)
        path = resolve_citation_archive(path, root)
        if not root.is_dir() or not path.is_file() or not path.is_relative_to(root):
            return False
        with gzip.open(path, 'rb') as source:
            raw = source.read(MAX_REPLAY_RESPONSE_BYTES + 1)
        if not raw or len(raw) > MAX_REPLAY_RESPONSE_BYTES or hashlib.sha256(raw).hexdigest() != expected.get('raw_html_sha256'):
            return False
        result = classify_article_response(raw, expected.get('fetch_url'), expected.get('final_url'),
            expected.get('status_code'), expected.get('charset') or 'utf-8', True,
            platform_tag='wechat')
        text = result.get('full_text')
        return bool(result.get('status') == 'extracted' and result.get('completeness') == 'full'
            and result.get('container_closed_properly') is True and result.get('structural_warning') is False
            and isinstance(text, str) and text and text == expected.get('full_text')
            and result.get('full_text_sha256') == expected.get('full_text_sha256')
            and hashlib.sha256(text.encode('utf-8')).hexdigest() == expected.get('full_text_sha256'))
    except (OSError, EOFError, ValueError, TypeError, RuntimeError, zlib.error):
        return False


def store_article_snapshot_and_link(
    connection: sqlite3.Connection, url: str, final_url: str, title: str, source_type: str,
    ordinary_source_id: Optional[int] = None, baseline_snapshot_id: Optional[str] = None,
    baseline_source_index: Optional[int] = None, extraction_result: Optional[Dict[str, Any]] = None,
    raw_html_sha256: Optional[str] = None, raw_archive_path: Optional[str] = None,
    charset: str = 'utf-8', status_code: int = 200, is_truncated: bool = False,
    fetched_at: Optional[str] = None, platform_tag: Optional[str] = None,
    raw_format: str = 'html',
) -> Tuple[int, int]:
    """Validate source and evidence, then append snapshot/link atomically in the caller's transaction."""
    validate_citation_source(connection,url,source_type,ordinary_source_id,baseline_snapshot_id,baseline_source_index)
    result = dict(extraction_result or {})
    if result.get('status') not in {'extracted','blocked_or_invalid','empty_html','no_article_container','http_error','fetch_error'}:
        raise ValueError('invalid extraction status')
    if result.get('status') == 'extracted' and final_url:
        parsed_orig = parse_article_identity(url, platform_tag=platform_tag)
        parsed_final = parse_article_identity(final_url, platform_tag=platform_tag)
        if parsed_orig['article_identity'] != parsed_final['article_identity']:
            raise ValueError('final article identity differs from requested article')
    text = result.get('full_text')
    if result.get('status') == 'extracted' and not isinstance(text,str):
        raise ValueError('extracted body must retain original text')
    if result.get('completeness') == 'full' and (
            result.get('status') != 'extracted' or not text or
            result.get('container_closed_properly') is not True or result.get('structural_warning') is not False):
        raise ValueError('full body requires closed container without structural warnings')
    if result.get('completeness') == 'full' and is_truncated:
        platform = parse_article_identity(url, platform_tag=platform_tag)['platform_tag']
        expected = {'platform_tag':platform, 'raw_format':raw_format, 'raw_archive_path':raw_archive_path,
            'raw_html_sha256':raw_html_sha256, 'full_text':text, 'full_text_sha256':result.get('full_text_sha256'),
            'fetch_url':url, 'final_url':final_url, 'status_code':status_code, 'charset':charset}
        if not prove_wechat_body_after_response_limit(expected, archive_root=configured_wechat_archive_root(connection)):
            raise ValueError('truncated response requires proven closed WeChat body in configured archive')
    if text is not None:
        if not isinstance(text,str):
            raise ValueError('invalid extracted text')
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest() if text else None
        if result.get('full_text_sha256') != digest:
            raise ValueError('extracted text hash mismatch')
    if raw_archive_path is not None:
        path = Path(raw_archive_path)
        if not path.is_absolute() or not path.is_file() or not raw_html_sha256:
            raise ValueError('archive must be an existing absolute gzip file with hash')
        with gzip.open(path,'rb') as source:
            raw = source.read(MAX_REPLAY_RESPONSE_BYTES + 1)
        if len(raw) > MAX_REPLAY_RESPONSE_BYTES:
            raise ValueError('raw archive exceeds response limit')
        if hashlib.sha256(raw).hexdigest() != raw_html_sha256:
            raise ValueError('raw archive hash mismatch')
    with _article_savepoint(connection):
        return _store_article_snapshot_and_link(connection,url,final_url,title,source_type,
            ordinary_source_id,baseline_snapshot_id,baseline_source_index,result,raw_html_sha256,
            raw_archive_path,charset,status_code,is_truncated,fetched_at,platform_tag,raw_format)


def classify_article_response(raw, url, final_url, status_code, charset='utf-8', is_truncated=False, fallback_title='', platform_tag=None):
    """Classify archived HTTP metadata and original bytes with the same rules as live fetching."""
    final = final_url or url
    inferred_plat = platform_tag
    if not inferred_plat:
        parsed_host = urllib.parse.urlsplit(url).netloc.lower()
        if "toutiao.com" in parsed_host:
            inferred_plat = "toutiao"
        else:
            inferred_plat = "wechat"

    if inferred_plat == "wechat":
        if 'wappoc_appmsgcaptcha' in final.lower():
            return {'status':'blocked_or_invalid','completeness':'blocked','reason':'anti_bot_challenge_captcha_redirect'}
        if type(status_code) is not int:
            raise ValueError('HTTP response classification requires integer status')
        if 300 <= status_code < 400:
            return {'status':'blocked_or_invalid','completeness':'blocked',
                    'reason':'anti_bot_challenge_captcha_redirect' if 'captcha' in final.lower() else 'redirect_not_followed'}
        if status_code in (403,429):
            return {'status':'blocked_or_invalid','completeness':'blocked','reason':f'http_{status_code}_restricted'}
        if not 200 <= status_code < 300:
            return {'status':'http_error','completeness':'blocked','reason':f'http_{status_code}'}
        try:
            final_identity = parse_wechat_article_identity(final)[0]
        except ValueError:
            return {'status':'blocked_or_invalid','completeness':'blocked','reason':'unexpected_final_url'}
        if final_identity != parse_wechat_article_identity(url)[0]:
            return {'status':'blocked_or_invalid','completeness':'blocked','reason':'unexpected_final_identity'}
        try:
            html = raw.decode(charset,errors='replace')
        except LookupError:
            html = raw.decode('utf-8',errors='replace')
        return extract_article_hardened(html,final,fallback_title,is_truncated)

    # 头条分支 (JSON 响应)
    if type(status_code) is not int:
        raise ValueError('HTTP response classification requires integer status')
    if 300 <= status_code < 400:
        return {'status': 'blocked_or_invalid', 'completeness': 'blocked', 'reason': 'redirect_not_followed'}
    if status_code in (403, 429):
        return {'status': 'blocked_or_invalid', 'completeness': 'blocked', 'reason': f'http_{status_code}_restricted'}
    if not 200 <= status_code < 300:
        return {'status': 'http_error', 'completeness': 'blocked', 'reason': f'http_{status_code}'}

    id_info = parse_article_identity(url, platform_tag='toutiao')
    target_id = id_info['article_identity'].split(':', 1)[-1]
    if final:
        try:
            final_info = parse_article_identity(final, platform_tag='toutiao')
        except ValueError:
            return {'status': 'blocked_or_invalid', 'completeness': 'blocked', 'reason': 'unexpected_final_url'}
        if final_info['article_identity'] != id_info['article_identity']:
            return {'status': 'blocked_or_invalid', 'completeness': 'blocked', 'reason': 'unexpected_final_identity'}

    try:
        text = raw.decode(charset, errors='replace')
        json_data = json.loads(text)
    except Exception as exc:
        return {'status': 'fetch_error', 'completeness': 'empty', 'reason': f'invalid_json:{exc}'}

    data_obj = json_data.get('data') if isinstance(json_data, dict) else None
    has_micro_thread = isinstance(data_obj, dict) and isinstance(data_obj.get('thread'), dict)

    # 若请求为微头条或者响应体包含微头条 thread 结构，优先按微头条解析
    if id_info['content_kind'] == 'micro' or has_micro_thread:
        res = extract_toutiao_micro_hardened(json_data, raw_url=url, fallback_title=fallback_title, is_truncated=is_truncated)
    else:
        res = extract_toutiao_article_hardened(json_data, raw_url=url, fallback_title=fallback_title, is_truncated=is_truncated)

    # 校验响应对象身份必须存在且与请求作品 ID 吻合
    if res.get('status') == 'extracted':
        resp_gid = str(res.get('article_gid') or '').strip()
        if not resp_gid:
            return {
                'status': 'blocked_or_invalid',
                'completeness': 'blocked',
                'reason': f'missing_response_identity:expected_{target_id}',
            }
        if target_id and resp_gid != target_id:
            return {
                'status': 'blocked_or_invalid',
                'completeness': 'blocked',
                'reason': f'identity_mismatch:expected_{target_id}_got_{resp_gid}',
            }
    return res

def replay_archived_snapshot(raw_archive_path, expected_snapshot):
    """Replay local original response bytes; compare every stored extraction field."""
    path = Path(raw_archive_path)
    if not path.is_absolute() or not path.is_file():
        raise ValueError('replay archive must be an existing absolute path')
    with gzip.open(path,'rb') as source:
        raw = source.read()
    digest = hashlib.sha256(raw).hexdigest()
    if expected_snapshot.get('raw_html_sha256') != digest:
        raise ValueError('raw archive hash mismatch')
    transport = expected_snapshot.get('transport_error')
    if transport:
        exception_type = transport.get('exception_type') if isinstance(transport,dict) else None
        if not isinstance(exception_type,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*',exception_type):
            raise ValueError('invalid transport error metadata')
        result = {'status':'http_error','completeness':'blocked','reason':f'network_error:{exception_type}'}
    elif 'status_code' in expected_snapshot:
        result = classify_article_response(raw,
            expected_snapshot.get('fetch_url') or expected_snapshot.get('requested_url'),
            expected_snapshot.get('final_url',''),expected_snapshot['status_code'],
            expected_snapshot.get('charset') or 'utf-8',bool(expected_snapshot.get('is_truncated')),
            expected_snapshot.get('fallback_title',''),
            expected_snapshot.get('platform_tag'))
    else:
        result = extract_article_hardened(raw.decode(expected_snapshot.get('charset') or 'utf-8',errors='replace'),
            final_url=expected_snapshot.get('final_url',''),
            fallback_title=expected_snapshot.get('fallback_title',''),
            is_truncated=bool(expected_snapshot.get('is_truncated')))
    expected = expected_snapshot.get('extraction_result', expected_snapshot.get('extraction'))
    if not isinstance(expected,dict):
        raise ValueError('replay requires original extraction fields')
    differences = {key:{'expected':expected.get(key),'actual':result.get(key)}
                   for key in sorted(set(expected) | set(result)) if expected.get(key) != result.get(key)}
    return {'all_identical':not differences,'differences':differences,'extraction':result,'raw_html_sha256':digest,
            'replay_basis':'transport_metadata' if transport else 'original_bytes_and_http_metadata'}
