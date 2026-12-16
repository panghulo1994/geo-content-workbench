from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path, PureWindowsPath
import re
from typing import Any
from uuid import uuid4

from tax_agents.filesystem_paths import _filesystem_path

from tax_agents.platform_plan import (
    MAX_SLIDE_COUNT,
    build_platform_plan,
    delivery_contract_from_plan,
)


STATIC_COVER_PLATFORMS = frozenset(
    {
        "wechat",
        "toutiao_long",
        "toutiao_micro",
        "douyin",
        "xiaohongshu",
        "baijiahao",
    }
)
VIDEO_PLATFORMS = frozenset({"douyin", "kuaishou", "channels"})
# 每镜最多两次尝试（attempt 只允许 1/2），所以调用日志上限是镜数的两倍。
AI_CALL_LOG_MAX_ITEMS = MAX_SLIDE_COUNT * 2
AI_CALL_LOG_MAX_DURATION_MS = 600_000
AI_CALL_LOG_MAX_TEXT_LENGTH = 128
AI_CALL_LOG_REQUIRED_FIELDS = frozenset(
    {
        "call_id",
        "slide_index",
        "attempt",
        "success",
        "provider",
        "model",
        "prompt_sha256",
        "output_sha256",
        "duration_ms",
        "failure_reason",
    }
)
# reused 是后加的可选字段：老回执没有它，缺省按 0（= 真实发生过一次调用）处理，
# 这样历史产物和既有测试夹具都不会因为字段集合变严而失效。
AI_CALL_LOG_OPTIONAL_FIELDS = frozenset(
    {"reused", "reused_from_call_id", "reused_prompt_sha256"}
)
IMAGE_TECHNICAL_PREFLIGHT_STATUSES = frozenset(
    {
        "passed",
        "partial_fallback",
        "rejected",
        "fallback_or_not_run",
        "not_run_empty_body",
        "not_run_by_design",
    }
)
IMAGE_SEMANTIC_REVIEW_STATUSES = frozenset(
    {
        "prompt_contract_only",
        "not_run_empty_body",
        "not_run_image_generator_unavailable",
        "not_run_by_design",
    }
)
IMAGE_QUALITY_RECEIPT_REQUIRED_FIELDS = frozenset(
    {
        "slide_index",
        "passed",
        "reason",
        "width",
        "height",
        "entropy",
        "luminance_stddev",
        "attempts",
    }
)
IMAGE_QUALITY_RECEIPT_OPTIONAL_FIELDS = frozenset({"initial_failure_reason"})


def build_delivery_contract(
    *, content_type: str, target_platforms: Sequence[str]
) -> dict[str, tuple[str, ...]]:
    if not isinstance(content_type, str) or not content_type.strip():
        raise ValueError("content_type 必须是非空字符串")
    if isinstance(target_platforms, (str, bytes)):
        raise ValueError("target_platforms 必须是平台数组")

    normalized_type = content_type.strip()
    if normalized_type == "full_workflow":
        return delivery_contract_from_plan(build_platform_plan(target_platforms))
    contract: dict[str, tuple[str, ...]] = {}
    for value in target_platforms:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("target_platforms 包含无效平台")
        platform = value.strip()
        required: list[str] = []
        if normalized_type != "topic_analysis" and platform in STATIC_COVER_PLATFORMS:
            required.append("cover")
        if normalized_type == "video" and platform in VIDEO_PLATFORMS:
            required.append("video")
        contract[platform] = tuple(required)
    return contract


def resolve_asset_path(relative_path: str, *, asset_root: Path) -> Path:
    if not isinstance(relative_path, str) or not relative_path.strip():
        raise ValueError("资产路径必须是非空字符串")
    root = Path(asset_root).resolve()
    candidate = (root / Path(relative_path.strip())).resolve()
    if not candidate.is_relative_to(root):
        raise ValueError("资产路径不在受控目录内")
    if not _filesystem_path(candidate).is_file():
        raise ValueError("资产文件不存在")
    return candidate


def validate_media_assets(
    contract: Mapping[str, Sequence[str]],
    assets: Sequence[Mapping[str, Any]],
    *,
    asset_root: Path,
    validate_ai_audit: bool = True,
) -> dict[str, Any]:
    """Verify bytes/dependencies; business callers also require generation audit.

    Authenticated read-only previews may omit current generation-audit rules for
    immutable historical receipts, without changing those receipts or approval.
    """
    indexed: dict[tuple[str, str], Mapping[str, Any]] = {}
    duplicate_keys: set[tuple[str, str]] = set()
    for asset in assets:
        platform = asset.get("platform")
        kind = asset.get("kind")
        if isinstance(platform, str) and isinstance(kind, str):
            key = (platform, kind)
            if key in indexed:
                duplicate_keys.add(key)
            else:
                indexed[key] = asset

    failures: list[dict[str, str]] = [
        {
            "platform": platform,
            "kind": kind,
            "code": "ASSET_DUPLICATE",
        }
        for platform, kind in sorted(duplicate_keys)
    ]
    for platform, required_kinds in contract.items():
        for kind in required_kinds:
            asset = indexed.get((platform, kind))
            if asset is None:
                failures.append(
                    {
                        "platform": platform,
                        "kind": kind,
                        "code": "ASSET_MISSING",
                    }
                )
                continue
            try:
                path = resolve_asset_path(
                    str(asset.get("relative_path") or ""), asset_root=asset_root
                )
            except ValueError:
                failures.append(
                    {
                        "platform": platform,
                        "kind": kind,
                        "code": "ASSET_UNREADABLE",
                    }
                )
                continue
            if _filesystem_path(path).stat().st_size <= 0:
                failures.append(
                    {
                        "platform": platform,
                        "kind": kind,
                        "code": "ASSET_EMPTY",
                    }
                )
                continue
            declared_bytes = asset.get("bytes")
            if isinstance(declared_bytes, int) and declared_bytes != _filesystem_path(path).stat().st_size:
                failures.append(
                    {
                        "platform": platform,
                        "kind": kind,
                        "code": "ASSET_SIZE_MISMATCH",
                    }
                )
                continue
            declared_hash = asset.get("sha256")
            if not isinstance(declared_hash, str) or len(declared_hash) != 64:
                failures.append(
                    {
                        "platform": platform,
                        "kind": kind,
                        "code": "ASSET_HASH_INVALID",
                    }
                )
                continue
            if _file_digest(path) != declared_hash:
                failures.append(
                    {
                        "platform": platform,
                        "kind": kind,
                        "code": "ASSET_HASH_MISMATCH",
                    }
                )
                continue
            if "outbound_media_files" in asset:
                try:
                    _verified_outbound_media(asset, asset=asset, asset_root=asset_root)
                except (ValueError, OSError):
                    failures.append({"platform": platform, "kind": kind,
                                     "code": "ASSET_DEPENDENCY_INVALID"})
                    continue
            if validate_ai_audit:
                try:
                    _validate_image_audit_contract(asset)
                except ValueError:
                    failures.append(
                        {
                            "platform": platform,
                            "kind": kind,
                            "code": "ASSET_AI_AUDIT_INVALID",
                        }
                    )

    return {"passed": not failures, "failures": failures}


def render_media_assets(
    *,
    task_id: str,
    task_title: str,
    content_type: str,
    target_platforms: Sequence[str],
    platform_versions: Mapping[str, Mapping[str, Any]],
    asset_root: Path,
    cover_renderer: Any,
    video_renderer: Any,
    revision_feedback: Mapping[str, Any] | None = None,
    delivery_contract: Mapping[str, Sequence[str]] | None = None,
    platform_titles: Mapping[str, str] | None = None,
    preflight_validator: Any | None = None,
) -> dict[str, Any]:
    if not isinstance(task_id, str) or not task_id.strip() or any(
        token in task_id for token in ("/", "\\", "..")
    ):
        raise ValueError("task_id 无效")
    if not isinstance(task_title, str) or not task_title.strip():
        raise ValueError("task_title 必须是非空字符串")
    if not callable(cover_renderer) or not callable(video_renderer):
        raise ValueError("封面和视频渲染器必须可调用")
    if revision_feedback is not None and not isinstance(revision_feedback, Mapping):
        raise ValueError("revision_feedback 必须是对象")
    if platform_titles is not None and not isinstance(platform_titles, Mapping):
        raise ValueError("platform_titles 必须是对象")
    if preflight_validator is not None and not callable(preflight_validator):
        raise ValueError("preflight_validator 必须可调用")

    root = Path(asset_root).resolve()
    generation_id = f"media-{uuid4().hex}"
    output_dir = root / "media" / task_id.strip() / generation_id
    if delivery_contract is None:
        contract = build_delivery_contract(
            content_type=content_type, target_platforms=target_platforms
        )
    else:
        contract = {
            str(platform): tuple(kinds)
            for platform, kinds in delivery_contract.items()
            if isinstance(platform, str)
            and isinstance(kinds, Sequence)
            and not isinstance(kinds, (str, bytes))
        }
        if list(contract) != list(target_platforms):
            raise ValueError("媒体交付契约与目标平台不一致")
    tasks_to_render: list[dict[str, Any]] = []
    for platform, kinds in contract.items():
        if not kinds:
            continue
        version = platform_versions.get(platform)
        if not isinstance(version, Mapping):
            raise ValueError(f"缺少平台文案：{platform}")
        title = _platform_text(version, ("title", "headline", "short_title"))
        body = _platform_text(
            version, ("body", "content", "copy", "script", "description")
        )
        if not title and platform == "toutiao_micro":
            # This platform may use a different topic_slot from the task title.
            # Its optional post title must never make the cover borrow another
            # platform's long-form topic. Prefer its own cover copy, then its
            # independently bound approved topic supplied by the executor.
            headline = version.get("cover_headline")
            if isinstance(headline, str):
                title = headline.strip()
            elif (
                isinstance(headline, Sequence)
                and not isinstance(headline, (str, bytes))
                and headline
                and all(isinstance(part, str) and part.strip() for part in headline)
            ):
                title = " ".join(part.strip() for part in headline)
            if not title and platform_titles is not None:
                title = _platform_text(platform_titles, (platform,))
            if not title:
                raise ValueError("微头条媒体缺少独立标题、有效封面文案或同槽已批准选题，禁止回退任务标题")
        if not title:
            title = task_title.strip()
        if not body:
            raise ValueError(f"平台文案缺少正文：{platform}")
        hook = _platform_text(version, ("hook", "opening_hook"))
        # 封面短句（大字报排版用）。渲染器会自己校验段数与字数，缺失即退回整句
        # 排版，所以这里只做「有就传」，不做格式判断。
        cover_headline = version.get("cover_headline")
        for kind in kinds:
            extension = "png" if kind == "cover" else "mp4"
            output_path = output_dir / kind / f"{platform}.{extension}"
            renderer = cover_renderer if kind == "cover" else video_renderer
            render_args = {
                "task_id": task_id.strip(),
                "platform": platform,
                "task_title": task_title.strip(),
                "title": title,
                "body": body,
                "output_path": output_path,
            }
            if kind == "video":
                if hook:
                    render_args["hook"] = hook
                dialogue_payload = version.get("dialogue")
                if isinstance(dialogue_payload, Mapping):
                    render_args["dialogue"] = deepcopy(dict(dialogue_payload))
            if kind == "cover" and cover_headline is not None:
                render_args["cover_headline"] = cover_headline
            if revision_feedback is not None:
                render_args["revision_feedback"] = dict(revision_feedback)
            tasks_to_render.append({
                "platform": platform,
                "kind": kind,
                "title": title,
                "output_path": output_path,
                "renderer": renderer,
                "render_args": render_args,
            })

    if preflight_validator is not None:
        # Validate the exact prepared requests for every slot before launching
        # any renderer: a later mismatched candidate must not cost an earlier
        # missing slot a paid generation. Keep one parameter-building path.
        for task_spec in tasks_to_render:
            action = (
                "media_render_cover" if task_spec["kind"] == "cover"
                else "media_render_video"
            )
            preflight_validator(
                action,
                **{key: value for key, value in task_spec["render_args"].items()
                   if key != "output_path"},
            )

    def _execute_render_task(task_spec: dict[str, Any]) -> dict[str, Any]:
        platform = task_spec["platform"]
        kind = task_spec["kind"]
        title = task_spec["title"]
        output_path = task_spec["output_path"]
        renderer = task_spec["renderer"]
        render_args = task_spec["render_args"]
        expected_dialogue = None
        if kind == "video" and platform == "douyin" and "dialogue" in render_args:
            from tax_agents.dialogue_contract import dialogue_digest
            # Freeze before dispatch: even an in-process renderer cannot redefine
            # approval by mutating the object it receives.
            expected_dialogue = dialogue_digest(render_args["dialogue"])
        result = renderer(**render_args)
        if not isinstance(result, Mapping):
            raise ValueError(f"{kind} 渲染器返回无效结果")
        path_value = result.get("path", output_path)
        path = Path(path_value).resolve()
        if not path.is_relative_to(root):
            raise ValueError("渲染结果不在受控目录内")
        if not _filesystem_path(path).is_file() or _filesystem_path(path).stat().st_size <= 0:
            raise ValueError(f"{kind} 渲染结果不存在或为空")
        source_identity = None
        if kind == "video" and isinstance(render_args.get("dialogue"), Mapping):
            # This condition comes from the control plane's prepared request,
            # not a worker's optional profile/schema fields. New renders cannot
            # omit the identity and downgrade themselves to historical legacy.
            from tax_agents.dialogue_engine_identity import validate_render_identity
            source_identity = validate_render_identity(result)
        asset = {
            "asset_id": _asset_id(task_id, platform, kind, path),
            "kind": kind,
            "platform": platform,
            "relative_path": str(path.relative_to(root)).replace("\\", "/"),
            "mime_type": "image/png" if kind == "cover" else "video/mp4",
            "bytes": _filesystem_path(path).stat().st_size,
            "sha256": _file_digest(path),
            "review_status": "pending_human",
            "title": title,
        }
        if source_identity is not None:
            asset["video_engine_identity"] = source_identity
        for field in (
            "width",
            "height",
            "duration_seconds",
            "format",
            "max_volume",
            "platform_contract_status",
            "video_engine_profile",
            "video_engine_sha256",
            "speech_backend",
            "source",
            "cover_source",
            "fallback_reason",
            "image_semantic_profile",
            "image_semantic_review_status",
            "image_quality_status",
            "image_technical_preflight_status",
        ):
            value = result.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                asset[field] = value
            elif field in {
                "format",
                "max_volume",
                "platform_contract_status",
                "video_engine_profile",
                "video_engine_sha256",
                "speech_backend",
                "source",
                "cover_source",
                "fallback_reason",
                "image_semantic_profile",
                "image_semantic_review_status",
                "image_quality_status",
                "image_technical_preflight_status",
            } and isinstance(value, str):
                asset[field] = value
        if isinstance(result.get("cover_headline_applied"), bool):
            asset["cover_headline_applied"] = result["cover_headline_applied"]
        if isinstance(result.get("cover_headline_rejection"), str):
            asset["cover_headline_rejection"] = result["cover_headline_rejection"]
        for field in (
            "slide_sources",
            "cover_headline",
            "visual_brief_scene_types",
            "image_prompt_sha256s",
        ):
            value = result.get(field)
            if value is not None:
                asset[field] = _bounded_string_list(value, field_name=field)
        fallback_reasons = result.get("fallback_reasons")
        if fallback_reasons is not None:
            asset["fallback_reasons"] = _bounded_fallback_reasons(
                fallback_reasons
            )
        quality_receipts = result.get("image_quality_receipts")
        if quality_receipts is not None:
            asset["image_quality_receipts"] = _bounded_quality_receipts(
                quality_receipts
            )
        ai_call_logs = result.get("ai_call_logs")
        if ai_call_logs is not None:
            asset["ai_call_logs"] = _bounded_ai_call_logs(ai_call_logs)
        if "alignment_receipt" in result and isinstance(result["alignment_receipt"], Mapping):
            asset["alignment_receipt"] = dict(result["alignment_receipt"])
        if (kind == "video" and platform == "bilibili"
                and result.get("video_engine_profile") == "v2"
                and result.get("speech_backend") == "mimo_tts_aligned"):
            from tax_agents.narration_contract import narration_source_digest
            # Derive from the approved platform copy, never echo a worker digest.
            asset["expected_narration_digest"] = narration_source_digest(
                title=render_args["title"], body=render_args["body"], hook=render_args.get("hook", ""))
        if (kind == "video" and platform == "douyin"
                and ("dialogue" in render_args or result.get("video_engine_profile") == "dialogue")):
            # The cloud owns the approved text. A self-consistent pair of worker
            # digests cannot certify which dialogue was actually approved.
            receipt = result.get("alignment_receipt")
            if (expected_dialogue is None
                    or result.get("video_engine_profile") != "dialogue"
                    or result.get("speech_backend") != "mimo_tts_aligned"
                    or result.get("expected_dialogue_digest") != expected_dialogue
                    or not isinstance(receipt, Mapping)
                    or receipt.get("dialogue_digest") != expected_dialogue):
                raise ValueError("dialogue 对白审核身份缺失或与批准对白不符")
            asset["expected_dialogue_digest"] = expected_dialogue
        if "dialogue_turns" in result and isinstance(result["dialogue_turns"], list):
            asset["dialogue_turns"] = list(result["dialogue_turns"])
        if "outbound_media_files" in result:
            asset.update(_verified_outbound_media(result, asset=asset, asset_root=root))
        _validate_image_audit_contract(asset)
        return asset

    from concurrent.futures import ThreadPoolExecutor

    max_workers = min(max(len(tasks_to_render), 1), 4)
    assets: list[dict[str, Any]] = []
    if len(tasks_to_render) <= 1:
        for task_spec in tasks_to_render:
            assets.append(_execute_render_task(task_spec))
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(_execute_render_task, spec) for spec in tasks_to_render]
            for f in futures:
                assets.append(f.result())
    return {
        "status": "ready_for_human_review",
        "generation_id": generation_id,
        "delivery_contract": {
            platform: list(kinds) for platform, kinds in contract.items()
        },
        "assets": assets,
        **(
            {"revision_feedback": dict(revision_feedback)}
            if revision_feedback is not None
            else {}
        ),
    }


def _platform_text(version: Mapping[str, Any], fields: Sequence[str]) -> str:
    for field in fields:
        value = version.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _file_digest(path: Path) -> str:
    digest = sha256()
    with _filesystem_path(path).open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_OUTBOUND_REFERENCE_FIELDS = frozenset({
    "preview", "preview_path", "preview_paths", "audio", "audio_path", "audio_paths",
    "tts", "subtitle", "subtitles", "subtitle_path", "subtitle_paths",
})


def _verified_outbound_media(source: Mapping[str, Any], *, asset: Mapping[str, Any],
                             asset_root: Path) -> dict[str, Any]:
    # Keep imports on the outbound-only branch: legacy local assets retain their
    # existing contract and do not require a transfer store or device service.
    from tax_agents.outbound_assets import (
        DEFAULT_MAX_FILE_BYTES, _digest, _no_links, _open_file, _spec, _within,
        safe_relative_path,
    )
    root = Path(asset_root).absolute()
    _no_links(root)
    root = root.resolve(strict=True)
    raw = source["outbound_media_files"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 256:
        raise ValueError("outbound_media_files 必须是受限清单")
    files, paths, total = [], {}, 0
    for item in raw:
        if not isinstance(item, Mapping) or set(item) != {"relative_path", "sha256", "bytes", "asset_id"}:
            raise ValueError("outbound_media_files 字段无效")
        relative = safe_relative_path(item["relative_path"])
        if relative in paths:
            raise ValueError("outbound_media_files 路径重复")
        if not isinstance(item["asset_id"], str) or re.fullmatch(r"asset_[0-9a-f]{32}", item["asset_id"]) is None:
            raise ValueError("outbound_media_files 资产 ID 无效")
        _spec(item["sha256"], item["bytes"], DEFAULT_MAX_FILE_BYTES)
        total += item["bytes"]
        if total > 8 * 1024**3:
            raise ValueError("outbound_media_files 总大小超限")
        path = _within(root, root / relative)
        with _open_file(root, path) as stream:
            if _digest(stream, maximum=DEFAULT_MAX_FILE_BYTES) != (item["sha256"], item["bytes"]):
                raise ValueError("outbound_media_files 文件内容不符")
        paths[relative] = path
        files.append(dict(item))
    main = next((item for item in files if item["relative_path"] == asset.get("relative_path")), None)
    if main is None or (main["sha256"], main["bytes"]) != (asset.get("sha256"), asset.get("bytes")):
        raise ValueError("outbound_media_files 缺少匹配的主文件")

    def reference(value: Any, *, key: str, depth: int = 0) -> Any:
        if depth > 32:
            raise ValueError("媒体依赖引用嵌套过深")
        if isinstance(value, Path):
            value = str(value)
        path_field = key in {"path", "preview", "audio", "subtitle", "subtitles"} or key.endswith(("_path", "_paths"))
        if isinstance(value, str) and value and (
                path_field or Path(value).is_absolute() or PureWindowsPath(value).is_absolute()):
            candidate = Path(value)
            if not candidate.is_absolute():
                candidate = root / safe_relative_path(value)
            candidate = _within(root, candidate)
            if candidate.relative_to(root).as_posix() not in paths:
                raise ValueError("媒体依赖引用未列入清单")
            return str(candidate)
        if isinstance(value, Mapping):
            if any(not isinstance(name, str) for name in value):
                raise ValueError("媒体依赖引用键必须是字符串")
            return {name: reference(child, key=name, depth=depth + 1) for name, child in value.items()}
        if isinstance(value, list):
            return [reference(child, key=key, depth=depth + 1) for child in value]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        raise ValueError("媒体依赖引用必须为 JSON")

    refs = {field: reference(source[field], key=field) for field in _OUTBOUND_REFERENCE_FIELDS if field in source}
    if len(json.dumps(refs, ensure_ascii=False, allow_nan=False).encode("utf-8")) > 65536:
        raise ValueError("媒体依赖引用大小超限")
    return {"outbound_media_files": files, **refs}


def _bounded_string_list(value: Any, *, field_name: str) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"{field_name} 必须是字符串数组")
    items = list(value)
    if len(items) > MAX_SLIDE_COUNT:
        raise ValueError(f"{field_name} 超过最大分镜数量")
    normalized: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip() or len(item) > 128:
            raise ValueError(f"{field_name} 包含无效值")
        normalized.append(item.strip())
    return normalized


def _bounded_fallback_reasons(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping) or len(value) > MAX_SLIDE_COUNT:
        raise ValueError("fallback_reasons 必须是受限对象")
    normalized: dict[str, str] = {}
    for key, reason in value.items():
        key_text = str(key)
        if not key_text.isdecimal() or not isinstance(reason, str):
            raise ValueError("fallback_reasons 包含无效值")
        reason_text = reason.strip()
        if not reason_text or len(reason_text) > 64:
            raise ValueError("fallback_reasons 包含无效值")
        normalized[key_text] = reason_text
    return normalized


def _bounded_quality_receipts(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError("image_quality_receipts 必须是数组")
    items = list(value)
    if len(items) > MAX_SLIDE_COUNT:
        raise ValueError("image_quality_receipts 超过最大分镜数量")
    receipts: list[dict[str, Any]] = []
    slide_indexes: set[int] = set()
    for item in items:
        if not isinstance(item, Mapping):
            raise ValueError("image_quality_receipts 包含无效回执")
        fields = set(item)
        if (
            not IMAGE_QUALITY_RECEIPT_REQUIRED_FIELDS.issubset(fields)
            or not fields.issubset(
                IMAGE_QUALITY_RECEIPT_REQUIRED_FIELDS
                | IMAGE_QUALITY_RECEIPT_OPTIONAL_FIELDS
            )
        ):
            raise ValueError("image_quality_receipts 包含无效字段")

        slide_index = item.get("slide_index")
        passed = item.get("passed")
        width = item.get("width")
        height = item.get("height")
        entropy = item.get("entropy")
        luminance_stddev = item.get("luminance_stddev")
        attempts = item.get("attempts")
        if (
            isinstance(slide_index, bool)
            or not isinstance(slide_index, int)
            or not 0 <= slide_index < MAX_SLIDE_COUNT
        ):
            raise ValueError("image_quality_receipts.slide_index 无效")
        if slide_index in slide_indexes:
            raise ValueError("image_quality_receipts.slide_index 重复")
        if not isinstance(passed, bool):
            raise ValueError("image_quality_receipts.passed 必须是布尔值")
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 64:
            raise ValueError("image_quality_receipts.reason 无效")
        reason = reason.strip()
        if passed != (reason == "passed"):
            raise ValueError("image_quality_receipts passed/reason 不一致")
        for field_name, dimension in (("width", width), ("height", height)):
            if (
                isinstance(dimension, bool)
                or not isinstance(dimension, int)
                or not 0 <= dimension <= 16_384
            ):
                raise ValueError(f"image_quality_receipts.{field_name} 无效")
        if passed and (width == 0 or height == 0):
            raise ValueError("image_quality_receipts passed 回执必须包含有效尺寸")
        for field_name, measurement, maximum in (
            ("entropy", entropy, 8.0),
            ("luminance_stddev", luminance_stddev, 255.0),
        ):
            if (
                isinstance(measurement, bool)
                or not isinstance(measurement, (int, float))
                or not math.isfinite(float(measurement))
                or not 0.0 <= float(measurement) <= maximum
            ):
                raise ValueError(f"image_quality_receipts.{field_name} 无效")
        if (
            isinstance(attempts, bool)
            or not isinstance(attempts, int)
            or attempts not in {1, 2}
        ):
            raise ValueError("image_quality_receipts.attempts 无效")
        initial_failure_reason = item.get("initial_failure_reason")
        if initial_failure_reason is not None:
            if (
                not isinstance(initial_failure_reason, str)
                or not initial_failure_reason.strip()
                or len(initial_failure_reason.strip()) > 64
                or attempts != 2
            ):
                raise ValueError(
                    "image_quality_receipts.initial_failure_reason 无效"
                )
            initial_failure_reason = initial_failure_reason.strip()
        elif attempts == 2:
            raise ValueError(
                "image_quality_receipts attempt=2 缺少 initial_failure_reason"
            )

        normalized = {
            "slide_index": slide_index,
            "passed": passed,
            "reason": reason,
            "width": width,
            "height": height,
            "entropy": float(entropy),
            "luminance_stddev": float(luminance_stddev),
            "attempts": attempts,
        }
        if initial_failure_reason is not None:
            normalized["initial_failure_reason"] = initial_failure_reason
        receipts.append(normalized)
        slide_indexes.add(slide_index)
    return receipts


def _bounded_ai_call_logs(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError("ai_call_logs 必须是数组")
    items = list(value)
    if len(items) > AI_CALL_LOG_MAX_ITEMS:
        raise ValueError("ai_call_logs 超过最大调用数量")

    logs: list[dict[str, Any]] = []
    call_ids: set[str] = set()
    attempts: set[tuple[int, int]] = set()
    for item in items:
        keys = set(item) if isinstance(item, Mapping) else set()
        if (
            not isinstance(item, Mapping)
            or not AI_CALL_LOG_REQUIRED_FIELDS <= keys
            or keys - AI_CALL_LOG_REQUIRED_FIELDS - AI_CALL_LOG_OPTIONAL_FIELDS
        ):
            raise ValueError("ai_call_logs 包含无效回执")
        call_id = _bounded_ai_log_text(item.get("call_id"), field_name="call_id")
        provider = _bounded_ai_log_text(item.get("provider"), field_name="provider")
        model = _bounded_ai_log_text(item.get("model"), field_name="model")
        slide_index = item.get("slide_index")
        attempt = item.get("attempt")
        duration_ms = item.get("duration_ms")
        if (
            isinstance(slide_index, bool)
            or not isinstance(slide_index, int)
            or not 0 <= slide_index < MAX_SLIDE_COUNT
        ):
            raise ValueError("ai_call_logs.slide_index 无效")
        if (
            isinstance(attempt, bool)
            or not isinstance(attempt, int)
            or attempt not in {1, 2}
        ):
            raise ValueError("ai_call_logs.attempt 无效")
        if (
            isinstance(duration_ms, bool)
            or not isinstance(duration_ms, int)
            or not 0 <= duration_ms <= AI_CALL_LOG_MAX_DURATION_MS
        ):
            raise ValueError("ai_call_logs.duration_ms 无效")

        reused = item.get("reused", 0)
        if isinstance(reused, bool) or not isinstance(reused, int) or reused not in {0, 1}:
            raise ValueError("ai_call_logs.reused 无效")

        raw_success = item.get("success")
        if (
            isinstance(raw_success, int)
            and not isinstance(raw_success, bool)
            and raw_success in {0, 1}
        ):
            success = raw_success
        else:
            raise ValueError("ai_call_logs.success 必须是 0 或 1")

        prompt_sha256 = _normalized_sha256(
            item.get("prompt_sha256"), field_name="prompt_sha256"
        )
        output_sha256 = _normalized_sha256(
            item.get("output_sha256"),
            field_name="output_sha256",
            allow_empty=not bool(success),
        )
        failure_reason = _bounded_ai_log_text(
            item.get("failure_reason"),
            field_name="failure_reason",
            allow_empty=bool(success),
        )
        if success and failure_reason:
            raise ValueError("成功 ai_call_logs 不得包含 failure_reason")
        if reused and not success:
            raise ValueError("复用 ai_call_logs 必须是成功产物")
        if reused and duration_ms:
            raise ValueError("复用 ai_call_logs 不得声称调用耗时")
        if not success and not failure_reason:
            raise ValueError("失败 ai_call_logs 必须包含 failure_reason")
        reused_from_call_id = _bounded_ai_log_text(
            item.get("reused_from_call_id") or "",
            field_name="reused_from_call_id",
            allow_empty=True,
        )
        reused_prompt_sha256 = _normalized_sha256(
            item.get("reused_prompt_sha256") or "",
            field_name="reused_prompt_sha256",
            allow_empty=True,
        )
        if reused:
            # 复用必须回到原调用（原 call_id + 原 prompt 摘要），否则回执等于凭空宣称
            # 一次从未发生的付费生成——这正是 2026-10-12 验收抓到的伪造路径。
            if not reused_from_call_id:
                raise ValueError("复用 ai_call_logs 必须记录原 call_id")
            if not reused_prompt_sha256:
                raise ValueError("复用 ai_call_logs 必须记录原 prompt 摘要")
            if reused_prompt_sha256 != prompt_sha256:
                raise ValueError("复用 ai_call_logs 的 prompt 摘要必须是原 prompt")
        elif reused_from_call_id or reused_prompt_sha256:
            raise ValueError("非复用 ai_call_logs 不得携带复用溯源字段")
        if call_id in call_ids:
            raise ValueError("ai_call_logs.call_id 重复")
        attempt_key = (slide_index, attempt)
        if attempt_key in attempts:
            raise ValueError("ai_call_logs 分镜 attempt 重复")
        call_ids.add(call_id)
        attempts.add(attempt_key)
        log = {
            "call_id": call_id,
            "slide_index": slide_index,
            "attempt": attempt,
            "success": success,
            "provider": provider,
            "model": model,
            "prompt_sha256": prompt_sha256,
            "output_sha256": output_sha256,
            "duration_ms": duration_ms,
            "failure_reason": failure_reason,
            "reused": reused,
        }
        if reused:
            # 只在复用记录上带溯源字段：非复用记录保持老形状，云资产载荷不为空字段付字节
            log["reused_from_call_id"] = reused_from_call_id
            log["reused_prompt_sha256"] = reused_prompt_sha256
        logs.append(log)
    return logs


def _bounded_ai_log_text(
    value: Any,
    *,
    field_name: str,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"ai_call_logs.{field_name} 必须是字符串")
    normalized = value.strip()
    if (not normalized and not allow_empty) or len(normalized) > AI_CALL_LOG_MAX_TEXT_LENGTH:
        raise ValueError(f"ai_call_logs.{field_name} 无效")
    return normalized


def _normalized_sha256(
    value: Any,
    *,
    field_name: str,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} 必须是字符串")
    normalized = value.strip().lower()
    if allow_empty and not normalized:
        return ""
    if len(normalized) != 64 or any(
        character not in "0123456789abcdef" for character in normalized
    ):
        raise ValueError(f"{field_name} 必须是 64 位十六进制 SHA-256")
    return normalized


def _validate_image_audit_contract(asset: Mapping[str, Any]) -> None:
    audit_fields = {
        "source",
        "ai_call_logs",
        "image_technical_preflight_status",
    }
    semantic_profile = asset.get("image_semantic_profile")
    if semantic_profile not in {"visual_brief_v1", "xiaohei_v1"} and not any(
        field in asset for field in audit_fields
    ):
        return

    required = {
        "source",
        "slide_sources",
        "image_prompt_sha256s",
        "ai_call_logs",
        "image_quality_status",
        "image_technical_preflight_status",
    }
    if semantic_profile in {"visual_brief_v1", "xiaohei_v1"}:
        required.update(
            {
                "fallback_reasons",
                "image_semantic_review_status",
                "image_quality_receipts",
            }
        )
    missing = sorted(field for field in required if field not in asset)
    if missing:
        raise ValueError(f"AI 审计回执缺少字段：{', '.join(missing)}")

    source = asset.get("source")
    if source not in {"ai", "hero_ai", "mixed", "stock"}:
        raise ValueError("source 必须是 ai、hero_ai、mixed 或 stock")
    slide_sources = _bounded_string_list(
        asset.get("slide_sources"), field_name="slide_sources"
    )
    # stock_by_design 是"按配置不给这一镜生图"，与 stock_fallback（生图失败
    # 后降级）必须能分辨：前者不该有提示词、质检回执和调用日志。
    if not slide_sources or any(
        item not in {"ai", "stock_fallback", "stock_by_design"}
        for item in slide_sources
    ):
        raise ValueError("slide_sources 包含无效来源")
    prompt_hashes = _bounded_string_list(
        asset.get("image_prompt_sha256s"), field_name="image_prompt_sha256s"
    )
    prompt_hashes = [
        _normalized_sha256(value, field_name="image_prompt_sha256s")
        for value in prompt_hashes
    ]
    if asset.get("image_quality_status") != "pending_human":
        raise ValueError("image_quality_status 必须是 pending_human")
    technical_status = asset.get("image_technical_preflight_status")
    if technical_status not in IMAGE_TECHNICAL_PREFLIGHT_STATUSES:
        raise ValueError("image_technical_preflight_status 无效")
    semantic_status = asset.get("image_semantic_review_status")
    if semantic_profile in {"visual_brief_v1", "xiaohei_v1"} and (
        semantic_status not in IMAGE_SEMANTIC_REVIEW_STATUSES
    ):
        raise ValueError("image_semantic_review_status 无效")
    quality_receipts = (
        _bounded_quality_receipts(asset.get("image_quality_receipts"))
        if semantic_profile in {"visual_brief_v1", "xiaohei_v1"}
        else []
    )

    has_ai = "ai" in slide_sources
    has_stock = "stock_fallback" in slide_sources
    has_by_design = "stock_by_design" in slide_sources
    # 参与生图的镜位 = 全部镜位减去按设计跳过的；提示词、质检回执和调用日志
    # 都只应覆盖这些镜位，而它们在 slide_sources 里是前缀。
    attempted_count = len(slide_sources) - slide_sources.count("stock_by_design")
    if has_by_design and any(
        item == "stock_by_design" for item in slide_sources[:attempted_count]
    ):
        raise ValueError("stock_by_design 分镜必须排在参与生图的分镜之后")
    if source == "ai" and (not has_ai or has_stock or has_by_design):
        raise ValueError("source=ai 要求所有 slide_sources 均为 ai")
    if source == "hero_ai" and (
        slide_sources[:1] != ["ai"]
        or has_stock
        or "ai" in slide_sources[1:]
        or not has_by_design
    ):
        raise ValueError(
            "source=hero_ai 要求首镜为 ai、其余均为 stock_by_design"
        )
    if source == "mixed" and not (has_ai and has_stock):
        raise ValueError("source=mixed 要求同时包含 ai 与 stock_fallback")
    if source == "stock" and (has_ai or not (has_stock or has_by_design)):
        raise ValueError("source=stock 要求没有任何 ai 分镜")

    expected_technical_statuses = {
        "ai": {"passed"},
        "hero_ai": {"passed"},
        "mixed": {"partial_fallback"},
        "stock": {
            "rejected",
            "fallback_or_not_run",
            "not_run_empty_body",
            "not_run_by_design",
        },
    }
    if technical_status not in expected_technical_statuses[source]:
        raise ValueError("image_technical_preflight_status 与 source 不一致")

    logs = _bounded_ai_call_logs(asset.get("ai_call_logs"))
    if (has_ai or logs) and len(prompt_hashes) != attempted_count:
        raise ValueError("image_prompt_sha256s 与 slide_sources 数量不一致")
    logs_by_slide: dict[int, list[dict[str, Any]]] = {}
    for log in logs:
        slide_index = log["slide_index"]
        if slide_index >= len(slide_sources):
            raise ValueError("ai_call_logs.slide_index 超出分镜范围")
        if slide_index >= len(prompt_hashes) or (
            log["prompt_sha256"] != prompt_hashes[slide_index]
        ):
            raise ValueError("ai_call_logs.prompt_sha256 与分镜提示词不一致")
        logs_by_slide.setdefault(slide_index, []).append(log)

    if semantic_profile in {"visual_brief_v1", "xiaohei_v1"}:
        if semantic_status == "prompt_contract_only":
            if len(prompt_hashes) != attempted_count:
                raise ValueError(
                    "image_semantic_review_status=prompt_contract_only "
                    "要求每个分镜都有提示词"
                )
            if len(quality_receipts) != attempted_count:
                raise ValueError("image_quality_receipts 数量与分镜数量不一致")
        elif semantic_status == "not_run_by_design":
            if (
                source != "stock"
                or technical_status != "not_run_by_design"
                or has_ai
                or has_stock
                or slide_sources.count("stock_by_design") != len(slide_sources)
                or prompt_hashes
                or logs
                or quality_receipts
                or _bounded_fallback_reasons(asset.get("fallback_reasons"))
            ):
                raise ValueError(
                    "image_semantic_review_status 与来源/技术回执不一致"
                )
        else:
            expected_technical_status = {
                "not_run_empty_body": "not_run_empty_body",
                "not_run_image_generator_unavailable": "fallback_or_not_run",
            }[semantic_status]
            expected_fallback_reason = {
                "not_run_empty_body": "empty_body",
                "not_run_image_generator_unavailable": (
                    "image_generator_unavailable"
                ),
            }[semantic_status]
            fallback_reasons = _bounded_fallback_reasons(
                asset.get("fallback_reasons")
            )
            expected_fallbacks = {
                str(index): expected_fallback_reason
                for index in range(len(slide_sources))
            }
            if (
                source != "stock"
                or technical_status != expected_technical_status
                or prompt_hashes
                or logs
                or quality_receipts
                or fallback_reasons != expected_fallbacks
            ):
                raise ValueError(
                    "image_semantic_review_status 与来源/技术回执不一致"
                )

        receipts_by_slide = {
            receipt["slide_index"]: receipt for receipt in quality_receipts
        }
        if any(index >= len(slide_sources) for index in receipts_by_slide):
            raise ValueError(
                "image_quality_receipts.slide_index 超出分镜范围"
            )
        if semantic_status == "prompt_contract_only" and set(receipts_by_slide) != set(
            range(attempted_count)
        ):
            raise ValueError("image_quality_receipts 数量与分镜数量不一致")
        for slide_index, slide_source in enumerate(slide_sources):
            receipt = receipts_by_slide.get(slide_index)
            if receipt is None:
                continue
            if slide_source == "ai" and (
                receipt["passed"] is not True or receipt["reason"] != "passed"
            ):
                raise ValueError("AI 分镜质量回执必须 passed=true/reason=passed")
            if slide_source == "stock_fallback" and receipt["passed"] is not False:
                raise ValueError("stock_fallback 分镜质量回执必须 passed=false")
            if slide_source == "stock_by_design":
                raise ValueError("stock_by_design 分镜不得有质量回执")
        if technical_status == "passed" and any(
            receipt["passed"] is not True for receipt in quality_receipts
        ):
            raise ValueError("技术 passed 不得包含失败质量回执")

    for slide_index, slide_source in enumerate(slide_sources):
        slide_logs = logs_by_slide.get(slide_index, [])
        successful_logs = [log for log in slide_logs if log["success"] == 1]
        if slide_source == "stock_by_design" and slide_logs:
            raise ValueError("stock_by_design 分镜不得有调用日志")
        if slide_source == "ai":
            if not successful_logs:
                raise ValueError("AI 分镜缺少 success=1 调用日志")
            final_log = max(slide_logs, key=lambda log: log["attempt"])
            if final_log["success"] != 1:
                raise ValueError("AI 分镜最终调用日志必须 success=1")


def _asset_id(task_id: str, platform: str, kind: str, path: Path) -> str:
    payload = ":".join((task_id, platform, kind, str(path)))
    return f"asset-{sha256(payload.encode('utf-8')).hexdigest()[:24]}"


__all__ = [
    "STATIC_COVER_PLATFORMS",
    "VIDEO_PLATFORMS",
    "build_delivery_contract",
    "render_media_assets",
    "resolve_asset_path",
    "validate_media_assets",
]
