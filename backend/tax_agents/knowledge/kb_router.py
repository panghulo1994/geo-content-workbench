"""知识库 FastAPI Router — 直接在进程内原生执行所有知识库业务逻辑。

文档目录按 profile 解析，默认通用企业营销知识包，不读取其他画像资料。
"""

import json
import os
import re
import shutil
from copy import deepcopy
import hashlib
import tempfile
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional
from urllib.parse import quote, urlsplit

from dotenv import dotenv_values, load_dotenv
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from openai import AsyncOpenAI
from pydantic import BaseModel, StrictStr, Field, ValidationError, field_validator
from sse_starlette.sse import EventSourceResponse

from tax_agents.model_config import (
    ModelConfigValidationError,
    normalize_model_base_url,
)
from tax_agents.outbound_assets import AssetError
from tax_agents.model_settings import _path_lock

from . import config as cfg
from .ai_processor import (
    analyze_with_ai,
    get_llm_client as get_ai_llm_client,
    process_with_ai,
    review_with_ai,
)
from .embeddings import HashEmbeddings
from .indexer import active_db_dir, build_vector_db
from .parsers import get_supported_extensions, parse_file
from tax_agents.data_paths import normalize_profile_id, resolve_chroma_dir, resolve_docs_dir

from typing import Callable
from fastapi.responses import FileResponse


def Chroma(*args, **kwargs):
    # Optional vectors must not disable uploads, document management or keyword search.
    from langchain_community.vectorstores import Chroma as VectorStore
    return VectorStore(*args, **kwargs)

# 初始化知识库路由
kb_router = APIRouter(prefix="/api/kb", tags=["knowledge"])

RAW_DIR = str(cfg.RAW_DIR)
PROCESSED_DIR = str(cfg.PROCESSED_DIR)
DOCS_DIR = str(resolve_docs_dir("general"))
DB_DIR = str(resolve_chroma_dir("general"))
META_FILE = str(cfg.META_FILE)
ENV_FILE = str(cfg.ENV_FILE)
KB_ROOT = str(cfg.KB_ROOT)

RAW_PREVIEW_STATUSES = {
    "uploaded",
    "analyzing",
    "analyzed",
    "analysis_failed",
    "processing",
    "process_failed",
}
READY_TO_INGEST_STATUSES = {
    "processed",
    "reviewed",
    "needs_review",
    "review_failed",
    "ingest_failed",
}
INGESTED_STATUSES = {"ingested", "入库ed"}
PROCESSED_PREVIEW_STATUSES = READY_TO_INGEST_STATUSES | {"reviewing", "ingesting"} | INGESTED_STATUSES

INDUSTRY_SELECTIONS = {
    "general": {
        "label": "General",
        "industry": "General",
        "target_dir": "industries/general/topics",
    },
    "ai-tech": {
        "label": "AI科技",
        "industry": "AI科技",
        "target_dir": "industries/ai-tools/topics",
    },
    "finance": {
        "label": "金融",
        "industry": "金融",
        "target_dir": "industries/finance/topics",
    },
    "legal": {
        "label": "法律",
        "industry": "法律",
        "target_dir": "industries/legal/topics",
    },
}

_retrievers: dict[str, Any] = {}
llm_client: Optional[AsyncOpenAI] = None


# ── 元数据管理 ─────────────────────────────────────────────
class _MetadataDocument(dict):
    def __init__(self, value: dict) -> None:
        super().__init__(value)
        self.baseline = deepcopy(value)


def _read_metadata_file() -> dict:
    try:
        raw = Path(META_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return normalize_metadata({})
    except OSError as exc:
        raise HTTPException(status_code=503, detail="知识库元数据不可读，已拒绝写入") from exc
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("元数据必须是对象")
        return normalize_metadata(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=503, detail="知识库元数据损坏，已拒绝写入以保全原文件") from exc


def load_metadata() -> dict:
    with _path_lock(Path(META_FILE).resolve()):
        return _MetadataDocument(_read_metadata_file())


def save_metadata(meta: dict):
    normalized = normalize_metadata(meta)
    target = Path(META_FILE)
    with _path_lock(target.resolve()):
        current = _read_metadata_file()
        baseline = getattr(meta, "baseline", None)
        if baseline is not None:
            for file_id, old_file in baseline.get("files", {}).items():
                new_file = normalized.get("files", {}).get(file_id)
                live_file = current.get("files", {}).get(file_id)
                if new_file != old_file and isinstance(old_file, dict) and isinstance(live_file, dict):
                    if old_file.get("processing_generation", 0) != live_file.get("processing_generation", 0):
                        raise HTTPException(status_code=409, detail="任务已重置，旧处理结果未保存")
        if baseline is None:
            if any(current.values()) and current != normalized:
                raise HTTPException(status_code=409, detail="元数据写入必须基于当前读取版本")
            merged = deepcopy(normalized)
        else:
            merged = deepcopy(current)
            missing = object()
            for section in set(baseline) | set(normalized):
                old = baseline.get(section, {})
                new = normalized.get(section, {})
                live = current.get(section, {})
                if old == new:
                    continue
                if not all(isinstance(item, dict) for item in (old, new, live)):
                    if live != old and live != new:
                        raise HTTPException(status_code=409, detail="元数据字段已被其他操作更新")
                    merged[section] = deepcopy(new)
                    continue
                for key in set(old) | set(new):
                    before, after = old.get(key, missing), new.get(key, missing)
                    if before == after:
                        continue
                    if section == "batches" and all(isinstance(item, dict) for item in (before, after, live.get(key, missing))):
                        derived = {"file_count", "status_counts", "source_groups", "updated_at"}
                        live_batch = merged.setdefault(section, {}).setdefault(key, {})
                        for field in set(before) | set(after):
                            if field in derived or before.get(field, missing) == after.get(field, missing):
                                continue
                            observed = live_batch.get(field, missing)
                            if observed != before.get(field, missing) and observed != after.get(field, missing):
                                raise HTTPException(status_code=409, detail="批次定义已变化")
                            if field in after:
                                live_batch[field] = deepcopy(after[field])
                            else:
                                live_batch.pop(field, None)
                        continue
                    observed = live.get(key, missing)
                    if observed != before and observed != after:
                        raise HTTPException(status_code=409, detail="元数据已被其他操作更新，请刷新后重试")
                    if after is missing:
                        merged.setdefault(section, {}).pop(key, None)
                    else:
                        merged.setdefault(section, {})[key] = deepcopy(after)
            for batch_id in merged.get("batches", {}):
                update_batch_stats(merged, batch_id)
        data = json.dumps(merged, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".metadata-", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
        if isinstance(meta, _MetadataDocument):
            for section, value in merged.items():
                if isinstance(value, dict) and isinstance(meta.get(section), dict):
                    local = meta[section]
                    for key in set(local) - set(value):
                        del local[key]
                    for key, record in value.items():
                        if isinstance(record, dict) and isinstance(local.get(key), dict):
                            local[key].clear()
                            local[key].update(deepcopy(record))
                        else:
                            local[key] = deepcopy(record)
                else:
                    meta[section] = deepcopy(value)
            meta.baseline = deepcopy(dict(meta))


def normalize_metadata(meta: dict) -> dict:
    if not isinstance(meta, dict):
        raise ValueError("知识库元数据必须是对象")
    for section in ("files", "batches", "tasks", "ingestions", "index_runs", "indexed_docs"):
        if section in meta and not isinstance(meta[section], dict):
            raise ValueError(f"知识库元数据 {section} 必须是对象")
    meta.setdefault("files", {})
    meta.setdefault("batches", {})
    meta.setdefault("tasks", {})
    meta.setdefault("ingestions", {})
    meta.setdefault("index_runs", {})
    meta.setdefault("indexed_docs", {})
    return meta


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def make_tracking_id(prefix: str) -> str:
    return f"{prefix}_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"


def infer_upload_source(relative_path: str) -> str:
    parts = Path((relative_path or "").replace("\\", "/")).parts
    return parts[0] if len(parts) > 1 else "单文件上传"


def normalize_selected_industry(value: Optional[str]) -> str:
    selected = (value or "").strip()
    if selected in {"", "auto"}:
        return ""
    alias_map = {
        'general': 'general',
        'General': 'general',
        'ai-tech': 'ai-tech',
        'ai-tools': 'ai-tech',
        'AI科技': 'ai-tech',
        'AI 与前沿科技': 'ai-tech',
        'finance': 'finance',
        '金融': 'finance',
        '金融与资本市场': 'finance',
        'legal': 'legal',
        '法律': 'legal',
        '法律合规': 'legal',
    }
    matched = alias_map.get(selected, selected)
    if matched not in INDUSTRY_SELECTIONS:
        raise ValueError('非法行业分类')
    return matched


def industry_selection_for(value: Optional[str]) -> Optional[dict[str, str]]:
    selected = normalize_selected_industry(value)
    return INDUSTRY_SELECTIONS.get(selected) if selected else None


def apply_selected_industry_to_analysis(result: dict, file_info: dict) -> dict:
    selection = industry_selection_for(file_info.get("selected_industry"))
    if not selection:
        return result

    updated = dict(result or {})
    updated["industry"] = selection["industry"]
    target_dir = str(updated.get("recommended_target_dir", "")).replace("\\", "/").strip("/")
    selected_prefix = selection["target_dir"].rsplit("/", 1)[0] + "/"
    if not target_dir.startswith(selected_prefix):
        target_dir = selection["target_dir"]
    updated["recommended_target_dir"] = target_dir
    return updated


def build_batch_label(batch_id: str, file_count: int) -> str:
    return f"{batch_id[-10:]} / {file_count} 个文件"


def update_batch_stats(meta: dict, batch_id: Optional[str]):
    if not batch_id or batch_id not in meta.get("batches", {}):
        return

    files = [file for file in meta["files"].values() if file.get("batch_id") == batch_id]
    status_counts: dict[str, int] = {}
    sources = set()
    for file in files:
        status = file.get("status", "uploaded")
        status_counts[status] = status_counts.get(status, 0) + 1
        if file.get("source_group"):
            sources.add(file["source_group"])

    batch = meta["batches"][batch_id]
    batch["file_count"] = len(files)
    batch["status_counts"] = status_counts
    batch["source_groups"] = sorted(sources)
    batch["updated_at"] = now_iso()


def index_status_for_file(file_info: dict, meta: dict) -> str:
    if file_info.get("status") not in INGESTED_STATUSES:
        return "not_ingested"
    target = file_info.get("target_relative_path")
    if not target:
        return "pending_index"
    return "indexed" if _file_index_record(file_info, meta) is not None else "pending_index"


def _file_index_record(file_info: dict, meta: dict) -> dict | None:
    target = file_info.get("target_relative_path")
    pid = normalize_profile_id(file_info.get("profile_id"))
    indexed = meta.get("indexed_docs", {})
    record = indexed.get(f"{pid}/{target}")
    if record is None and pid == "tax":
        record = indexed.get(target)
    return record


def enrich_file_record(file_info: dict, meta: dict) -> dict:
    record = dict(file_info)
    record["profile_id"] = normalize_profile_id(record.get("profile_id"))
    batch_id = record.get("batch_id")
    if batch_id and batch_id in meta.get("batches", {}):
        record["batch"] = meta["batches"][batch_id]
    elif not batch_id:
        record["batch_id"] = "__legacy__"
        record["batch"] = {
            "id": "__legacy__",
            "label": "历史资料",
            "file_count": 0,
            "created_at": "",
        }
    process_task_id = record.get("process_task_id")
    if process_task_id and process_task_id in meta.get("tasks", {}):
        record["process_task"] = meta["tasks"][process_task_id]
    analysis_task_id = record.get("analysis_task_id")
    if analysis_task_id and analysis_task_id in meta.get("tasks", {}):
        record["analysis_task"] = meta["tasks"][analysis_task_id]
    review_task_id = record.get("review_task_id")
    if review_task_id and review_task_id in meta.get("tasks", {}):
        record["review_task"] = meta["tasks"][review_task_id]
    ingestion_id = record.get("ingestion_id")
    if ingestion_id and ingestion_id in meta.get("ingestions", {}):
        record["ingestion"] = meta["ingestions"][ingestion_id]
    index_record = _file_index_record(record, meta)
    if index_record is not None:
        record["index_record"] = index_record
    record["index_status"] = index_status_for_file(record, meta)
    return record


def build_file_facets(files: list[dict], meta: dict) -> dict:
    batches = []
    if any(file.get("batch_id") == "__legacy__" for file in files):
        batches.append({
            "id": "__legacy__",
            "label": "历史资料",
            "created_at": "",
            "file_count": len([file for file in files if file.get("batch_id") == "__legacy__"]),
        })
    for batch in sorted(
        meta.get("batches", {}).values(),
        key=lambda item: item.get("created_at", ""),
        reverse=True,
    ):
        batches.append({
            "id": batch.get("id"),
            "label": batch.get("label") or build_batch_label(batch.get("id", ""), batch.get("file_count", 0)),
            "created_at": batch.get("created_at", ""),
            "file_count": batch.get("file_count", 0),
        })

    return {
        "batches": batches,
        "statuses": sorted({file.get("status") for file in files if file.get("status")}),
        "industries": sorted({file.get("doc_meta", {}).get("industry") for file in files if file.get("doc_meta", {}).get("industry")}),
        "source_levels": sorted({file.get("doc_meta", {}).get("source_level") for file in files if file.get("doc_meta", {}).get("source_level")}),
        "source_groups": sorted({file.get("source_group") for file in files if file.get("source_group")}),
        "index_statuses": sorted({file.get("index_status") for file in files if file.get("index_status")}),
    }


def ai_result_to_doc_meta(result: dict) -> dict:
    return {
        "title": result.get("title", ""),
        "industry": result.get("industry", ""),
        "type": result.get("type", ""),
        "source_level": result.get("source_level", ""),
        "source_url": result.get("source_url", ""),
        "updated": result.get("updated", ""),
        "status": "draft",
        "risk_level": result.get("risk_level", ""),
        "confidence": result.get("confidence", ""),
        "tags": result.get("tags", []),
    }


def existing_doc_candidates(limit: int = 80) -> list[dict[str, str]]:
    try:
        docs = iter_doc_records(load_metadata())
    except Exception:
        return []
    return [
        {
            "title": str(doc.get("title", "")),
            "filename": str(doc.get("filename", "")),
            "path": str(doc.get("path", "")),
            "industry": str(doc.get("industry", "")),
        }
        for doc in docs[:limit]
    ]


# ── LLM 配置与客户端 ─────────────────────────────────────
def read_env_file() -> dict:
    if not os.path.exists(ENV_FILE):
        return {}
    # Use dotenv syntax like the AI processing client. Quotes delimit values;
    # they are not part of a credential, model name or URL.
    return {key: value for key, value in dotenv_values(ENV_FILE, interpolate=False).items()
            if value is not None}


def write_env_file(updates: dict):
    existing_lines = []
    seen = set()
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            existing_lines = f.read().splitlines()

    new_lines = []
    for raw_line in existing_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(raw_line)
            continue

        key, _ = stripped.split("=", 1)
        key = key.strip()
        if key in updates:
            new_lines.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            new_lines.append(raw_line)

    for key, value in updates.items():
        if key not in seen:
            new_lines.append(f"{key}={value}")

    with open(ENV_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(new_lines).rstrip() + "\n")

    load_dotenv(ENV_FILE, override=True)


def get_llm_settings() -> dict:
    values = read_env_file()
    api_key = values.get("LLM_API_KEY") or os.getenv("LLM_API_KEY", "")
    base_url = values.get("LLM_BASE_URL") or os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
    model = values.get("LLM_MODEL") or os.getenv("LLM_MODEL", "deepseek-chat")
    has_key = bool(api_key and api_key not in {"your_api_key", "your_api_key_here", "填写你的真实 API Key"})
    return {
        "has_api_key": has_key,
        "api_key_masked": f"{api_key[:4]}...{api_key[-4:]}" if has_key and len(api_key) >= 8 else "",
        "base_url": base_url,
        "model": model,
        "env_exists": os.path.exists(ENV_FILE),
    }


def refresh_llm_client():
    global llm_client
    settings = get_llm_settings()
    api_key = read_env_file().get("LLM_API_KEY") or os.getenv("LLM_API_KEY", "")
    if not settings["has_api_key"]:
        llm_client = None
        return settings

    llm_client = AsyncOpenAI(
        api_key=api_key,
        base_url=settings["base_url"],
    )
    return settings


def _model_origin(base_url: str) -> tuple[str, str, int]:
    parsed = urlsplit(base_url)
    default_port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, (parsed.hostname or "").casefold(), parsed.port or default_port


def _normalize_llm_env_value(
    value: str | None,
    *,
    field_name: str,
    max_length: int,
    required: bool,
) -> str:
    raw = "" if value is None else value
    if any(ord(character) < 32 or ord(character) == 127 for character in raw):
        raise HTTPException(status_code=400, detail=f"{field_name} 不得包含控制字符")
    normalized = raw.strip()
    if required and not normalized:
        raise HTTPException(status_code=400, detail=f"{field_name} 不能为空")
    if len(normalized) > max_length:
        raise HTTPException(status_code=400, detail=f"{field_name} 过长")
    return normalized


# ── Markdown 与 Frontmatter 解析 ──────────────────────────
def parse_frontmatter(content: str) -> tuple[dict, str]:
    if not content.startswith("---"):
        return {}, content

    match = re.match(r"^---\s*\n(.*?)\n---\s*\n?", content, re.DOTALL)
    if not match:
        return {}, content

    fields: dict[str, Any] = {}
    for raw_line in match.group(1).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if value.startswith("[") and value.endswith("]"):
            value = [item.strip().strip('"').strip("'") for item in value[1:-1].split(",") if item.strip()]
        fields[key] = value

    return fields, content[match.end():]


def first_heading(content: str) -> Optional[str]:
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return None


def infer_doc_fields(rel_path: str) -> dict:
    parts = Path(rel_path.replace("\\", "/")).parts
    fields: dict[str, str] = {}

    industry_map = {
        "ecommerce": "电商运营",
        "ai-tools": "AI科技",
        "legal": "法律",
        "finance": "金融",
        "short-video": "短视频与自媒体",
        "local-business": "本地生活与实体店",
        "business-management": "企业经营与管理",
    }
    type_map = {
        "faq": "高频问答",
        "topics": "单主题",
        "policies": "政策",
        "rules": "规则",
        "cases": "案例",
        "tools": "工具",
        "content-ideas": "选题",
        "evaluations": "评测",
    }

    if len(parts) >= 3 and parts[0] == "industries" and parts[1] in industry_map:
        fields["industry"] = industry_map.get(parts[1], parts[1])
    for part in parts:
        if part in type_map:
            fields["type"] = type_map[part]
            break
    return fields


def read_text_file(path: str) -> str:
    encodings = ("utf-8", "utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            with open(path, "r", encoding=encoding) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


def build_doc_record(full_path: str, index_record: Optional[dict] = None, docs_dir: str | None = None) -> dict:
    rel_path = os.path.relpath(full_path, docs_dir or DOCS_DIR).replace("\\", "/")
    content = read_text_file(full_path)
    frontmatter, body = parse_frontmatter(content)
    inferred = infer_doc_fields(rel_path)
    title = frontmatter.get("title") or first_heading(body) or os.path.splitext(os.path.basename(full_path))[0]
    tags = frontmatter.get("tags", [])
    if isinstance(tags, str):
        tags = [tag.strip() for tag in re.split(r"[,，]", tags) if tag.strip()]

    source_url = frontmatter.get("source_url") or frontmatter.get("source_urls") or ""
    risk_level = frontmatter.get("risk_level", "")
    source_level = frontmatter.get("source_level", "")
    status = frontmatter.get("status", "")
    updated = frontmatter.get("updated", "")

    return {
        "path": rel_path,
        "filename": os.path.basename(full_path),
        "size": os.path.getsize(full_path),
        "title": title,
        "industry": frontmatter.get("industry") or inferred.get("industry", ""),
        "type": frontmatter.get("type") or inferred.get("type", ""),
        "source_level": source_level,
        "source_url": source_url,
        "updated": updated,
        "status": status,
        "risk_level": risk_level,
        "confidence": frontmatter.get("confidence", ""),
        "tags": tags,
        "word_count": len(re.sub(r"\s+", "", body)),
        "missing_source": (risk_level == "high" or source_level == "官方") and not source_url,
        "index_status": "indexed" if index_record else "pending_index",
        "indexed_at": (index_record or {}).get("indexed_at", ""),
        "index_run_id": (index_record or {}).get("index_run_id", ""),
    }


def iter_doc_records(meta: Optional[dict] = None) -> list[dict]:
    indexed_docs = (meta or {}).get("indexed_docs", {})
    docs = []
    if os.path.exists(DOCS_DIR):
        for root, dirs, files in os.walk(DOCS_DIR):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for file in files:
                if file.endswith(".md"):
                    full_path = os.path.join(root, file)
                    rel_path = os.path.relpath(full_path, DOCS_DIR).replace("\\", "/")
                    docs.append(build_doc_record(full_path, indexed_docs.get(rel_path)))
    docs.sort(key=lambda x: x["path"])
    return docs


def management_doc_records(meta: dict, profile_id: str | None = None) -> list[dict]:
    """Read one isolated pack; an omitted profile selects the community default."""
    try:
        profiles = [normalize_profile_id(profile_id)]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    records = []
    for pid in profiles:
        try:
            docs_root = Path(resolve_docs_dir(pid)).resolve()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        for path in sorted(docs_root.rglob("*.md")):
            if not path.resolve().is_relative_to(docs_root):
                continue
            rel = path.relative_to(docs_root).as_posix()
            index = meta.get("indexed_docs", {}).get(f"{pid}/{rel}")
            if pid == "tax":
                index = index or meta.get("indexed_docs", {}).get(rel)
            record = build_doc_record(str(path), index, str(docs_root))
            record["profile_id"] = pid
            records.append(record)
    return records


def metadata_from_markdown(content: str) -> dict:
    frontmatter, body = parse_frontmatter(content)
    return {
        "title": frontmatter.get("title") or first_heading(body) or "",
        "industry": frontmatter.get("industry", ""),
        "type": frontmatter.get("type", ""),
        "source_level": frontmatter.get("source_level", ""),
        "source_url": frontmatter.get("source_url") or frontmatter.get("source_urls") or "",
        "updated": frontmatter.get("updated", ""),
        "status": frontmatter.get("status", ""),
        "risk_level": frontmatter.get("risk_level", ""),
        "confidence": frontmatter.get("confidence", ""),
        "tags": frontmatter.get("tags", []),
    }


def infer_date_from_text(*values: str) -> str:
    text = " ".join(str(value or "") for value in values)
    patterns = [
        r"(20\d{2})年(\d{1,2})月(\d{1,2})日",
        r"(20\d{2})[-_/](\d{1,2})[-_/](\d{1,2})",
        r"(20\d{2})(\d{2})(\d{2})",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            year, month, day = match.groups()
            return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
    return ""


def infer_tags_for_doc(title: str, rel_path: str, body: str) -> list[str]:
    haystack = f"{title} {rel_path} {body[:2000]}".lower()
    tags = []
    if "github" in haystack:
        tags.extend(["GitHub", "AI工具", "日报", "趋势", "自动化"])
    if "agent" in haystack:
        tags.append("Agent")
    if "token" in haystack:
        tags.append("token")
    if "安全" in haystack or "security" in haystack:
        tags.append("安全")

    seen = set()
    result = []
    for tag in tags:
        if tag not in seen:
            seen.add(tag)
            result.append(tag)
    return result


def frontmatter_value(value: Any) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(json.dumps(str(item), ensure_ascii=False) for item in value) + "]"
    return json.dumps(str(value or ""), ensure_ascii=False)


def render_frontmatter(fields: dict) -> str:
    keys = ["title", "industry", "type", "source_level", "source_url", "updated", "status", "risk_level", "confidence", "tags"]
    lines = ["---"]
    for key in keys:
        lines.append(f"{key}: {frontmatter_value(fields.get(key, [] if key == 'tags' else ''))}")
    lines.extend(["---", ""])
    return "\n".join(lines)


def complete_doc_meta(relative_path: str, content: str) -> dict:
    frontmatter, body = parse_frontmatter(content)
    inferred = infer_doc_fields(relative_path)
    title = frontmatter.get("title") or first_heading(body) or Path(relative_path).stem
    tags = frontmatter.get("tags", [])
    if isinstance(tags, str):
        tags = [tag.strip() for tag in re.split(r"[,，\s]+", tags) if tag.strip()]

    public_ai_doc = "github" in f"{title} {relative_path} {body[:1000]}".lower()
    return {
        "title": title,
        "industry": frontmatter.get("industry") or inferred.get("industry", ""),
        "type": frontmatter.get("type") or inferred.get("type", ""),
        "source_level": frontmatter.get("source_level") or ("公开资料" if public_ai_doc else "内部整理"),
        "source_url": frontmatter.get("source_url") or frontmatter.get("source_urls") or "",
        "updated": frontmatter.get("updated") or infer_date_from_text(title, relative_path, body[:1000]),
        "status": frontmatter.get("status") or "draft",
        "risk_level": frontmatter.get("risk_level") or ("low" if public_ai_doc else "medium"),
        "confidence": frontmatter.get("confidence") or "medium",
        "tags": tags or infer_tags_for_doc(title, relative_path, body),
    }


def ensure_doc_frontmatter(relative_path: str, profile_id: str | None = None) -> dict:
    path = resolve_docs_relative_path(relative_path, profile_id)
    if not path.exists():
        raise FileNotFoundError("文档不存在")

    content = read_text_file(str(path))
    frontmatter, body = parse_frontmatter(content)
    meta = complete_doc_meta(relative_path, content)
    required_keys = ["title", "industry", "type", "source_level", "updated", "status", "risk_level", "confidence", "tags"]
    missing_required = any(not frontmatter.get(key) for key in required_keys)
    changed = not frontmatter or missing_required

    if changed:
        new_content = render_frontmatter(meta) + body.lstrip("\n")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(new_content)

    return {"changed": changed, "doc_meta": metadata_from_markdown(read_text_file(str(path)))}


def sync_ingested_file_metadata(meta: dict, profile_id: str = "general") -> dict:
    changed_files = 0
    changed_docs = 0
    targets = []
    site_targets = []
    batch_ids = set()
    selected_profile = normalize_profile_id(profile_id)

    for file_info in meta.get("files", {}).values():
        stored_profile = normalize_profile_id(file_info.get("profile_id"))
        if stored_profile != selected_profile:
            continue
        if file_info.get("status") not in INGESTED_STATUSES:
            continue

        target = file_info.get("target_relative_path")
        if not target and file_info.get("target_path"):
            try:
                target = os.path.relpath(file_info["target_path"], resolve_docs_dir(stored_profile)).replace("\\", "/")
            except ValueError:
                target = ""
        if not target:
            continue

        try:
            result = ensure_doc_frontmatter(target, stored_profile)
        except Exception as exc:
            file_info["metadata_sync_error"] = str(exc)
            changed_files += 1
            continue

        before = json.dumps(file_info, ensure_ascii=False, sort_keys=True)
        file_info["status"] = "ingested"
        file_info["target_relative_path"] = target
        file_info["target_path"] = str(resolve_docs_relative_path(target, stored_profile))
        file_info["doc_meta"] = result["doc_meta"]
        file_info["index_status"] = index_status_for_file(file_info, meta)
        if file_info.get("入库_time") and not file_info.get("ingested_time"):
            file_info["ingested_time"] = file_info["入库_time"]
        file_info.pop("metadata_sync_error", None)
        after = json.dumps(file_info, ensure_ascii=False, sort_keys=True)
        if before != after:
            changed_files += 1
        if result["changed"]:
            changed_docs += 1
        targets.append(target)
        if normalize_profile_id(stored_profile) == "tax":
            site_targets.append(target)
        if file_info.get("batch_id"):
            batch_ids.add(file_info["batch_id"])

    for batch_id in batch_ids:
        update_batch_stats(meta, batch_id)

    return {
        "changed_files": changed_files,
        "changed_docs": changed_docs,
        "targets": sorted(set(targets)),
        "site_targets": sorted(set(site_targets)),
    }


def resolve_upload_path(relative_path: Optional[str], filename: str) -> tuple[Path, str]:
    raw_name = relative_path or filename
    if raw_name.startswith(("/", "\\")) or Path(raw_name).drive:
        raise ValueError("非法上传路径")

    safe_name = raw_name.replace("\\", "/").strip("/")
    if not safe_name:
        safe_name = os.path.basename(filename)

    path = Path(safe_name)
    if path.is_absolute() or any(part == ".." for part in path.parts):
        raise ValueError("非法上传路径")

    target_path = Path(RAW_DIR) / path
    raw_root = Path(RAW_DIR).resolve()
    resolved_target = target_path.resolve()
    if raw_root not in resolved_target.parents and resolved_target != raw_root:
        raise ValueError("非法上传路径")

    return target_path, path.as_posix()


def avoid_existing_path(file_path: Path) -> Path:
    candidate = file_path
    counter = 1
    while candidate.exists():
        candidate = file_path.with_name(f"{file_path.stem}_{counter}{file_path.suffix}")
        counter += 1
    return candidate


def safe_recommended_filename(recommended_filename: Any, original_filename: str) -> str:
    raw_name = str(recommended_filename or "").strip()
    original_stem = Path(original_filename or "document").stem or "document"

    def clean_stem(value: str) -> str:
        stem = os.path.splitext(value)[0]
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", stem)
        stem = re.sub(r"\s+", " ", stem).strip(" .")
        return stem[:120].strip(" .")

    safe_stem = clean_stem(raw_name) or clean_stem(original_stem) or "document"
    if safe_stem.upper() in {
        "CON", "PRN", "AUX", "NUL",
        "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
        "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
    }:
        safe_stem = f"{safe_stem}_file"
    return f"{safe_stem}.md"


def resolve_processed_output_path(file_info: dict) -> tuple[str, str]:
    processed_filename = safe_recommended_filename(
        file_info.get("recommended_filename"),
        file_info.get("filename", "document"),
    )
    processed_path = avoid_existing_path(Path(PROCESSED_DIR) / processed_filename)
    return str(processed_path), processed_path.name


def resolve_docs_target_dir(target_dir: str, profile_id: str | None = None) -> Path:

    safe_dir = (target_dir or "industries").replace("\\", "/").strip("/")
    if not safe_dir:
        safe_dir = "industries"
    path = Path(safe_dir)
    if path.is_absolute() or any(part == ".." for part in path.parts):
        raise ValueError("非法入库目录")

    docs_root = Path(resolve_docs_dir(profile_id)).resolve()
    docs_root.mkdir(parents=True, exist_ok=True)
    target_directory = docs_root / path
    resolved_target = target_directory.resolve()
    if docs_root not in resolved_target.parents and resolved_target != docs_root:
        raise ValueError("非法入库目录")
    return target_directory


def copy_processed_to_docs(
    file_info: dict, target_dir: str, profile_id: str | None = None
) -> dict:
    processed_path = file_info.get("processed_path")
    if not processed_path or not os.path.exists(processed_path):
        raise FileNotFoundError("处理后的文件不存在")

    docs_root = Path(resolve_docs_dir(profile_id)).resolve()
    target_directory = resolve_docs_target_dir(target_dir, profile_id)
    target_directory.mkdir(parents=True, exist_ok=True)

    filename = file_info.get("processed_filename", os.path.basename(processed_path))
    target_path = target_directory / filename

    counter = 1
    while os.path.exists(target_path):
        name, ext = os.path.splitext(filename)
        target_path = target_directory / f"{name}_{counter}{ext}"
        counter += 1

    shutil.copy2(processed_path, target_path)
    target_relative_path = os.path.relpath(target_path, docs_root).replace("\\", "/")
    metadata_result = ensure_doc_frontmatter(target_relative_path, profile_id)
    return {
        "target_path": str(target_path),
        "target_relative_path": target_relative_path,
        "doc_meta": metadata_result["doc_meta"],
    }


AUTO_DOC_LIST_START = "<!-- AUTO_DOC_LIST:START -->"
AUTO_DOC_LIST_END = "<!-- AUTO_DOC_LIST:END -->"


def markdown_table_cell(value: Any) -> str:
    text = str(value or "未标注").replace("\n", " ").strip()
    return text.replace("|", "\\|")


def relative_doc_link(filename: str) -> str:
    return quote(filename, safe="/#%._-()")


def resolve_docs_relative_path(relative_path: str, profile_id: str | None = None) -> Path:
    safe_path = (relative_path or "").replace("\\", "/").strip("/")
    path = Path(safe_path)
    if not safe_path or path.is_absolute() or any(part == ".." for part in path.parts):
        raise ValueError("非法文档路径")

    docs_root = Path(resolve_docs_dir(profile_id) if profile_id else DOCS_DIR).resolve()
    full_path = (docs_root / path).resolve()
    if docs_root not in full_path.parents and full_path != docs_root:
        raise ValueError("非法文档路径")
    return full_path


def default_collection_index_content(collection_dir: Path) -> str:
    rel_path = os.path.relpath(collection_dir, DOCS_DIR).replace("\\", "/")
    inferred = infer_doc_fields(rel_path)
    parts = Path(rel_path).parts
    title = " / ".join(parts[-2:]) if len(parts) >= 2 else collection_dir.name
    today = datetime.now().strftime("%Y-%m-%d")
    return "\n".join([
        "---",
        f"title: {title}",
        f"industry: {inferred.get('industry', '')}",
        f"type: {inferred.get('type', '')}",
        "source_level: 内部整理",
        f"updated: {today}",
        "status: draft",
        "risk_level: medium",
        "confidence: medium",
        "---",
        "",
        f"# {title}",
        "",
    ])


def build_collection_doc_list(collection_dir: Path) -> tuple[str, int]:
    records = []
    for path in collection_dir.glob("*.md"):
        if path.name.lower() == "index.md":
            continue
        record = build_doc_record(str(path))
        modified_at = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        record["_modified_at"] = modified_at
        record["_mtime"] = path.stat().st_mtime
        records.append(record)

    records.sort(key=lambda item: (-item["_mtime"], item["title"]))
    now_text = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        AUTO_DOC_LIST_START,
        "",
        "## 已入库资料",
        "",
        f"共 {len(records)} 篇，最后刷新：{now_text}。",
        "",
    ]

    if records:
        lines.extend([
            "| 资料 | 更新时间 | 类型 | 来源 | 风险 |",
            "| --- | --- | --- | --- | --- |",
        ])
        for record in records:
            title = markdown_table_cell(record.get("title") or record.get("filename"))
            filename = relative_doc_link(record["filename"])
            lines.append(
                "| "
                f"[{title}]({filename}) | "
                f"{markdown_table_cell(record.get('updated') or record.get('_modified_at'))} | "
                f"{markdown_table_cell(record.get('type'))} | "
                f"{markdown_table_cell(record.get('source_level'))} | "
                f"{markdown_table_cell(record.get('risk_level'))} |"
            )
    else:
        lines.append("暂无已入库资料。")

    lines.extend(["", AUTO_DOC_LIST_END, ""])
    return "\n".join(lines), len(records)


def refresh_collection_index(target_relative_path: str) -> dict:
    target_path = resolve_docs_relative_path(target_relative_path)
    collection_dir = target_path.parent if target_path.suffix.lower() == ".md" else target_path
    collection_dir.mkdir(parents=True, exist_ok=True)

    section, doc_count = build_collection_doc_list(collection_dir)
    index_path = collection_dir / "index.md"
    content = read_text_file(str(index_path)) if index_path.exists() else default_collection_index_content(collection_dir)
    pattern = re.compile(
        rf"{re.escape(AUTO_DOC_LIST_START)}.*?{re.escape(AUTO_DOC_LIST_END)}",
        re.DOTALL,
    )
    if pattern.search(content):
        new_content = pattern.sub(section.strip(), content).rstrip() + "\n"
    else:
        new_content = content.rstrip() + "\n\n" + section

    with open(index_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(new_content)

    return {
        "success": True,
        "index_relative_path": os.path.relpath(index_path, DOCS_DIR).replace("\\", "/"),
        "doc_count": doc_count,
    }


def rebuild_site() -> dict:
    command = [sys.executable, "-m", "mkdocs", "build", "--strict"]
    try:
        completed = subprocess.run(
            command,
            cwd=KB_ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )
        output = "\n".join(part for part in [completed.stdout, completed.stderr] if part).strip()
        return {
            "success": completed.returncode == 0,
            "message": "站点已重建" if completed.returncode == 0 else "站点构建失败",
            "returncode": completed.returncode,
            "output": output[-4000:],
        }
    except subprocess.TimeoutExpired as exc:
        output = "\n".join(str(part or "") for part in [exc.stdout, exc.stderr]).strip()
        return {
            "success": False,
            "message": "站点构建超时",
            "returncode": None,
            "output": output[-4000:],
        }
    except Exception as exc:
        return {
            "success": False,
            "message": f"站点构建异常：{exc}",
            "returncode": None,
            "output": "",
        }


def refresh_site_discoverability(target_relative_paths: list[str]) -> dict:
    collection_indexes = []
    seen_dirs = set()
    for target in target_relative_paths:
        try:
            target_path = resolve_docs_relative_path(target)
            collection_dir = target_path.parent if target_path.suffix.lower() == ".md" else target_path
            collection_key = str(collection_dir.resolve())
            if collection_key in seen_dirs:
                continue
            seen_dirs.add(collection_key)
            collection_indexes.append(refresh_collection_index(target))
        except Exception as exc:
            collection_indexes.append({
                "success": False,
                "target_relative_path": target,
                "error": str(exc),
            })

    site_build = rebuild_site() if target_relative_paths else {
        "success": True,
        "message": "没有需要重建的资料",
        "returncode": 0,
        "output": "",
    }
    return {
        "collection_indexes": collection_indexes,
        "site_build": site_build,
    }


def get_retriever(profile_id: str = "general"):
    db_dir = str(active_db_dir(normalize_profile_id(profile_id)))
    if db_dir not in _retrievers:
        embeddings = HashEmbeddings()
        vectorstore = Chroma(persist_directory=db_dir, embedding_function=embeddings)
        _retrievers[db_dir] = vectorstore.as_retriever(search_kwargs={"k": 3})
    return _retrievers[db_dir]


# ── 请求模型 ─────────────────────────────────────────────
class ContextData(BaseModel):
    url: Optional[str] = None
    title: Optional[str] = None


class ChatRequest(BaseModel):
    message: str = Field(min_length=1)
    context: Optional[ContextData] = None
    profile_id: str = "general"

    @field_validator("profile_id")
    @classmethod
    def validate_profile(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("请选择知识包")
        return normalize_profile_id(value)


class LLMConfigRequest(BaseModel):
    api_key: Optional[str] = None
    base_url: str
    model: str


class LLMTestRequest(BaseModel):
    message: Optional[str] = "请回复：本地知识库大模型接入测试成功。"



class KBUpdateRequest(BaseModel):
    content: StrictStr


async def parse_kb_update_request(request: Request) -> KBUpdateRequest:
    """Accept both the current JSON contract and existing form clients."""
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    try:
        if content_type == "application/json":
            data = await request.json()
        elif content_type in {"application/x-www-form-urlencoded", "multipart/form-data"}:
            data = dict(await request.form())
        else:
            raise HTTPException(status_code=415, detail="请使用 JSON 或表单提交内容")
        return KBUpdateRequest.model_validate(data)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=422, detail="请求内容无法解析") from exc

def query_terms(query: str) -> list[str]:
    terms = set()
    text = (query or "").lower().strip()
    if len(text) >= 2:
        terms.add(text)

    for year, month, day in re.findall(r"(20\d{2})年(\d{1,2})月(\d{1,2})日", query or ""):
        terms.add(f"{int(year):04d}-{int(month):02d}-{int(day):02d}")
        terms.add(f"{int(year):04d}{int(month):02d}{int(day):02d}")
        terms.add(f"{int(year):04d}年{int(month)}月{int(day)}日")

    for term in re.findall(r"[a-zA-Z0-9_./:-]{2,}|[\u4e00-\u9fff]{2,}", query or ""):
        terms.add(term.lower())

    return sorted(terms, key=len, reverse=True)


def content_snippet(content: str, terms: list[str], radius: int = 700) -> str:
    lowered = content.lower()
    positions = [lowered.find(term) for term in terms if term and lowered.find(term) >= 0]
    if positions:
        position = min(positions)
        start = max(0, position - radius)
        end = min(len(content), position + radius)
        return content[start:end].strip()
    return content[: radius * 2].strip()


def keyword_context_docs(query: str, limit: int = 3, profile_id: str = "general") -> list[dict]:
    terms = query_terms(query)
    if not terms:
        return []

    results = []
    docs_root = resolve_docs_dir(profile_id)
    for doc in management_doc_records(load_metadata(), profile_id):
        full_path = str(docs_root / doc["path"])
        try:
            content = read_text_file(full_path)
        except Exception:
            continue

        title = str(doc.get("title", "")).lower()
        path = doc["path"].lower()
        lowered = content.lower()
        score = 0
        for term in terms:
            if term in title:
                score += 8
            if term in path:
                score += 6
            count = lowered.count(term)
            if count:
                score += min(count, 5)

        if score:
            results.append({
                "source": full_path,
                "content": content_snippet(content, terms),
                "score": score,
            })

    results.sort(key=lambda item: (-item["score"], item["source"]))
    return results[:limit]


def retrieve_context_entries(query: str, profile_id: str = "general") -> list[dict]:
    entries = []
    seen_sources = set()

    try:
        for doc in get_retriever(profile_id).invoke(query):
            source = doc.metadata.get("source", "未知")
            source_path = Path(source).resolve()
            if not source_path.is_file() or not source_path.is_relative_to(resolve_docs_dir(profile_id).resolve()):
                continue
            seen_sources.add(source)
            entries.append({"source": source, "content": doc.page_content, "method": "vector"})
    except Exception as exc:
        entries.append({"source": "系统", "content": f"知识库向量检索暂不可用：{exc}", "method": "error"})

    for item in keyword_context_docs(query, profile_id=profile_id):
        if item["source"] in seen_sources:
            continue
        seen_sources.add(item["source"])
        entries.append({"source": item["source"], "content": item["content"], "method": "keyword"})

    return entries[:6]


# ═══════════════════════════════════════════════════════════
# 核心 API 路由（直接原生执行，零代理转发）
# ═══════════════════════════════════════════════════════════


# ── 健康检查 ─────────────────────────────────────────────
@kb_router.get("/health")
async def kb_health():
    return {"ok": True, "status_machine": "intake-v4", "mode": "direct"}


# ── LLM 配置管理 ─────────────────────────────────────────
@kb_router.get("/llm/config")
async def kb_llm_config_get():
    return get_llm_settings()


@kb_router.post("/llm/config")
async def kb_llm_config_post(config: LLMConfigRequest):
    try:
        normalized_base_url = normalize_model_base_url(
            config.base_url,
            field_name="LLM_BASE_URL",
        )
    except ModelConfigValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    current_settings = get_llm_settings()
    replacement_key = _normalize_llm_env_value(
        config.api_key,
        field_name="LLM_API_KEY",
        max_length=8192,
        required=False,
    )
    model = _normalize_llm_env_value(
        config.model,
        field_name="LLM_MODEL",
        max_length=200,
        required=True,
    )
    if current_settings.get("has_api_key") and not replacement_key:
        try:
            current_base_url = normalize_model_base_url(
                current_settings.get("base_url"),
                field_name="当前 LLM_BASE_URL",
            )
        except ModelConfigValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail="当前模型源站配置无效；请同时提供新的 API Key",
            ) from exc
        if _model_origin(current_base_url) != _model_origin(normalized_base_url):
            raise HTTPException(
                status_code=400,
                detail="切换模型源站时必须同时提供新的 API Key",
            )

    updates = {
        "LLM_BASE_URL": normalized_base_url,
        "LLM_MODEL": model,
    }
    if replacement_key:
        updates["LLM_API_KEY"] = replacement_key

    if not updates["LLM_BASE_URL"]:
        raise HTTPException(status_code=400, detail="LLM_BASE_URL 不能为空")
    write_env_file(updates)
    refresh_llm_client()
    return {"success": True, "config": get_llm_settings()}


@kb_router.post("/llm/test")
async def kb_llm_test(request: LLMTestRequest):
    settings = get_llm_settings()
    if not settings["has_api_key"]:
        raise HTTPException(status_code=400, detail="尚未配置有效的 LLM_API_KEY")
    try:
        base_url = normalize_model_base_url(
            settings["base_url"],
            field_name="LLM_BASE_URL",
        )
    except ModelConfigValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        client = AsyncOpenAI(
            api_key=(read_env_file().get("LLM_API_KEY") or os.getenv("LLM_API_KEY", "")),
            base_url=base_url,
        )
        response = await client.chat.completions.create(
            model=settings["model"],
            messages=[
                {"role": "system", "content": "你是本地知识库的大模型接入测试助手。请简短回答。"},
                {"role": "user", "content": request.message or "请回复：测试成功。"},
            ],
            temperature=0,
        )
        return {
            "success": True,
            "model": settings["model"],
            "base_url": base_url,
            "reply": response.choices[0].message.content,
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"测试失败: {exc}")


# ── 支持格式与文件上传 ────────────────────────────────────
@kb_router.get("/extensions")
async def kb_extensions():
    return {"extensions": get_supported_extensions()}


@kb_router.post("/upload")
async def kb_upload(
    files: List[UploadFile] = File(...),
    paths: Optional[List[str]] = Form(None),
    industry: Optional[str] = Form(None),
    profile_id: str = Form("general"),
):
    meta = load_metadata()
    uploaded = []
    batch_id = make_tracking_id("batch")
    batch_started_at = now_iso()
    try:
        selected_profile = normalize_profile_id(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        selected_industry = normalize_selected_industry(industry)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    industry_selection = INDUSTRY_SELECTIONS.get(selected_industry) if selected_industry else None

    for index, file in enumerate(files):
        filename = file.filename or "unknown"
        ext = os.path.splitext(filename)[1].lower()

        if ext not in get_supported_extensions():
            continue

        try:
            requested_path = paths[index] if paths and index < len(paths) else None
            file_path, relative_path = resolve_upload_path(requested_path, filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        file_path = avoid_existing_path(file_path)
        file_path.parent.mkdir(parents=True, exist_ok=True)

        with open(file_path, "wb") as f:
            content = await file.read()
            f.write(content)

        file_id = datetime.now().strftime("%Y%m%d%H%M%S%f")
        actual_filename = os.path.basename(file_path)
        actual_relative_path = os.path.relpath(file_path, RAW_DIR).replace("\\", "/")
        file_record = {
            "id": file_id,
            "batch_id": batch_id,
            "filename": actual_filename,
            "original_name": filename,
            "profile_id": selected_profile,
            "relative_path": actual_relative_path,
            "original_relative_path": relative_path,
            "source_group": infer_upload_source(actual_relative_path),
            "status": "uploaded",
            "upload_time": now_iso(),
            "raw_path": str(file_path),
            "processed_path": None,
            "target_path": None,
        }
        if industry_selection:
            file_record["selected_industry"] = selected_industry
            file_record["selected_industry_label"] = industry_selection["label"]
            file_record["selected_industry_meta"] = industry_selection["industry"]
            file_record["recommended_target_dir"] = industry_selection["target_dir"]
            file_record["doc_meta"] = {"industry": industry_selection["industry"]}
        meta["files"][file_id] = file_record
        uploaded.append({
            "id": file_id,
            "filename": actual_filename,
            "profile_id": selected_profile,
            "relative_path": actual_relative_path,
            "selected_industry": selected_industry,
            "selected_industry_label": industry_selection["label"] if industry_selection else "",
        })

    if uploaded:
        meta["batches"][batch_id] = {
            "id": batch_id,
            "label": build_batch_label(batch_id, len(uploaded)),
            "created_at": batch_started_at,
            "updated_at": batch_started_at,
            "file_count": len(uploaded),
            "status_counts": {},
            "source_groups": sorted({
                item["relative_path"].split("/")[0] if "/" in item["relative_path"] else "单文件上传"
                for item in uploaded
            }),
        }
        update_batch_stats(meta, batch_id)

    save_metadata(meta)
    return {"uploaded": uploaded, "count": len(uploaded), "batch_id": batch_id if uploaded else None}


# ── 文件列表与删除 ────────────────────────────────────────
@kb_router.get("/files")
async def kb_files(
    status: Optional[str] = None,
    batch_id: Optional[str] = None,
    industry: Optional[str] = None,
    source_level: Optional[str] = None,
    source_group: Optional[str] = None,
    index_status: Optional[str] = None,
    q: Optional[str] = None,
    profile_id: str = "general",
):
    meta = load_metadata()
    try:
        selected_profile = normalize_profile_id(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    all_files = [
        enrich_file_record(file, meta)
        for file in meta["files"].values()
        if normalize_profile_id(file.get("profile_id")) == selected_profile
    ]
    files = all_files
    if status:
        filters = {item.strip() for item in status.split(",") if item.strip()}
        if "ingested" in filters:
            filters.add("入库ed")
        files = [f for f in files if f.get("status") in filters]
    if batch_id:
        files = [f for f in files if f.get("batch_id") == batch_id]
    if industry:
        files = [f for f in files if f.get("doc_meta", {}).get("industry") == industry]
    if source_level:
        files = [f for f in files if f.get("doc_meta", {}).get("source_level") == source_level]
    if source_group:
        files = [f for f in files if f.get("source_group") == source_group]
    if index_status:
        files = [f for f in files if f.get("index_status") == index_status]
    if q:
        needle = q.lower()
        terms = query_terms(q)
        files_matched = []
        for f in files:
            searchable_text = " ".join(filter(None, [
                str(f.get("filename", "")),
                str(f.get("original_name", "")),
                str(f.get("relative_path", "")),
                str(f.get("processed_filename", "")),
                str(f.get("target_relative_path", "")),
                str(f.get("doc_meta", {}).get("title", "")),
                str(f.get("doc_meta", {}).get("industry", "")),
                str(f.get("doc_meta", {}).get("type", "")),
                str(f.get("doc_meta", {}).get("source_level", "")),
                str(f.get("doc_meta", {}).get("updated", "")),
                " ".join(f.get("doc_meta", {}).get("tags", [])),
            ])).lower()

            if needle in searchable_text:
                file_path = f.get("raw_path") or f.get("processed_path") or f.get("target_path")
                if file_path and os.path.exists(file_path):
                    try:
                        content = read_text_file(file_path)
                        f["search_snippet"] = content_snippet(content, terms, radius=150)
                    except Exception:
                        pass
                files_matched.append(f)
        files = files_matched

    files.sort(key=lambda x: x.get("upload_time", ""), reverse=True)
    return {
        "files": files,
        "facets": build_file_facets(all_files, meta),
        "count": len(files),
        "total": len(all_files),
    }


@kb_router.delete("/files/{file_id}")
async def kb_delete_file(file_id: str):
    meta = load_metadata()
    if file_id not in meta["files"]:
        raise HTTPException(status_code=404, detail="文件不存在")

    file_info = meta["files"][file_id]
    kb_root_resolved = Path(KB_ROOT).resolve()
    raw_path = file_info.get("raw_path")
    processed_path = file_info.get("processed_path")
    if raw_path:
        resolved_raw = Path(raw_path).resolve()
        if resolved_raw.is_relative_to(kb_root_resolved) and resolved_raw.is_file():
            os.remove(resolved_raw)
    if processed_path:
        resolved_proc = Path(processed_path).resolve()
        if resolved_proc.is_relative_to(kb_root_resolved) and resolved_proc.is_file():
            os.remove(resolved_proc)

    batch_id = file_info.get("batch_id")
    del meta["files"][file_id]
    update_batch_stats(meta, batch_id)
    save_metadata(meta)

    return {"success": True}


# ── AI 处理流水线 ─────────────────────────────────────────
@kb_router.post("/analyze/{file_id}")
async def kb_analyze(file_id: str):
    meta = load_metadata()
    if file_id not in meta["files"]:
        raise HTTPException(status_code=404, detail="文件不存在")

    file_info = meta["files"][file_id]
    current_status = file_info.get("status", "uploaded")

    if current_status == "analyzing":
        raise HTTPException(status_code=409, detail="文件正在 AI 识别中")
    if current_status in {"ingesting", "ingested", "入库ed"}:
        raise HTTPException(status_code=400, detail="已入库文件不需要重新识别")

    task_id = make_tracking_id("task")
    llm_settings = get_llm_settings()
    file_info["status"] = "analyzing"
    file_info.pop("error", None)
    file_info["analyzing_time"] = now_iso()
    file_info["analysis_task_id"] = task_id
    meta["tasks"][task_id] = {
        "id": task_id,
        "type": "ai_analyze",
        "status": "running",
        "file_id": file_id,
        "batch_id": file_info.get("batch_id"),
        "started_at": file_info["analyzing_time"],
        "model": llm_settings.get("model", ""),
        "base_url": llm_settings.get("base_url", ""),
    }
    update_batch_stats(meta, file_info.get("batch_id"))
    save_metadata(meta)

    try:
        raw_path = resolve_knowledge_file(file_info.get("raw_path"), root=RAW_DIR)
        if not raw_path or not os.path.exists(raw_path):
            raise FileNotFoundError("原始文件不存在")

        content = parse_file(raw_path)
        if content is None:
            raise ValueError("不支持的文件格式")
        # Parser failures are exceptions, not text prefixes in user content.

        industry_selection = industry_selection_for(file_info.get("selected_industry"))
        analysis = await analyze_with_ai(
            content,
            file_info["filename"],
            existing_doc_candidates(),
            preferred_industry=industry_selection["industry"] if industry_selection else None,
        )
        analysis = apply_selected_industry_to_analysis(analysis, file_info)
        finished_at = now_iso()
        file_info["status"] = "analyzed"
        file_info["ai_analysis"] = analysis
        file_info["analysis_time"] = finished_at
        file_info["recommended_target_dir"] = analysis.get("recommended_target_dir", "")
        recommended_filename = safe_recommended_filename(analysis.get("recommended_filename", ""), file_info["filename"])
        analysis["recommended_filename"] = recommended_filename
        file_info["recommended_filename"] = recommended_filename
        file_info["recommended_action"] = analysis.get("recommended_action", "")
        file_info["doc_meta"] = ai_result_to_doc_meta(analysis)
        file_info.pop("error", None)
        meta["tasks"][task_id]["status"] = "success"
        meta["tasks"][task_id]["finished_at"] = finished_at
        meta["tasks"][task_id]["result"] = {
            "recommended_action": analysis.get("recommended_action", ""),
            "recommended_target_dir": analysis.get("recommended_target_dir", ""),
            "recommended_filename": recommended_filename,
            "risk_level": analysis.get("risk_level", ""),
            "confidence": analysis.get("confidence", ""),
        }
        update_batch_stats(meta, file_info.get("batch_id"))
        save_metadata(meta)
        return {"file_id": file_id, "analysis": analysis}
    except Exception as exc:
        file_info["status"] = "analysis_failed"
        file_info["error"] = str(exc)
        file_info["analysis_failed_time"] = now_iso()
        meta["tasks"][task_id]["status"] = "failed"
        meta["tasks"][task_id]["finished_at"] = file_info["analysis_failed_time"]
        meta["tasks"][task_id]["error"] = str(exc)
        update_batch_stats(meta, file_info.get("batch_id"))
        save_metadata(meta)

        if isinstance(exc, FileNotFoundError):
            status_code = 404
        elif isinstance(exc, ValueError):
            status_code = 400
        elif isinstance(exc, RuntimeError):
            status_code = 502
        else:
            status_code = 500
        raise HTTPException(status_code=status_code, detail=str(exc))


@kb_router.post("/process/{file_id}")
async def kb_process(file_id: str):
    meta = load_metadata()
    if file_id not in meta["files"]:
        raise HTTPException(status_code=404, detail="文件不存在")

    file_info = meta["files"][file_id]
    current_status = file_info.get("status", "uploaded")

    if current_status in {"processing", "reviewing"}:
        raise HTTPException(status_code=409, detail="文件正在 AI 整理中")
    if current_status not in {"analyzed", "analysis_failed", "uploaded", "process_failed"}:
        raise HTTPException(status_code=400, detail="当前状态不允许 AI 整理")

    task_id = make_tracking_id("task")
    llm_settings = get_llm_settings()
    file_info["status"] = "processing"
    file_info.pop("error", None)
    file_info["processing_time"] = now_iso()
    file_info["process_task_id"] = task_id
    meta["tasks"][task_id] = {
        "id": task_id,
        "type": "ai_process",
        "status": "running",
        "file_id": file_id,
        "batch_id": file_info.get("batch_id"),
        "started_at": file_info["processing_time"],
        "model": llm_settings.get("model", ""),
        "base_url": llm_settings.get("base_url", ""),
    }
    update_batch_stats(meta, file_info.get("batch_id"))
    save_metadata(meta)

    try:
        raw_path = file_info.get("raw_path")
        if not raw_path or not os.path.exists(raw_path):
            raise FileNotFoundError("原始文件不存在")

        content = parse_file(raw_path)
        if content is None:
            raise ValueError("不支持的文件格式")

        # Parser failures are exceptions, not text prefixes in user content.

        analysis = file_info.get("ai_analysis") or {}
        processed_content = await process_with_ai(content, file_info["filename"], analysis)

        processed_path, processed_filename = resolve_processed_output_path(file_info)

        with open(processed_path, "w", encoding="utf-8") as f:
            f.write(processed_content)

        file_info["status"] = "reviewing"
        file_info["processed_path"] = processed_path
        file_info["processed_filename"] = processed_filename
        file_info["processed_time"] = now_iso()
        file_info["doc_meta"] = metadata_from_markdown(processed_content)
        file_info.pop("error", None)
        meta["tasks"][task_id]["status"] = "success"
        meta["tasks"][task_id]["finished_at"] = file_info["processed_time"]
        meta["tasks"][task_id]["output_filename"] = processed_filename
        update_batch_stats(meta, file_info.get("batch_id"))
        save_metadata(meta)

        review_task_id = make_tracking_id("task")
        file_info["review_task_id"] = review_task_id
        file_info["reviewing_time"] = now_iso()
        meta["tasks"][review_task_id] = {
            "id": review_task_id,
            "type": "ai_review",
            "status": "running",
            "file_id": file_id,
            "batch_id": file_info.get("batch_id"),
            "started_at": file_info["reviewing_time"],
            "model": llm_settings.get("model", ""),
            "base_url": llm_settings.get("base_url", ""),
        }
        save_metadata(meta)

        try:
            review = await review_with_ai(processed_content, file_info["filename"], analysis)
            review = apply_selected_industry_to_analysis(review, file_info)
            finished_at = now_iso()
            decision = review.get("decision", "needs_review")
            file_info["ai_review"] = review
            file_info["review_time"] = finished_at
            file_info["recommended_target_dir"] = review.get("recommended_target_dir") or analysis.get("recommended_target_dir", "")
            file_info["recommended_filename"] = safe_recommended_filename(
                review.get("recommended_filename") or analysis.get("recommended_filename", ""),
                file_info["filename"],
            )
            file_info["index_profile"] = {
                "summary": review.get("summary", ""),
                "keywords": review.get("index_keywords", []),
                "suggested_questions": review.get("suggested_questions", []),
            }
            file_info["status"] = "reviewed" if decision == "ready" else "needs_review"
            meta["tasks"][review_task_id]["status"] = "success"
            meta["tasks"][review_task_id]["finished_at"] = finished_at
            meta["tasks"][review_task_id]["result"] = {
                "decision": decision,
                "quality_score": review.get("quality_score", 0),
                "recommended_target_dir": file_info.get("recommended_target_dir", ""),
            }
        except Exception as review_exc:
            finished_at = now_iso()
            file_info["status"] = "review_failed"
            file_info["review_error"] = str(review_exc)
            file_info["review_failed_time"] = finished_at
            meta["tasks"][review_task_id]["status"] = "failed"
            meta["tasks"][review_task_id]["finished_at"] = finished_at
            meta["tasks"][review_task_id]["error"] = str(review_exc)

        update_batch_stats(meta, file_info.get("batch_id"))
        save_metadata(meta)

        return {
            "file_id": file_id,
            "filename": processed_filename,
            "content": processed_content,
            "review": file_info.get("ai_review"),
            "status": file_info.get("status"),
        }
    except Exception as exc:
        file_info["status"] = "process_failed"
        file_info["error"] = str(exc)
        file_info["process_failed_time"] = now_iso()
        meta["tasks"][task_id]["status"] = "failed"
        meta["tasks"][task_id]["finished_at"] = file_info["process_failed_time"]
        meta["tasks"][task_id]["error"] = str(exc)
        update_batch_stats(meta, file_info.get("batch_id"))
        save_metadata(meta)

        if isinstance(exc, FileNotFoundError):
            status_code = 404
        elif isinstance(exc, ValueError):
            status_code = 400
        elif isinstance(exc, RuntimeError):
            status_code = 502
        else:
            status_code = 500
        raise HTTPException(status_code=status_code, detail=str(exc))


@kb_router.post("/review/{file_id}")
async def kb_review(file_id: str):
    meta = load_metadata()
    if file_id not in meta["files"]:
        raise HTTPException(status_code=404, detail="文件不存在")

    file_info = meta["files"][file_id]
    processed_path = file_info.get("processed_path")
    if not processed_path or not os.path.exists(processed_path):
        raise HTTPException(status_code=404, detail="处理后的文件不存在")

    current_status = file_info.get("status")
    if current_status in {"reviewing", "ingesting"}:
        raise HTTPException(status_code=409, detail="文件正在处理中")
    if current_status not in READY_TO_INGEST_STATUSES | {"reviewing"}:
        raise HTTPException(status_code=400, detail="当前状态不允许 AI 检查")

    task_id = make_tracking_id("task")
    llm_settings = get_llm_settings()
    file_info["status"] = "reviewing"
    file_info.pop("review_error", None)
    file_info["reviewing_time"] = now_iso()
    file_info["review_task_id"] = task_id
    meta["tasks"][task_id] = {
        "id": task_id,
        "type": "ai_review",
        "status": "running",
        "file_id": file_id,
        "batch_id": file_info.get("batch_id"),
        "started_at": file_info["reviewing_time"],
        "model": llm_settings.get("model", ""),
        "base_url": llm_settings.get("base_url", ""),
    }
    update_batch_stats(meta, file_info.get("batch_id"))
    save_metadata(meta)

    try:
        content = read_text_file(processed_path)
        analysis = file_info.get("ai_analysis") or {}
        review = await review_with_ai(content, file_info["filename"], analysis)
        review = apply_selected_industry_to_analysis(review, file_info)
        finished_at = now_iso()
        decision = review.get("decision", "needs_review")
        file_info["ai_review"] = review
        file_info["review_time"] = finished_at
        file_info["recommended_target_dir"] = review.get("recommended_target_dir") or file_info.get("recommended_target_dir", "")
        file_info["recommended_filename"] = safe_recommended_filename(
            review.get("recommended_filename") or file_info.get("recommended_filename", ""),
            file_info["filename"],
        )
        file_info["index_profile"] = {
            "summary": review.get("summary", ""),
            "keywords": review.get("index_keywords", []),
            "suggested_questions": review.get("suggested_questions", []),
        }
        file_info["status"] = "reviewed" if decision == "ready" else "needs_review"
        file_info.pop("review_error", None)
        meta["tasks"][task_id]["status"] = "success"
        meta["tasks"][task_id]["finished_at"] = finished_at
        meta["tasks"][task_id]["result"] = {
            "decision": decision,
            "quality_score": review.get("quality_score", 0),
            "recommended_target_dir": file_info.get("recommended_target_dir", ""),
        }
        update_batch_stats(meta, file_info.get("batch_id"))
        save_metadata(meta)
        return {"file_id": file_id, "review": review, "status": file_info["status"]}
    except Exception as exc:
        file_info["status"] = "review_failed"
        file_info["review_error"] = str(exc)
        file_info["review_failed_time"] = now_iso()
        meta["tasks"][task_id]["status"] = "failed"
        meta["tasks"][task_id]["finished_at"] = file_info["review_failed_time"]
        meta["tasks"][task_id]["error"] = str(exc)
        update_batch_stats(meta, file_info.get("batch_id"))
        save_metadata(meta)

        status_code = 502 if isinstance(exc, RuntimeError) else 500
        raise HTTPException(status_code=status_code, detail=str(exc))


@kb_router.get("/preview/{file_id}")
async def kb_preview(file_id: str):
    meta = load_metadata()
    if file_id not in meta["files"]:
        raise HTTPException(status_code=404, detail="文件不存在")

    file_info = meta["files"][file_id]
    status = file_info.get("status", "uploaded")

    if status in RAW_PREVIEW_STATUSES:
        raw_path = file_info.get("raw_path")
        if not raw_path or not os.path.exists(raw_path):
            raise HTTPException(status_code=404, detail="原始文件不存在")
        try:
            content = parse_file(raw_path)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="文件解析失败") from exc
        if content is None:
            raise HTTPException(status_code=400, detail="不支持的文件格式")
        return {"content": content, "status": status, "preview_type": "raw"}

    if status in PROCESSED_PREVIEW_STATUSES:
        processed_path = resolve_knowledge_file(file_info.get("processed_path"), root=PROCESSED_DIR)
        target_path = resolve_knowledge_file(
            file_info.get("target_path"),
            root=str(resolve_docs_dir(file_info.get("profile_id"))),
            restore=False,
        )
        preview_path = processed_path if processed_path and os.path.exists(processed_path) else target_path
        if not preview_path or not os.path.exists(preview_path):
            raise HTTPException(status_code=404, detail="处理后的文件不存在")
        content = read_text_file(preview_path)
        return {"content": content, "status": status, "preview_type": "processed"}

    raise HTTPException(status_code=400, detail="文件状态异常")


@kb_router.post("/update/{file_id}")
async def kb_update(file_id: str, payload: KBUpdateRequest = Depends(parse_kb_update_request)):
    content = payload.content
    meta = load_metadata()
    if file_id not in meta["files"]:
        raise HTTPException(status_code=404, detail="文件不存在")

    file_info = meta["files"][file_id]

    if not file_info.get("processed_path"):
        processed_path, processed_filename = resolve_processed_output_path(file_info)
        file_info["processed_path"] = processed_path
        file_info["processed_filename"] = processed_filename

    target_processed = Path(file_info["processed_path"]).resolve()
    if not target_processed.is_relative_to(Path(KB_ROOT).resolve()):
        raise HTTPException(status_code=400, detail="非法处理文件路径")
    target_processed.parent.mkdir(parents=True, exist_ok=True)
    with open(target_processed, "w", encoding="utf-8") as f:
        f.write(content)

    file_info["status"] = "needs_review"
    file_info["processed_time"] = now_iso()
    file_info["doc_meta"] = metadata_from_markdown(content)
    file_info["ai_review"] = {
        "decision": "needs_review",
        "quality_score": 0,
        "summary": "人工编辑后需要重新检查。",
        "issues": ["内容已被人工修改，建议重新执行 AI 检查。"],
        "required_fixes": [],
        "index_keywords": [],
        "suggested_questions": [],
        "risk_notes": [],
        "recommended_target_dir": file_info.get("recommended_target_dir", ""),
    }
    file_info.pop("error", None)
    update_batch_stats(meta, file_info.get("batch_id"))
    save_metadata(meta)

    return {"success": True}


@kb_router.post("/reset/{file_id}")
async def kb_reset(file_id: str):
    meta = load_metadata()
    if file_id not in meta["files"]:
        raise HTTPException(status_code=404, detail="文件不存在")

    file_info = meta["files"][file_id]
    current_status = file_info.get("status", "uploaded")
    file_info["processing_generation"] = int(file_info.get("processing_generation", 0)) + 1

    task_ids = [file_info.get("analysis_task_id"), file_info.get("process_task_id"), file_info.get("review_task_id")]
    for tid in task_ids:
        if tid and tid in meta.get("tasks", {}):
            if meta["tasks"][tid].get("status") == "running":
                meta["tasks"][tid]["status"] = "failed"
                meta["tasks"][tid]["error"] = "用户手动重置了任务状态"
                meta["tasks"][tid]["finished_at"] = now_iso()

    if current_status in {"analyzing", "analysis_failed"}:
        file_info["status"] = "uploaded"
    elif current_status in {"processing", "process_failed", "reviewing", "review_failed"}:
        if file_info.get("ai_analysis"):
            file_info["status"] = "analyzed"
        else:
            file_info["status"] = "uploaded"
    elif current_status in {"ingesting", "ingest_failed"}:
        file_info["status"] = "needs_review"

    file_info.pop("error", None)
    file_info.pop("analysis_error", None)
    file_info.pop("process_error", None)
    file_info.pop("review_error", None)

    update_batch_stats(meta, file_info.get("batch_id"))
    save_metadata(meta)
    return {"success": True, "new_status": file_info["status"]}


# ── 入库与索引 ────────────────────────────────────────────
@kb_router.post("/confirm/{file_id}")
async def kb_confirm(
    file_id: str,
    target_dir: str = Form("industries"),
    profile_id: str | None = Form(None),
):
    meta = load_metadata()
    if file_id not in meta["files"]:
        raise HTTPException(status_code=404, detail="文件不存在")

    file_info = meta["files"][file_id]
    try:
        selected_profile = normalize_profile_id(
            profile_id if profile_id is not None else file_info.get("profile_id")
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    current_status = file_info.get("status")
    if current_status == "ingesting":
        raise HTTPException(status_code=409, detail="文件正在入库中")
    if current_status not in READY_TO_INGEST_STATUSES:
        raise HTTPException(status_code=400, detail="文件未处理，无法入库")

    ingestion_id = make_tracking_id("ingestion")
    file_info["status"] = "ingesting"
    file_info.pop("error", None)
    file_info["ingesting_time"] = now_iso()
    file_info["ingestion_id"] = ingestion_id
    meta["ingestions"][ingestion_id] = {
        "id": ingestion_id,
        "status": "running",
        "file_id": file_id,
        "batch_id": file_info.get("batch_id"),
        "profile_id": selected_profile,
        "target_dir": target_dir,
        "started_at": file_info["ingesting_time"],
    }
    update_batch_stats(meta, file_info.get("batch_id"))
    save_metadata(meta)

    try:
        result = copy_processed_to_docs(file_info, target_dir, selected_profile)
        visibility_update = refresh_site_discoverability([result["target_relative_path"]]) if selected_profile == "tax" else {
            "collection_indexes": [],
            "site_build": {"success": True, "skipped": True, "message": "独立知识包本地入库，不构建默认画像站点"},
        }
        now = now_iso()
        file_info["status"] = "ingested"
        file_info["target_path"] = result["target_path"]
        file_info["profile_id"] = selected_profile
        file_info["target_relative_path"] = result["target_relative_path"]
        file_info["doc_meta"] = result["doc_meta"]
        file_info["ingested_time"] = now
        file_info["入库_time"] = now
        file_info["index_status"] = "pending_index"
        file_info.pop("error", None)
        meta["ingestions"][ingestion_id]["status"] = "success"
        meta["ingestions"][ingestion_id]["finished_at"] = now
        meta["ingestions"][ingestion_id]["target_relative_path"] = file_info["target_relative_path"]
        meta["ingestions"][ingestion_id]["doc_meta"] = file_info.get("doc_meta", {})
        meta["ingestions"][ingestion_id]["collection_indexes"] = visibility_update["collection_indexes"]
        meta["ingestions"][ingestion_id]["site_build"] = visibility_update["site_build"]
        update_batch_stats(meta, file_info.get("batch_id"))
        save_metadata(meta)

        return {
            "success": True,
            "target_path": file_info["target_path"],
            "target_relative_path": file_info["target_relative_path"],
            "doc_meta": file_info.get("doc_meta", {}),
            "collection_indexes": visibility_update["collection_indexes"],
            "site_build": visibility_update["site_build"],
            "message": "入库成功",
        }
    except Exception as exc:
        file_info["status"] = "ingest_failed"
        file_info["error"] = str(exc)
        file_info["ingest_failed_time"] = now_iso()
        meta["ingestions"][ingestion_id]["status"] = "failed"
        meta["ingestions"][ingestion_id]["finished_at"] = file_info["ingest_failed_time"]
        meta["ingestions"][ingestion_id]["error"] = str(exc)
        update_batch_stats(meta, file_info.get("batch_id"))
        save_metadata(meta)

        if isinstance(exc, FileNotFoundError):
            status_code = 404
        elif isinstance(exc, ValueError):
            status_code = 400
        else:
            status_code = 500
        raise HTTPException(status_code=status_code, detail=str(exc))


@kb_router.post("/confirm-all")
async def kb_confirm_all(
    target_dir: str = Form("industries"),
    profile_id: str | None = Form(None),
):
    meta = load_metadata()
    try:
        selected_profile = normalize_profile_id(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    processed_files = [
        file_info
        for file_info in meta["files"].values()
        if file_info.get("status") in READY_TO_INGEST_STATUSES
        and normalize_profile_id(file_info.get("profile_id")) == selected_profile
    ]

    results = []
    successful_targets = []
    successful_ingestion_ids = []
    for file_info in processed_files:
        ingestion_id = make_tracking_id("ingestion")
        file_info["status"] = "ingesting"
        file_info.pop("error", None)
        file_info["ingesting_time"] = now_iso()
        file_info["ingestion_id"] = ingestion_id
        meta["ingestions"][ingestion_id] = {
            "id": ingestion_id,
            "status": "running",
            "file_id": file_info.get("id"),
            "batch_id": file_info.get("batch_id"),
            "profile_id": selected_profile,
            "target_dir": target_dir,
            "started_at": file_info["ingesting_time"],
        }
        try:
            result = copy_processed_to_docs(file_info, target_dir, selected_profile)
            now = now_iso()
            file_info["status"] = "ingested"
            file_info["target_path"] = result["target_path"]
            file_info["target_relative_path"] = result["target_relative_path"]
            file_info["profile_id"] = selected_profile
            file_info["doc_meta"] = result["doc_meta"]
            file_info["ingested_time"] = now
            file_info["入库_time"] = now
            file_info["index_status"] = "pending_index"
            file_info.pop("error", None)
            meta["ingestions"][ingestion_id]["status"] = "success"
            meta["ingestions"][ingestion_id]["finished_at"] = now
            meta["ingestions"][ingestion_id]["target_relative_path"] = file_info["target_relative_path"]
            meta["ingestions"][ingestion_id]["doc_meta"] = file_info.get("doc_meta", {})
            update_batch_stats(meta, file_info.get("batch_id"))
            successful_targets.append(file_info["target_relative_path"])
            successful_ingestion_ids.append(ingestion_id)
            results.append({
                "filename": file_info.get("processed_filename", file_info["filename"]),
                "target_relative_path": file_info["target_relative_path"],
                "success": True,
            })
        except Exception as e:
            file_info["status"] = "ingest_failed"
            file_info["error"] = str(e)
            file_info["ingest_failed_time"] = now_iso()
            meta["ingestions"][ingestion_id]["status"] = "failed"
            meta["ingestions"][ingestion_id]["finished_at"] = file_info["ingest_failed_time"]
            meta["ingestions"][ingestion_id]["error"] = str(e)
            update_batch_stats(meta, file_info.get("batch_id"))
            results.append({"filename": file_info["filename"], "success": False, "error": str(e)})

    visibility_update = {
        "collection_indexes": [],
        "site_build": {"success": True, "message": "Profile-scoped knowledge packs do not update a public site"},
    }
    for ingestion_id in successful_ingestion_ids:
        meta["ingestions"][ingestion_id]["collection_indexes"] = visibility_update["collection_indexes"]
        meta["ingestions"][ingestion_id]["site_build"] = visibility_update["site_build"]

    save_metadata(meta)
    return {
        "results": results,
        "count": len([r for r in results if r["success"]]),
        "collection_indexes": visibility_update["collection_indexes"],
        "site_build": visibility_update["site_build"],
    }


@kb_router.post("/reindex")
async def kb_reindex(
    profile_id: str = Query("general", description="画像 id，默认 general"),
):
    meta = load_metadata()
    try:
        selected_profile = normalize_profile_id(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    run_id = make_tracking_id("index")
    started_at = now_iso()
    sync_result = sync_ingested_file_metadata(meta, selected_profile)
    for index_run in meta.get("index_runs", {}).values():
        if (
            index_run.get("status") == "running"
            and normalize_profile_id(index_run.get("profile_id")) == selected_profile
        ):
            index_run["status"] = "failed"
            index_run["finished_at"] = started_at
            index_run["error"] = "上一次问答资料更新未正常结束，已被新的更新任务替换"
    meta["index_runs"][run_id] = {
        "id": run_id,
        "status": "running",
        "profile_id": selected_profile,
        "started_at": started_at,
        "metadata_sync": sync_result,
    }
    save_metadata(meta)
    try:
        _retrievers.clear()
        docs = management_doc_records(meta, selected_profile)
        build_vector_db(profile_id=selected_profile)
        finished_at = now_iso()
        # Replace only this pack's receipts; other explicit profiles remain intact.
        indexed_docs = meta.get("indexed_docs", {})
        meta["indexed_docs"] = {
            key: record
            for key, record in indexed_docs.items()
            if isinstance(record, dict)
            and record.get("profile_id") != selected_profile
            and not (selected_profile == "tax" and not record.get("profile_id"))
        }
        for doc in docs:
            meta["indexed_docs"][f"{doc['profile_id']}/{doc['path']}"] = {
                "path": doc["path"],
                "profile_id": doc["profile_id"],
                "indexed_at": finished_at,
                "index_run_id": run_id,
            }
        for file_info in meta["files"].values():
            if normalize_profile_id(file_info.get("profile_id")) != selected_profile:
                continue
            file_info["index_status"] = index_status_for_file(file_info, meta)
            if file_info["index_status"] == "indexed":
                file_info["indexed_at"] = finished_at
                file_info["index_run_id"] = run_id
        meta["index_runs"][run_id]["status"] = "success"
        meta["index_runs"][run_id]["finished_at"] = finished_at
        meta["index_runs"][run_id]["doc_count"] = len(docs)
        meta["index_runs"][run_id]["metadata_sync"] = sync_result
        _retrievers.clear()
        save_metadata(meta)
        return {
            "success": True,
            "message": "问答资料更新完成",
            "index_run_id": run_id,
            "doc_count": len(docs),
            "metadata_sync": sync_result,
        }
    except Exception as e:
        meta["index_runs"][run_id]["status"] = "failed"
        meta["index_runs"][run_id]["finished_at"] = now_iso()
        meta["index_runs"][run_id]["error"] = str(e)
        save_metadata(meta)
        raise HTTPException(status_code=500, detail=f"问答资料更新失败: {str(e)}")


@kb_router.post("/metadata/sync")
async def kb_metadata_sync(
    profile_id: str = Query("general", description="画像 id，默认 general"),
):
    meta = load_metadata()
    try:
        selected_profile = normalize_profile_id(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result = sync_ingested_file_metadata(meta, selected_profile)
    save_metadata(meta)
    visibility_update = refresh_site_discoverability(result["site_targets"])
    return {
        "success": True,
        **result,
        "collection_indexes": visibility_update["collection_indexes"],
        "site_build": visibility_update["site_build"],
    }


# ── 文档库与搜索 ──────────────────────────────────────────
@kb_router.get("/docs")
async def kb_docs(
    q: Optional[str] = None,
    industry: Optional[str] = None,
    type: Optional[str] = None,
    risk_level: Optional[str] = None,
    source_level: Optional[str] = None,
    status: Optional[str] = None,
    index_status: Optional[str] = None,
    missing_source: bool = False,
    profile_id: str = "general",
):
    meta = load_metadata()
    docs = management_doc_records(meta, profile_id)

    def matches(doc: dict) -> bool:
        if industry and doc.get("industry") != industry:
            return False
        if type and doc.get("type") != type:
            return False
        if risk_level and doc.get("risk_level") != risk_level:
            return False
        if source_level and doc.get("source_level") != source_level:
            return False
        if status and doc.get("status") != status:
            return False
        if index_status and doc.get("index_status") != index_status:
            return False
        if missing_source and not doc.get("missing_source"):
            return False
        if q:
            needle = q.lower()
            haystack = " ".join([
                str(doc.get("title", "")),
                str(doc.get("path", "")),
                str(doc.get("industry", "")),
                str(doc.get("type", "")),
                str(doc.get("source_level", "")),
                " ".join(doc.get("tags", [])),
            ]).lower()
            if needle not in haystack:
                return False
        return True

    filtered_docs = []
    terms = query_terms(q) if q else []
    for doc in docs:
        if matches(doc):
            if q:
                full_path = str(resolve_docs_relative_path(doc["path"], doc["profile_id"]))
                try:
                    content = read_text_file(full_path)
                    doc["search_snippet"] = content_snippet(content, terms, radius=150)
                except Exception:
                    pass
            filtered_docs.append(doc)

    facets = {
        "industries": sorted({doc.get("industry") for doc in docs if doc.get("industry")}),
        "types": sorted({doc.get("type") for doc in docs if doc.get("type")}),
        "risk_levels": sorted({doc.get("risk_level") for doc in docs if doc.get("risk_level")}),
        "source_levels": sorted({doc.get("source_level") for doc in docs if doc.get("source_level")}),
        "statuses": sorted({doc.get("status") for doc in docs if doc.get("status")}),
        "index_statuses": sorted({doc.get("index_status") for doc in docs if doc.get("index_status")}),
    }
    return {"docs": filtered_docs, "facets": facets, "count": len(filtered_docs), "total": len(docs)}


@kb_router.get("/search")
async def kb_search(
    q: str = Query(..., min_length=1),
    industry: Optional[str] = None,
    type: Optional[str] = None,
    limit: int = Query(20, ge=1, le=100),
    profile_id: str = Query("general", description="画像 id，默认 general"),
):
    results = []
    needle = q.lower()
    meta = load_metadata()
    try:
        selected_profile = normalize_profile_id(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    for doc in management_doc_records(meta, selected_profile):
        if industry and doc.get("industry") != industry:
            continue
        if type and doc.get("type") != type:
            continue

        full_path = str(resolve_docs_relative_path(doc["path"], doc["profile_id"]))
        content = read_text_file(full_path)
        haystack = content.lower()
        pos = haystack.find(needle)
        title_hit = needle in str(doc.get("title", "")).lower()
        path_hit = needle in doc["path"].lower()
        if pos == -1 and not title_hit and not path_hit:
            continue

        if pos >= 0:
            start = max(0, pos - 80)
            end = min(len(content), pos + len(q) + 160)
            snippet = content[start:end].replace("\n", " ").strip()
        else:
            snippet = doc.get("title", "")

        score = 0
        if title_hit:
            score += 3
        if path_hit:
            score += 2
        if pos >= 0:
            score += 1

        results.append({**doc, "snippet": snippet, "score": score})

    results.sort(key=lambda item: (-item["score"], item["path"]))
    return {"results": results[:limit], "count": min(len(results), limit), "total": len(results)}


@kb_router.delete("/docs/{path:path}")
async def kb_delete_doc(path: str, profile_id: str = "general"):
    try:
        selected_profile = normalize_profile_id(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    docs_root = Path(resolve_docs_dir(selected_profile)).resolve()
    candidate = (docs_root / path).resolve()
    try:
        candidate.relative_to(docs_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="文件路径超出知识库目录") from exc
    if candidate == docs_root or not candidate.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    global retriever
    with _path_lock(Path(META_FILE).resolve()):
        meta = load_metadata()
        relative = candidate.relative_to(docs_root).as_posix()
        recovery_dir = Path(KB_ROOT) / "uploads" / "deleted-documents"
        recovery_dir.mkdir(parents=True, exist_ok=True)
        preserved = recovery_dir / (make_tracking_id("deleted") + candidate.suffix)
        candidate.replace(preserved)
        try:
            for file_id, record in list(meta["files"].items()):
                if (
                    normalize_profile_id(record.get("profile_id")) == selected_profile
                    and (
                        record.get("target_relative_path") == relative
                        or record.get("target_path") == str(candidate)
                    )
                ):
                    del meta["files"][file_id]
            meta["indexed_docs"].pop(f"{selected_profile}/{relative}", None)
            if selected_profile == "tax":
                meta["indexed_docs"].pop(relative, None)
            save_metadata(meta)
        except BaseException:
            preserved.replace(candidate)
            raise
        retriever = None
    return {"success": True}


# ── AI 问答（SSE 流式）────────────────────────────────────
@kb_router.post("/chat")
async def kb_chat(request: ChatRequest):
    entries = retrieve_context_entries(request.message, profile_id=request.profile_id)
    context_text = "\n\n---\n\n".join([
        f"来源: {entry['source']}\n检索方式: {entry['method']}\n内容:\n{entry['content']}"
        for entry in entries
    ]) or "未检索到相关资料。"

    page_context_str = ""
    if request.context and (request.context.title or request.context.url):
        page_context_str = f"你当前正陪伴用户阅读文档《{request.context.title or '未知标题'}》（路径：{request.context.url or '未知'}）。如果用户的问题指向模糊，请优先结合该文档的语境进行解答。\n\n"

    system_prompt = (
        "你是当前知识库的检索助手。请基于提供的【参考信息】回答用户问题。\n"
        f"{page_context_str}"
        "如果参考信息中没有相关答案，请直接告知用户无法回答，不要胡编乱造。\n"
        "回答请使用清晰的 Markdown 格式。\n\n"
        f"【参考信息】:\n{context_text}"
    )

    async def generate_stream():
        try:
            client = get_ai_llm_client()
        except Exception:
            yield {"data": "Error: 尚未配置有效的 LLM_API_KEY，请先在内容管理的大模型接入页保存配置。"}
            yield {"data": "[DONE]"}
            return

        try:
            settings = get_llm_settings()
            stream = await client.chat.completions.create(
                model=settings["model"] or "deepseek-chat",
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": request.message},
                ],
                stream=True,
            )
            async for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    content = chunk.choices[0].delta.content
                    formatted_content = content.replace("\n", "\\n")
                    yield {"data": formatted_content}
            yield {"data": "[DONE]"}
        except Exception as e:
            yield {"data": f"Error: {str(e)}"}

    return EventSourceResponse(generate_stream())


# ── 工作台看板 ────────────────────────────────────────────
@kb_router.get("/dashboard")
async def kb_dashboard(profile_id: str = "general"):
    meta = load_metadata()
    try:
        selected_profile = normalize_profile_id(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    selected_file_records = [
        file for file in meta["files"].values()
        if normalize_profile_id(file.get("profile_id")) == selected_profile
    ]
    files = [enrich_file_record(file, meta) for file in selected_file_records]
    docs = management_doc_records(meta, selected_profile)
    selected_file_ids = {file.get("id") for file in selected_file_records}
    failed_statuses = {"analysis_failed", "process_failed", "review_failed", "ingest_failed"}
    ai_pending_statuses = {"uploaded", "analyzing", "analyzed", "analysis_failed", "processing", "process_failed"}

    status_counts: dict[str, int] = {}
    for file in files:
        status = file.get("status", "uploaded")
        status_counts[status] = status_counts.get(status, 0) + 1

    pending_ai = [file for file in files if file.get("status") in ai_pending_statuses]
    ready_to_ingest = [file for file in files if file.get("status") in READY_TO_INGEST_STATUSES]
    ingested = [file for file in files if file.get("status") in INGESTED_STATUSES]
    indexed_files = [file for file in files if file.get("index_status") == "indexed"]
    failed_files = [file for file in files if file.get("status") in failed_statuses]
    pending_index = [file for file in ingested if file.get("index_status") != "indexed"]
    latest_ingested = sorted(
        ingested,
        key=lambda item: item.get("ingested_time") or item.get("入库_time") or item.get("upload_time", ""),
        reverse=True,
    )[:5]
    latest_tasks = sorted(
        (
            task for task in meta.get("tasks", {}).values()
            if task.get("file_id") in selected_file_ids
        ),
        key=lambda item: item.get("started_at", ""),
        reverse=True,
    )[:5]
    latest_index_runs = sorted(
        (
            run for run in meta.get("index_runs", {}).values()
            if normalize_profile_id(run.get("profile_id")) == selected_profile
        ),
        key=lambda item: item.get("started_at", ""),
        reverse=True,
    )
    latest_index_run = latest_index_runs[0] if latest_index_runs else {}

    if failed_files:
        next_action = {
            "type": "filter_errors",
            "label": "先处理异常",
            "detail": f"有 {len(failed_files)} 个文件处理失败，建议先定位失败原因。",
        }
    elif pending_ai:
        next_action = {
            "type": "run_ai_flow",
            "label": "开始整理",
            "detail": f"有 {len(pending_ai)} 个文件还没完成 AI 识别、整理或检查。",
        }
    elif ready_to_ingest:
        next_action = {
            "type": "confirm_ready",
            "label": "确认入库",
            "detail": f"有 {len(ready_to_ingest)} 个文件已整理，等待确认入库。",
        }
    elif pending_index:
        next_action = {
            "type": "reindex",
            "label": "更新问答资料",
            "detail": f"有 {len(pending_index)} 个已入库文件可关键词检索，尚未建立向量索引。",
        }
    else:
        next_action = {
            "type": "upload",
            "label": "继续上传资料",
            "detail": "当前没有待处理事项，可以继续补充资料。",
        }

    docs_total = len(docs)
    indexed_cnt = len(indexed_files)
    return {
        "total_docs": docs_total,
        "total_files": len(files),
        "pending_files": len(pending_ai),
        "index_status": f"已建立 ({indexed_cnt} 篇)" if indexed_cnt else "未建立（关键词检索可用）",
        "summary": {
            "files_total": len(files),
            "docs_total": docs_total,
            "pending_ai": len(pending_ai),
            "ready_to_ingest": len(ready_to_ingest),
            "ingested": len(ingested),
            "indexed_files": indexed_cnt,
            "pending_index": len(pending_index),
            "failed": len(failed_files),
            "status_counts": status_counts,
            "latest_index_status": latest_index_run.get("status", "none"),
            "latest_index_time": latest_index_run.get("finished_at") or latest_index_run.get("started_at", ""),
        },
        "next_action": next_action,
        "recent_ingested": [
            {
                "id": file.get("id"),
                "title": file.get("doc_meta", {}).get("title") or file.get("filename"),
                "target_relative_path": file.get("target_relative_path"),
                "ingested_time": file.get("ingested_time") or file.get("入库_time"),
                "index_status": file.get("index_status"),
            }
            for file in latest_ingested
        ],
        "recent_tasks": latest_tasks,
        "failed_files": [
            {
                "id": file.get("id"),
                "filename": file.get("filename"),
                "status": file.get("status"),
                "error": file.get("error") or file.get("analysis_error") or file.get("process_error") or file.get("review_error"),
            }
            for file in failed_files[:5]
        ],
    }


# ── 任务与全链路追踪 ───────────────────────────────────────
@kb_router.get("/tracking")
async def kb_tracking(profile_id: str = "general"):
    meta = load_metadata()
    try:
        selected_profile = normalize_profile_id(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    files = [
        file for file in meta["files"].values()
        if normalize_profile_id(file.get("profile_id")) == selected_profile
    ]
    file_ids = {file.get("id") for file in files}
    batch_ids = {file.get("batch_id") for file in files if file.get("batch_id")}

    def sorted_values(key: str, time_key: str, values=None) -> list[dict]:
        return sorted(
            meta.get(key, {}).values() if values is None else values,
            key=lambda item: item.get(time_key, ""),
            reverse=True,
        )

    status_counts: dict[str, int] = {}
    for file in files:
        status = file.get("status", "uploaded")
        status_counts[status] = status_counts.get(status, 0) + 1
    batches = [batch for batch_id, batch in meta["batches"].items() if batch_id in batch_ids]
    tasks = [task for task in meta["tasks"].values() if task.get("file_id") in file_ids]
    ingestions = [
        ingestion for ingestion in meta["ingestions"].values()
        if ingestion.get("file_id") in file_ids
    ]
    index_runs = [
        run for run in meta["index_runs"].values()
        if normalize_profile_id(run.get("profile_id")) == selected_profile
    ]

    return {
        "summary": {
            "file_count": len(files),
            "batch_count": len(batches),
            "task_count": len(tasks),
            "ingestion_count": len(ingestions),
            "index_run_count": len(index_runs),
            "status_counts": status_counts,
        },
        "batches": sorted_values("batches", "created_at", batches),
        "tasks": sorted_values("tasks", "started_at", tasks),
        "ingestions": sorted_values("ingestions", "started_at", ingestions),
        "index_runs": sorted_values("index_runs", "started_at", index_runs),
    }


# ═══════════════════════════════════════════════════════════
# Profile-scoped knowledge retrieval API for local workflow integrations.
# ═══════════════════════════════════════════════════════════


def _local_keyword_search(query: str, limit: int = 5, docs_dir: str | None = None) -> list[dict]:
    """本地关键词检索（不依赖向量数据库）。"""
    root_dir = docs_dir or DOCS_DIR
    if not Path(root_dir).exists():
        return []

    terms = []
    text = (query or "").lower().strip()
    if len(text) >= 2:
        terms.append(text)
    for term in re.findall(r"[a-zA-Z0-9_./:-]{2,}|[\u4e00-\u9fff]{2,}", query or ""):
        terms.append(term.lower())
    terms = sorted(set(terms), key=len, reverse=True)
    if not terms:
        return []

    results = []
    for root, dirs, files in os.walk(root_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in files:
            if not fname.endswith(".md"):
                continue
            fpath = os.path.join(root, fname)
            try:
                with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
            except Exception:
                continue

            rel_path = os.path.relpath(fpath, root_dir).replace("\\", "/")
            title = fname.replace(".md", "")
            fm_match = re.match(
                r"^---[ \t]*\r?\n(?:(?!---[ \t]*(?:\r?\n|$)).)*?^title:\s*(.+?)[ \t]*\r?\n(?:(?!---[ \t]*(?:\r?\n|$)).)*?^---[ \t]*(?:\r?\n|$)",
                content,
                re.DOTALL | re.MULTILINE,
            )
            if fm_match:
                title = fm_match.group(1).strip().strip('"').strip("'")

            lowered = content.lower()
            title_lower = title.lower()
            score = 0
            for term in terms:
                if term in title_lower:
                    score += 8
                if term in rel_path.lower():
                    score += 6
                count = lowered.count(term)
                if count:
                    score += min(count, 5)

            if score > 0:
                positions = [lowered.find(t) for t in terms if lowered.find(t) >= 0]
                if positions:
                    pos = min(positions)
                    snippet = content[max(0, pos - 200):pos + 500].strip()
                else:
                    snippet = content[:700].strip()

                results.append({
                    "title": title,
                    "source_path": rel_path,
                    "content_snippet": snippet,
                    "relevance_score": score,
                })

    results.sort(key=lambda x: -x["relevance_score"])
    return results[:limit]


@kb_router.get("/retrieve")
async def kb_retrieve(
    query: str = Query(..., description="检索关键词"),
    limit: int = Query(5, ge=1, le=20, description="返回条数"),
    profile_id: str = Query("general", description="画像 id，默认通用企业营销 general"),
):
    """跨系统联动接口：按画像检索知识卡，优先向量、回退关键词。"""
    docs_dir = str(resolve_docs_dir(profile_id))
    db_dir = str(resolve_chroma_dir(profile_id))
    entries = []

    try:
        if active_db_dir(profile_id).exists():
            embeddings = HashEmbeddings()
            vectorstore = Chroma(persist_directory=str(active_db_dir(profile_id)), embedding_function=embeddings)
            retriever_inst = vectorstore.as_retriever(search_kwargs={"k": min(limit, 5)})
            docs = retriever_inst.invoke(query)
            seen_sources = set()
            for doc in docs:
                source = doc.metadata.get("source", "")
                if (not source or not Path(source).is_file()
                        or not Path(source).resolve().is_relative_to(Path(docs_dir).resolve())):
                    continue
                if source in seen_sources:
                    continue
                seen_sources.add(source)
                rel_path = os.path.relpath(source, docs_dir).replace("\\", "/") if source else ""
                title = os.path.splitext(os.path.basename(source))[0] if source else "未知"
                entries.append({
                    "title": title,
                    "source_path": rel_path,
                    "content_snippet": doc.page_content[:800],
                    "relevance_score": 10,
                    "method": "vector",
                })
    except Exception:
        pass

    seen_paths = {e["source_path"] for e in entries}
    for item in _local_keyword_search(query, limit=limit, docs_dir=docs_dir):
        if item["source_path"] not in seen_paths:
            item["method"] = "keyword"
            entries.append(item)
            seen_paths.add(item["source_path"])

    return {"query": query, "results": entries[:limit], "count": len(entries[:limit])}


def resolve_knowledge_file(value: str | None, *, root: str, restore: bool = True) -> Path | None:
    """Resolve only metadata-owned uploads; indexes stay on their local path."""
    if not value:
        return None
    controlled_root = Path(root).resolve()
    candidate = Path(value).resolve(strict=False)
    if not candidate.is_relative_to(controlled_root) or candidate == controlled_root:
        raise HTTPException(status_code=403, detail="知识文件路径超出受控目录")
    if not candidate.exists() and restore and archived_path_resolver is not None:
        try:
            restored = Path(archived_path_resolver(candidate)).resolve(strict=False)
        except AssetError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
        if restored != candidate:
            raise HTTPException(status_code=403, detail="知识文件恢复路径不一致")
    return candidate



@kb_router.get("/files/{file_id}/original")
async def kb_original(file_id: str):
    """Authenticated original source download, retaining file/source identity."""
    file_info = load_metadata()["files"].get(file_id)
    if file_info is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    original = resolve_knowledge_file(file_info.get("raw_path"), root=RAW_DIR)
    if original is None or not original.is_file():
        raise HTTPException(status_code=404, detail="原始文件不存在")
    return FileResponse(original, filename=original.name,
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


archived_path_resolver: Callable[[Path], Path] | None = None
