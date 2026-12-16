"""把安全填充的原始状态投影为前端可直接渲染的平台卡片。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from tax_agents.platform_content_contract import platform_fill_payload_hash
from tax_agents.platform_registry import to_script_code


PLATFORM_STATUSES = (
    "pending",
    "filling",
    "filled",
    "unverified",
    "unknown",
    "failed",
    "skipped",
)

_STATUS_LABELS = {
    "pending": "待填充",
    "filling": "填充中",
    "filled": "已填充并核对",
    "unverified": "已填充待核验",
    "unknown": "草稿状态无法确认",
    "failed": "填充失败",
    "skipped": "已跳过",
}

_UNKNOWN_CODES = frozenset(
    {
        "VERIFY_UNKNOWN",
        "PROBE_UNAVAILABLE",
        "RECOVERY_NOT_CONFIRMED",
        "FILL_IN_DOUBT",
    }
)
_ENVIRONMENT_CODES = frozenset(
    {
        "PREFLIGHT_BLOCKED",
        "PREFLIGHT_UNAVAILABLE",
        "PROBE_UNAVAILABLE",
        "PAGE_NOT_READY",
        "BROWSER_UNAVAILABLE",
        "FILL_ENVIRONMENT_BLOCKED",
    }
)
_FAILURE_MESSAGES = {
    "PREFLIGHT_BLOCKED": "草稿页预检没有通过，请检查页面和登录状态",
    "PREFLIGHT_UNAVAILABLE": "暂时无法读取草稿页预检结果",
    "PROBE_UNAVAILABLE": "暂时无法读取草稿页状态，请人工核对",
    "PAGE_NOT_READY": "草稿页尚未准备好",
    "TARGET_NOT_EMPTY": "草稿页已有内容，请确认后再处理",
    "TARGET_CHANGED": "草稿页内容已变化，请重新核对",
    "RECOVERY_NOT_CONFIRMED": "上次操作被中断，无法确认是否已经写入",
    "FILL_IN_DOUBT": "填充结果不确定，请先人工核对草稿页",
    "VERIFY_UNKNOWN": "草稿页状态无法确认，请人工核对",
    "PLATFORM_CONTENT_CONTRACT_INVALID": "该平台文案不符合当前内容契约",
    "UNCLASSIFIED_FAILURE": "平台填充失败，请检查页面后再处理",
}
_OPERATION_STATUSES = frozenset(
    {"prepared", "executing", "applied", "reconciled", "blocked"}
)
_HUMAN_VERIFICATION_MODES = frozenset(
    {"human_editor_confirmation", "human_confirmation"}
)
_HUMAN_VERIFICATION_STATUSES = frozenset(
    {"human_editor_confirmed", "human_confirmed"}
)
_EDITOR_VERIFICATION_MODES = frozenset(
    {
        "editor_content",
        "editor_readback",
        "persisted_reconciliation_probe",
    }
)
_EDITOR_VERIFICATION_STATUSES = frozenset(
    {"editor_content_confirmed", "verified"}
)
_SAFE_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SAFE_STEP = re.compile(r"^[A-Z][A-Z0-9_:-]{0,63}$")
_SENSITIVE_TOKENS = ("TOKEN", "COOKIE", "SECRET", "PASSWORD", "BEARER", "AUTH")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _normalize_targets(value: Sequence[str], *, field: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"{field} 必须是字符串数组")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        platform = _text(item)
        if not platform:
            raise ValueError(f"{field} 每一项都必须是非空字符串")
        if platform in seen:
            raise ValueError(f"{field} 不得重复：{platform}")
        seen.add(platform)
        normalized.append(platform)
    return tuple(normalized)


def _platform_slice(container: Any, platform: str) -> Mapping[str, Any]:
    results = _mapping(_mapping(container).get("platform_results"))
    return _mapping(results.get(platform))


def _artifact_is_current(
    artifact: Mapping[str, Any], approved_id: str, approved_hash: str
) -> bool:
    return bool(approved_id and approved_hash) and (
        _text(artifact.get("approved_artifact_id")) == approved_id
        and _text(artifact.get("approved_content_hash")) == approved_hash
    )


def _operation_platforms(operation: Mapping[str, Any]) -> tuple[str, ...]:
    """平台归属只认持久化字段 request_metadata，拒绝旧的 request 推断。"""

    metadata = _mapping(operation.get("request_metadata"))
    platforms: list[str] = []
    platform = _text(metadata.get("platform"))
    if platform:
        platforms.append(platform)
    target_platforms = metadata.get("target_platforms")
    if isinstance(target_platforms, Sequence) and not isinstance(
        target_platforms, (str, bytes)
    ):
        for item in target_platforms:
            item_text = _text(item)
            if item_text and item_text not in platforms:
                platforms.append(item_text)
    return tuple(platforms)


def _operation_evidence(operation: Mapping[str, Any]) -> Mapping[str, Any]:
    status = _text(operation.get("status"))
    if status == "reconciled" and isinstance(operation.get("probe"), Mapping):
        return _mapping(operation.get("probe"))
    if status == "applied" and isinstance(operation.get("receipt"), Mapping):
        return _mapping(operation.get("receipt"))
    if isinstance(operation.get("probe"), Mapping):
        return _mapping(operation.get("probe"))
    return _mapping(operation.get("receipt"))


def _expected_payload_hash(
    approved_content: Mapping[str, Any], platform: str
) -> str:
    try:
        return platform_fill_payload_hash(approved_content, platform)
    except (TypeError, ValueError):
        return ""


_SCOPED_AUDIT_SCOPES = frozenset(
    {
        ("platform_copy_repair", "scoped_platform_repair"),
        ("media_repair", "scoped_media_repair"),
    }
)


def _preserved_platforms(approved_content: Mapping[str, Any]) -> frozenset[str]:
    """批准包内 grandfather 审计背书的保留平台。

    只有定向返修才会写这份审计：这些平台的文案（以及媒体返修下的媒体）
    由批准阶段逐项核对过，未发生变化，因此沿用上一版填充回执仍然成立。
    """
    audit = _mapping(approved_content.get("grandfather_audit"))
    if (audit.get("scope"), audit.get("source")) not in _SCOPED_AUDIT_SCOPES:
        return frozenset()
    raw = audit.get("preserve_platforms")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return frozenset()
    return frozenset(
        _text(platform) for platform in raw if _text(platform)
    )


def historical_preserved_card_package(
    *,
    stale_approved: Mapping[str, Any],
    rework_feedback: Mapping[str, Any],
) -> dict[str, Any] | None:
    """媒体返修期间的只读卡片投影。不恢复旧批准包的 active 状态。"""
    feedback = _mapping(rework_feedback.get("content"))
    if (
        feedback.get("scope") != "media_repair"
        or feedback.get("source") != "scoped_media_repair"
    ):
        return None
    approved_content = _mapping(stale_approved.get("content"))
    versions = approved_content.get("platform_versions")
    preserve = feedback.get("preserve_platforms")
    if not isinstance(versions, Mapping) or not versions:
        return None
    if isinstance(preserve, (str, bytes)) or not isinstance(preserve, Sequence):
        return None
    preserve_platforms = [_text(item) for item in preserve if _text(item)]
    if not preserve_platforms:
        return None
    repair = feedback.get("repair_platforms")
    repair_platforms = (
        [_text(item) for item in repair if _text(item)]
        if isinstance(repair, Sequence) and not isinstance(repair, (str, bytes))
        else []
    )
    projected = dict(approved_content)
    projected["grandfather_audit"] = {
        "scope": "media_repair",
        "source": "scoped_media_repair",
        "preserve_platforms": preserve_platforms,
        "repair_platforms": repair_platforms,
        "projection": "historical_preserved_fill",
    }
    return {
        "artifact_id": "",
        "content_hash": "",
        "status": "projection",
        "content": projected,
    }

def _historical_media_rework_target(
    approved_content: Mapping[str, Any], platform: str
) -> bool:
    audit = _mapping(approved_content.get("grandfather_audit"))
    if audit.get("projection") != "historical_preserved_fill":
        return False
    repair = audit.get("repair_platforms")
    if isinstance(repair, (str, bytes)) or not isinstance(repair, Sequence):
        return False
    return platform in {_text(item) for item in repair}



def _preserved_operation_binding(
    operation: Mapping[str, Any],
    approved_content: Mapping[str, Any],
    platform: str,
    *,
    preserved: bool,
) -> tuple[str, str] | None:
    """保留平台的有效批准绑定：沿用该平台实际执行时的批准包。

    保留平台的回执绑定的是上一版批准包，而当前批准包因定向返修换了
    artifact_id/content_hash。此时真正的等价条件是「该平台填充载荷摘要
    未变」（文案与媒体都没动）。载荷摘要一致时，回执自身记录的批准
    artifact/hash 就是本平台的有效批准绑定，卡片据此保持已填充状态，
    不回落待处理。
    """
    if not preserved:
        return None
    expected = _expected_payload_hash(approved_content, platform)
    metadata = _mapping(operation.get("request_metadata"))
    if not expected or _text(metadata.get("platform_fill_payload_hash")) != expected:
        return None
    approved_id = _text(operation.get("input_artifact_id"))
    approved_hash = _text(operation.get("input_content_hash"))
    if not approved_id or not approved_hash:
        return None
    return approved_id, approved_hash


def _platform_requires_cover(
    approved_content: Mapping[str, Any], platform: str
) -> bool:
    plan = _mapping(approved_content.get("platform_plan"))
    plan_spec = _mapping(_mapping(plan.get("platforms")).get(platform))
    plan_media_kinds = plan_spec.get("media_kinds")
    if (
        isinstance(plan_media_kinds, (str, bytes))
        or not isinstance(plan_media_kinds, Sequence)
        or "cover" not in {_text(kind) for kind in plan_media_kinds}
    ):
        return False
    media_assets = approved_content.get("media_assets")
    if isinstance(media_assets, (str, bytes)) or not isinstance(
        media_assets, Sequence
    ):
        return False
    return any(
        _text(_mapping(asset).get("platform")) == platform
        and _text(_mapping(asset).get("kind")) == "cover"
        for asset in media_assets
    )


def _cover_upload_proved(
    evidence: Mapping[str, Any], platform_slice: Mapping[str, Any]
) -> bool:
    editor_probe = _mapping(platform_slice.get("editor_probe"))
    if not editor_probe:
        editor_probe = _mapping(evidence.get("editor_probe"))
    media_status = _text(editor_probe.get("media_status")) or _text(
        platform_slice.get("media_status")
    )
    media_count = editor_probe.get("media_count", platform_slice.get("media_count"))
    if (
        media_status == "present"
        and isinstance(media_count, int)
        and not isinstance(media_count, bool)
        and media_count > 0
    ):
        return True
    cover = _mapping(_mapping(platform_slice.get("media")).get("cover"))
    if cover.get("upload_performed") is True or cover.get("success") is True:
        return True
    if _text(cover.get("status")) in {"uploaded", "success", "verified"}:
        return True
    verified = _mapping(platform_slice.get("media_verification")).get(
        "verified_kinds"
    )
    return (
        isinstance(verified, Sequence)
        and not isinstance(verified, (str, bytes))
        and "cover" in {_text(kind) for kind in verified}
    )


def is_human_confirmed_cover_gap(
    *,
    platform: str,
    approved_content: Mapping[str, Any],
    operation: Mapping[str, Any],
) -> bool:
    """文字人工确认不能代替封面回执。含封面平台据此给出仅补封面入口。"""
    if not _platform_requires_cover(approved_content, platform):
        return False
    if _text(operation.get("status")) not in {"reconciled", "applied"}:
        return False
    evidence = _operation_evidence(operation)
    platform_slice = _platform_slice(evidence, platform)
    if not _is_human_confirmation(evidence, platform_slice):
        return False
    return not _cover_upload_proved(evidence, platform_slice)


def is_cover_missing_retry_evidence(
    *,
    platform: str,
    approved_content: Mapping[str, Any],
    approved_content_hash: str,
    operation: Mapping[str, Any],
) -> bool:
    """只识别真实 partial 回执里的"正文一致、封面缺失"证据。

    判据本身与平台无关：批准包必须为该平台声明 cover 素材，回执必须是强绑定
    当前批准稿的 partial，且编辑器回读明确 text 一致、media 缺失、media_count=0。
    原来多了一条 `platform != "baijiahao"` 的硬门槛，于是公众号封面自动化失败后
    （回执形态与百家号逐字段一致）前端根本不给"仅重试封面"入口，任务只能死在
    fill_verify 的 `MEDIA_PROOF_MISSING` 上 —— 手工加封面也过不了，因为
    `_unverified_media_kinds` 要求回执里的 cover 是 `uploaded/success`。
    """

    if _text(operation.get("status")) != "applied":
        return False
    plan = _mapping(approved_content.get("platform_plan"))
    plan_platforms = _mapping(plan.get("platforms"))
    plan_spec = _mapping(plan_platforms.get(platform))
    plan_media_kinds = plan_spec.get("media_kinds")
    if (
        isinstance(plan_media_kinds, (str, bytes))
        or not isinstance(plan_media_kinds, Sequence)
        or "cover" not in {_text(kind) for kind in plan_media_kinds}
    ):
        return False
    media_assets = approved_content.get("media_assets")
    if isinstance(media_assets, (str, bytes)) or not isinstance(
        media_assets, Sequence
    ):
        return False
    if not any(
        _text(_mapping(asset).get("platform")) == platform
        and _text(_mapping(asset).get("kind")) == "cover"
        for asset in media_assets
    ):
        return False

    evidence = _operation_evidence(operation)
    result = _platform_slice(evidence, platform)
    editor_probe = _mapping(result.get("editor_probe"))
    media_count = editor_probe.get("media_count")
    expected_media_kinds = editor_probe.get("expected_media_kinds")
    media_verified_kinds = editor_probe.get("media_verified_kinds")
    if isinstance(expected_media_kinds, (str, bytes)) or not isinstance(
        expected_media_kinds, Sequence
    ):
        return False
    if isinstance(media_verified_kinds, (str, bytes)) or not isinstance(
        media_verified_kinds, Sequence
    ):
        return False
    # 回执顶层的 target_ref 是**批次容器**（实测 `chrome-9245:batch:<hash>`），
    # 平台级 ref（`chrome-9245:wechat`）才是编辑器目标。原来要求顶层与平台级、
    # editor_probe 三者全等，等于把所有经批次填充器产出的回执一律判否 ——
    # 09-15 公众号就是这样：证据齐全却拿不到"仅重试封面"入口。绑定当前批准稿
    # 由 `content_hash` 与 operation 的 approved_artifact_id / approved_content_hash /
    # platform_fill_payload_hash 三项保证，不依赖顶层 ref 的字面相等。
    batch_ref = _text(evidence.get("target_ref"))
    platform_ref = _text(result.get("target_ref"))
    return all(
        (
            bool(_text(approved_content_hash)),
            _text(evidence.get("content_hash")) == _text(approved_content_hash),
            bool(batch_ref),
            bool(platform_ref),
            _text(editor_probe.get("target_ref")) == platform_ref,
            _text(evidence.get("status")) == "partial",
            _text(result.get("status")) in {"partial", "unverified"},
            _text(editor_probe.get("status")) == "different",
            _text(editor_probe.get("text_status")) == "matches",
            _text(editor_probe.get("media_status")) == "missing",
            isinstance(media_count, int),
            not isinstance(media_count, bool),
            media_count == 0,
            tuple(_text(kind) for kind in expected_media_kinds) == ("cover",),
            tuple(_text(kind) for kind in media_verified_kinds) == (),
        )
    )


def _operation_is_current(
    operation: Mapping[str, Any],
    *,
    approved_id: str,
    approved_hash: str,
    expected_payload_hash: str,
) -> bool:
    metadata = _mapping(operation.get("request_metadata"))
    return bool(approved_id and approved_hash and expected_payload_hash) and all(
        (
            _text(operation.get("input_artifact_id")) == approved_id,
            _text(operation.get("input_content_hash")) == approved_hash,
            _text(metadata.get("approved_artifact_id")) == approved_id,
            _text(metadata.get("approved_content_hash")) == approved_hash,
            _text(metadata.get("platform_fill_payload_hash"))
            == expected_payload_hash,
        )
    )


def _is_human_confirmation(
    evidence: Mapping[str, Any], platform_slice: Mapping[str, Any]
) -> bool:
    modes = {
        _text(evidence.get("verification_mode")),
        _text(platform_slice.get("verification_mode")),
    }
    statuses = {
        _text(evidence.get("verification_status")),
        _text(platform_slice.get("verification_status")),
    }
    return bool(modes & _HUMAN_VERIFICATION_MODES) or bool(
        statuses & _HUMAN_VERIFICATION_STATUSES
    )


def _editor_readback_matches(
    operation: Mapping[str, Any],
    evidence: Mapping[str, Any],
    platform_slice: Mapping[str, Any],
    *,
    platform: str,
    approved_content: Mapping[str, Any],
) -> bool:
    if _is_human_confirmation(evidence, platform_slice):
        return False
    if "editor_probe" in platform_slice:
        # Studio 的 fill 回执在平台层声明 filled，真正的独立回读在下一层。
        # 不能把摘要 filled 当证明，也不能越过矛盾探针回退到上层 matches。
        probe = _bound_editor_probe(platform, platform_slice)
        version = _mapping(_mapping(approved_content.get("platform_versions")).get(platform))
        title_matches = _text(probe.get("title_status")) == "matches" or (
            platform == "toutiao_micro"
            and not _text(version.get("title"))
            and _text(probe.get("title_status")) == "not_required"
        )
        return bool(probe) and all(
            _text(probe.get(field)) == "matches"
            for field in ("status", "text_status", "body_status")
        ) and title_matches and _nested_media_matches(platform, approved_content, platform_slice, probe)
    modes = {
        _text(evidence.get("verification_mode")),
        _text(platform_slice.get("verification_mode")),
    }
    statuses = {
        _text(evidence.get("verification_status")),
        _text(platform_slice.get("verification_status")),
    }
    if modes & _EDITOR_VERIFICATION_MODES:
        return (
            _text(evidence.get("status")) == "matches"
            or _text(platform_slice.get("status")) == "matches"
            or bool(statuses & _EDITOR_VERIFICATION_STATUSES)
        )
    # probe 是只读编辑器回读；明确 matches 本身即是一致证据。
    return _text(operation.get("status")) == "reconciled" and (
        _text(evidence.get("status")) == "matches"
        or _text(platform_slice.get("status")) == "matches"
    )


def _bound_editor_probe(
    platform: str, platform_slice: Mapping[str, Any]
) -> Mapping[str, Any]:
    probe = _mapping(platform_slice.get("editor_probe"))
    script = to_script_code(platform)
    expected_ref = f"chrome-9245:{script}"
    if (
        _text(platform_slice.get("target_ref")) != expected_ref
        or _text(probe.get("target_ref")) != expected_ref
        or _text(platform_slice.get("script_platform")) not in {"", script}
        or _text(probe.get("verification_mode")) not in _EDITOR_VERIFICATION_MODES
        or _is_human_confirmation(platform_slice, probe)
    ):
        return {}
    return probe


def _string_set(value: Any) -> set[str] | None:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return None
    if any(not _text(item) for item in value):
        return None
    return {_text(item) for item in value}


def _nested_media_matches(
    platform: str,
    approved_content: Mapping[str, Any],
    platform_slice: Mapping[str, Any],
    probe: Mapping[str, Any],
) -> bool:
    plan = _mapping(_mapping(approved_content.get("platform_plan")).get("platforms"))
    required_kinds = _string_set(_mapping(plan.get(platform)).get("media_kinds", []))
    assets = approved_content.get("media_assets", [])
    if required_kinds is None or isinstance(assets, (str, bytes)) or not isinstance(assets, Sequence):
        return False
    platform_assets = [_mapping(asset) for asset in assets if _text(_mapping(asset).get("platform")) == platform]
    asset_ids = {_text(asset.get("asset_id")) for asset in platform_assets}
    required_kinds |= {_text(asset.get("kind")) for asset in platform_assets}
    verification = _mapping(platform_slice.get("media_verification"))
    if "" in asset_ids or "" in required_kinds or bool(required_kinds) != bool(asset_ids):
        return False
    if any(_string_set(value) != required_kinds for value in (
        probe.get("expected_media_kinds"), probe.get("media_verified_kinds"),
        verification.get("required_kinds"), verification.get("verified_kinds"),
    )) or any(_string_set(value) != asset_ids for value in (
        verification.get("required_asset_ids"), verification.get("verified_asset_ids"),
    )):
        return False
    expected_status = "verified" if required_kinds else "not_required"
    if (
        _text(platform_slice.get("media_verification_status")) != expected_status
        or _text(verification.get("status")) != expected_status
        or _text(probe.get("media_status")) != ("present" if required_kinds else "not_required")
    ):
        return False
    count = probe.get("media_count")
    if not isinstance(count, int) or isinstance(count, bool):
        return False
    if not required_kinds:
        return count == 0
    counts = _mapping(probe.get("media_counts_by_kind"))
    return count > 0 and all(
        isinstance(counts.get(kind), int)
        and not isinstance(counts[kind], bool)
        and counts[kind] > 0
        for kind in required_kinds
    )


def _body_missing_readback(platform: str, platform_slice: Mapping[str, Any]) -> bool:
    probe = _bound_editor_probe(platform, platform_slice)
    length = probe.get("body_length")
    return all((
        _text(probe.get("status")) == "different",
        _text(probe.get("text_status")) == "different",
        _text(probe.get("title_status")) == "matches",
        _text(probe.get("body_status")) == "empty",
        isinstance(length, int), not isinstance(length, bool), length == 0,
    ))


def _verification_artifact_matches(
    verification: Mapping[str, Any],
    platform: str,
    *,
    approved_id: str,
    approved_hash: str,
    target_ref: str,
) -> bool:
    if not _artifact_is_current(verification, approved_id, approved_hash):
        return False
    if _text(verification.get("actual_content_hash")) != approved_hash:
        return False
    target_refs = _mapping(verification.get("target_refs"))
    verified_target = _text(target_refs.get(platform)) or _text(
        verification.get("target_ref")
    )
    if not target_ref or verified_target != target_ref:
        return False
    result = _platform_slice(verification, platform)
    if _text(result.get("verification_status")) in _EDITOR_VERIFICATION_STATUSES:
        return True
    # Studio returns editor status=matches, without verification_status.
    # Preserve the approval, filled-artifact, hash and target bindings above.
    return all((
        _text(verification.get("status")) == "verified",
        verification.get("verified") is True,
        not _is_human_confirmation(verification, result),
        _text(result.get("verification_mode")) in _EDITOR_VERIFICATION_MODES,
        _text(result.get("status")) == "matches",
    ))


def _verification_artifact_human_confirms(
    verification: Mapping[str, Any],
    platform: str,
    *,
    approved_id: str,
    approved_hash: str,
) -> bool:
    if not _artifact_is_current(verification, approved_id, approved_hash):
        return False
    if (
        _text(verification.get("status")) != "verified"
        or verification.get("verified") is not True
        or _text(verification.get("actual_content_hash")) != approved_hash
    ):
        return False
    target_refs = _mapping(verification.get("target_refs"))
    if not _text(target_refs.get(platform)):
        return False
    result = _platform_slice(verification, platform)
    return all(
        (
            _text(result.get("verification_status")) == "human_confirmed",
            _text(result.get("verification_source")) == "human",
            result.get("editor_matched") is False,
            bool(_text(result.get("confirmation_artifact_id"))),
        )
    )


def _claims_filled(
    operation: Mapping[str, Any],
    evidence: Mapping[str, Any],
    operation_slice: Mapping[str, Any],
    filled_slice: Mapping[str, Any],
    verification_slice: Mapping[str, Any],
) -> bool:
    claimed_statuses = {"filled", "matches", "verified"}
    return any(
        value in claimed_statuses
        for value in (
            _text(evidence.get("status")),
            _text(operation_slice.get("status")),
            _text(filled_slice.get("status")),
            _text(verification_slice.get("status")),
            _text(verification_slice.get("verification_status")),
        )
    ) or _text(operation.get("status")) in {"applied", "reconciled"}


def _safe_code_value(value: Any, *, has_failure: bool = False) -> str:
    code = _text(value).upper()
    if code and _SAFE_CODE.fullmatch(code):
        return code
    return "UNCLASSIFIED_FAILURE" if has_failure else ""


def _safe_identifier_value(value: Any) -> str | None:
    identifier = _text(value)
    return identifier if identifier and _SAFE_IDENTIFIER.fullmatch(identifier) else None


def _safe_target_ref(value: Any) -> str | None:
    target_ref = _text(value)
    if not target_ref:
        return None
    if any(token.casefold() in target_ref.casefold() for token in _SENSITIVE_TOKENS):
        return "[REDACTED]"
    parsed = urlsplit(target_ref)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        hostname = parsed.hostname or ""
        try:
            port = parsed.port
        except ValueError:
            port = None
        netloc = f"{hostname}:{port}" if port is not None else hostname
        return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))[:512]
    return target_ref[:512]


def _safe_last_step(*sources: Mapping[str, Any]) -> str:
    for source in sources:
        candidate = _text(source.get("last_step")).upper()
        if (
            candidate
            and _SAFE_STEP.fullmatch(candidate)
            and not any(token in candidate for token in _SENSITIVE_TOKENS)
        ):
            return candidate
    return ""


def _safe_verification_mode(
    evidence: Mapping[str, Any], platform_slice: Mapping[str, Any]
) -> str:
    allowed = _HUMAN_VERIFICATION_MODES | _EDITOR_VERIFICATION_MODES | {
        "pending_human_confirmation"
    }
    for source in (platform_slice, evidence):
        mode = _text(source.get("verification_mode"))
        if mode in allowed:
            return mode
    return ""


def _technical_detail(
    operation: Mapping[str, Any],
    *,
    failure_code: str,
    evidence: Mapping[str, Any],
    platform_slice: Mapping[str, Any],
) -> dict[str, str] | None:
    """只返回固定白名单字段；原始错误消息和进程输出永不透传。"""

    detail: dict[str, str] = {}
    operation_status = _text(operation.get("status"))
    if operation_status in _OPERATION_STATUSES:
        detail["operationStatus"] = operation_status
    if failure_code:
        detail["failureCode"] = failure_code
    last_step = _safe_last_step(
        _mapping(operation.get("error")), platform_slice, evidence
    )
    if last_step:
        detail["lastStep"] = last_step
    verification_mode = _safe_verification_mode(evidence, platform_slice)
    if verification_mode:
        detail["verificationMode"] = verification_mode
    return detail or None


def _recommended_action(status: str, *, environment_issue: bool, remaining: int) -> str:
    if status in {"filled", "skipped", "filling", "pending"}:
        return "none"
    if status == "unknown":
        return "human_confirm"
    if status == "unverified":
        return "verify_readback"
    if environment_issue:
        return "fix_browser"
    return "retry" if remaining > 0 else "skip_or_manual"


def _available_actions(status: str, *, remaining: int) -> list[str]:
    if status in {"filled", "skipped"}:
        return ["open_page"]
    if status == "unknown":
        return ["confirm_filled", "confirm_empty", "open_page", "skip"]
    if status == "unverified":
        return ["verify_readback", "confirm_filled", "open_page"]
    if status == "failed":
        actions = ["confirm_empty", "open_page", "confirm_filled", "skip"]
        if remaining > 0:
            actions.insert(0, "retry")
        return actions
    return ["open_page"]


def _user_message(status: str, failure_code: str, *, has_content: bool) -> str | None:
    if failure_code:
        return _FAILURE_MESSAGES.get(
            failure_code, _FAILURE_MESSAGES["UNCLASSIFIED_FAILURE"]
        )
    if status == "unknown":
        return "草稿页状态无法确认，请打开页面人工核对"
    if status == "unverified":
        return "已有填充回执，但缺少当前批准内容的编辑器一致回读"
    if status == "pending" and not has_content:
        return "该平台内容尚未生成"
    return None


def _preflight_probe_user_message(
    platform: str,
    status: str,
    operation: Mapping[str, Any],
    platform_slice: Mapping[str, Any],
    *,
    operation_current: bool,
    failure_code: str,
) -> str | None:
    probe = _mapping(platform_slice.get("editor_probe"))
    script = to_script_code(platform)
    if not all((
        operation_current,
        status == "failed",
        _text(operation.get("status")) == "prepared",
        failure_code in {"PREFLIGHT_BLOCKED", "PAGE_NOT_READY"},
        _text(platform_slice.get("status")) == "page_not_ready",
        _text(platform_slice.get("script_platform")) == script,
        _text(probe.get("target_ref")) == f"chrome-9245:{script}",
        _text(probe.get("status")) == "unknown",
    )):
        return None
    if (
        _text(probe.get("error")) == "timeout"
        and _text(probe.get("verification_mode")) == "editor_content"
    ):
        return "编辑器读取超时，本轮尚未填充；请检查草稿页是否已加载完成"
    if (
        platform == "douyin"
        and _text(probe.get("reason")) == "douyin_video_pending_draft"
        and _text(probe.get("verification_mode")) == "upload_landing_readiness"
        and _mapping(probe.get("upload_readiness")).get("pending_banner") is True
    ):
        return "抖音检测到未发布的视频，已保留现有草稿并停止填充；请先核对该视频"
    return None


def _micro_partial_user_message(
    platform: str,
    status: str,
    evidence: Mapping[str, Any],
    platform_slice: Mapping[str, Any],
) -> str | None:
    probe = _bound_editor_probe(platform, platform_slice)
    if all((
        platform == "toutiao_micro",
        status == "unverified",
        _text(evidence.get("status")) == "partial",
        not _is_human_confirmation(evidence, platform_slice),
        _text(probe.get("status")) == "different",
        _text(probe.get("text_status")) == "matches",
        _text(probe.get("body_status")) == "matches",
        _text(probe.get("media_status")) == "missing",
    )):
        return "正文已填入并回读一致；配图尚未通过核验，请保留现有正文并核对配图"
    return None


def _douyin_probe_user_message(
    platform: str,
    status: str,
    *,
    operation_current: bool,
    approved_hash: str,
    evidence: Mapping[str, Any],
    platform_slice: Mapping[str, Any],
) -> str | None:
    """Explain bound versioned probe evidence without changing any write gate."""
    media = _mapping(platform_slice.get("media_evidence"))
    if not all(
        (
            platform == "douyin",
            status in {"failed", "unknown"},
            operation_current,
            _text(media.get("probe_version")) == "douyin_regions_v1",
            _text(platform_slice.get("verification_mode")) == "editor_content",
            _text(platform_slice.get("target_ref")) == "chrome-9245:douyin",
            _text(evidence.get("target_ref")) == "chrome-9245:douyin",
            # A nonmatching write-before-probe correctly has no observed hash.
            # Current ownership is bound by operation input/metadata instead.
            evidence.get("content_hash") in (None, approved_hash),
        )
    ):
        return None
    probe_status = _text(platform_slice.get("status"))
    media_status = _text(media.get("status"))
    if probe_status in {"unknown", "not_ready"} and media_status == probe_status:
        reason = _text(media.get("reason"))
        if reason == "douyin_media_pending":
            return "图片上传、加载或裁剪尚未完成，请等待页面稳定后再核对"
        if reason in {"douyin_editor_missing", "douyin_region_missing"}:
            return "尚未完整识别抖音编辑器或图片区域，请检查页面是否加载完成"
        if reason in {
            "douyin_editor_ambiguous",
            "douyin_region_ambiguous",
            "douyin_media_unsupported",
            "douyin_evidence_error",
        }:
            return "抖音草稿取证不确定，请打开页面人工核对"
    if probe_status != "different" or media_status != "ready":
        return None

    def positive_count(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value > 0

    has_text = any(
        positive_count(platform_slice.get(field))
        for field in ("title_length", "body_length", "summary_length")
    )
    regions = _mapping(media.get("regions"))
    has_images = any(
        positive_count(_mapping(regions.get(kind)).get("rendered_count"))
        for kind in ("body", "head", "cover")
    )
    if has_text and has_images:
        return "抖音草稿已检测到文字和图片，请先人工核对；系统不会覆盖"
    if has_text:
        return "抖音草稿已检测到文字，请先人工核对；系统不会覆盖"
    if has_images:
        return "抖音草稿已检测到图片，请先人工核对；系统不会覆盖"
    return None


def _build_card(
    platform: str,
    *,
    approved_content: Mapping[str, Any],
    approved_id: str,
    approved_hash: str,
    filled_draft: Mapping[str, Any],
    fill_verification: Mapping[str, Any],
    filled_artifact_id: str,
    platform_operations: Sequence[Mapping[str, Any]],
    skipped: bool,
    attempts_budget: int,
    preserved: bool = False,
) -> dict[str, Any]:
    operation = platform_operations[-1] if platform_operations else {}
    evidence = _operation_evidence(operation)
    operation_slice = _platform_slice(evidence, platform)
    # 保留平台的回执/核验绑定的是上一版批准包；载荷摘要一致时它就是
    # 本平台的有效批准绑定（见 _preserved_operation_binding）。
    preserved_binding = _preserved_operation_binding(
        operation, approved_content, platform, preserved=preserved
    )
    effective_id, effective_hash = (
        preserved_binding if preserved_binding is not None
        else (approved_id, approved_hash)
    )
    filled_current = _artifact_is_current(
        filled_draft, effective_id, effective_hash
    )
    verification_current = (
        bool(filled_artifact_id)
        and _artifact_is_current(fill_verification, effective_id, effective_hash)
        and _text(fill_verification.get("filled_artifact_id"))
        == filled_artifact_id
    )
    current_verification = fill_verification if verification_current else {}
    filled_slice = (
        _platform_slice(filled_draft, platform) if filled_current else {}
    )
    verification_slice = (
        _platform_slice(current_verification, platform)
        if verification_current
        else {}
    )
    incomplete = (
        _mapping(_mapping(filled_draft.get("incomplete_platforms")).get(platform))
        if filled_current
        else {}
    )
    unknown_entry = (
        _mapping(
            _mapping(current_verification.get("unknown_platforms")).get(platform)
        )
        if verification_current
        and _text(current_verification.get("status"))
        == "needs_human_confirmation"
        else {}
    )
    operation_error = _mapping(operation.get("error"))
    raw_failure_code = (
        unknown_entry.get("code")
        or operation_error.get("code")
        or incomplete.get("code")
    )
    has_failure = bool(raw_failure_code) or _text(operation.get("status")) == "blocked"
    failure_code = _safe_code_value(raw_failure_code, has_failure=has_failure)
    expected_hash = _expected_payload_hash(approved_content, platform)
    operation_current = _operation_is_current(
        operation,
        approved_id=effective_id,
        approved_hash=effective_hash,
        expected_payload_hash=expected_hash,
    )
    target_ref = _text(evidence.get("target_ref"))
    evidence_current = bool(target_ref) and (
        _text(evidence.get("content_hash")) == effective_hash
    )
    human_confirmed = (
        operation_current
        and evidence_current
        and _text(operation.get("status")) == "reconciled"
        and _is_human_confirmation(evidence, operation_slice)
    )
    human_artifact_confirmed = _verification_artifact_human_confirms(
        current_verification,
        platform,
        approved_id=approved_id,
        approved_hash=approved_hash,
    )
    editor_matched = (
        operation_current
        and evidence_current
        and _text(operation.get("status")) in {"applied", "reconciled"}
        and (
            _editor_readback_matches(
                operation, evidence, operation_slice,
                platform=platform, approved_content=approved_content,
            )
            or _verification_artifact_matches(
                current_verification,
                platform,
                approved_id=approved_id,
                approved_hash=approved_hash,
                target_ref=target_ref,
            )
        )
    )
    claimed_filled = _claims_filled(
        operation,
        evidence,
        operation_slice,
        filled_slice,
        verification_slice,
    )
    skipped_in_artifact = _text(filled_slice.get("status")) in {
        "skipped",
        "skipped_by_user",
    }
    evidence_unknown = (
        _text(evidence.get("status")) in {"unknown", "not_ready"}
        or _text(operation_slice.get("status")) in {"unknown", "not_ready"}
    )

    if skipped or skipped_in_artifact:
        status = "skipped"
        verification_source = None
        editor_matched = False
    elif human_confirmed or human_artifact_confirmed:
        if is_human_confirmed_cover_gap(
            platform=platform,
            approved_content=approved_content,
            operation=operation,
        ):
            status = "unverified"
            verification_source = "human"
            editor_matched = False
        else:
            status = "filled"
            verification_source = "human"
            editor_matched = False
    elif editor_matched:
        status = "filled"
        verification_source = "editor"
    elif unknown_entry or failure_code in _UNKNOWN_CODES or evidence_unknown:
        status = "unknown"
        verification_source = None
        editor_matched = False
    elif failure_code or _text(operation.get("status")) == "blocked":
        status = "failed"
        verification_source = None
        editor_matched = False
    elif _text(operation.get("status")) == "executing":
        status = "filling"
        verification_source = None
        editor_matched = False
    elif claimed_filled:
        status = "unverified"
        verification_source = None
        editor_matched = False
    else:
        status = "pending"
        verification_source = None
        editor_matched = False

    human_cover_gap = (
        status == "unverified"
        and verification_source == "human"
        and is_human_confirmed_cover_gap(
            platform=platform,
            approved_content=approved_content,
            operation=operation,
        )
    )
    cover_missing_retry = (
        human_cover_gap
        or (
            status == "unverified"
            and operation_current
            and evidence_current
            and is_cover_missing_retry_evidence(
                platform=platform,
                approved_content=approved_content,
                approved_content_hash=approved_hash,
                operation=operation,
            )
        )
    )
    body_missing_retry = (
        platform == "baijiahao"
        and status == "unverified"
        and operation_current
        and evidence_current
        and not cover_missing_retry
        and not _is_human_confirmation(evidence, operation_slice)
        and _body_missing_readback(platform, operation_slice)
    )

    if not target_ref:
        target_refs = (
            _mapping(current_verification.get("target_refs"))
            if verification_current
            else {}
        )
        target_ref = _text(target_refs.get(platform))
    if not target_ref:
        target_refs = _mapping(filled_draft.get("target_refs")) if filled_current else {}
        target_ref = _text(target_refs.get(platform))
    attempts = len(platform_operations)
    remaining = max(0, attempts_budget - attempts)
    environment_issue = failure_code in _ENVIRONMENT_CODES
    versions = _mapping(approved_content.get("platform_versions"))
    has_content = isinstance(versions.get(platform), Mapping)
    douyin_probe_message = _douyin_probe_user_message(
        platform,
        status,
        operation_current=operation_current,
        approved_hash=approved_hash,
        evidence=evidence,
        platform_slice=operation_slice,
    )
    preflight_probe_message = _preflight_probe_user_message(
        platform, status, operation, operation_slice,
        operation_current=operation_current, failure_code=failure_code,
    )
    micro_partial_message = (
        _micro_partial_user_message(platform, status, evidence, operation_slice)
        if operation_current and evidence_current else None
    )
    repairing_media = _historical_media_rework_target(approved_content, platform)
    if repairing_media:
        status = "pending"
        editor_matched = False
        verification_source = None

    return {
        "platform": platform,
        "status": status,
        "statusLabel": (
            "正文已确认、封面缺失"
            if human_cover_gap
            else _STATUS_LABELS[status]
        ),
        "failureCode": failure_code or None,
        "failureKind": (
            "environment"
            if environment_issue
            else "unknown"
            if status == "unknown"
            else "content"
            if status == "failed"
            else None
        ),
        "userMessage": (
            "该平台媒体正在返修，旧片成功状态不沿用；待新审核后再回填"
            if repairing_media
            else "正文已确认、封面缺失；确认后只补封面，不改标题正文"
            if human_cover_gap
            else micro_partial_message
            if micro_partial_message
            else "标题正文已与当前批准稿匹配，但封面明确缺失；确认后将仅重试封面"
            if cover_missing_retry
            else (
                "如已人工确认标题与批准稿一致且正文为空，可确认后仅恢复正文；"
                "系统仍会在写入前再次现场核验"
            )
            if body_missing_retry
            else preflight_probe_message
            or douyin_probe_message
            or _user_message(status, failure_code, has_content=has_content)
        ),
        "recommendedAction": (
            "confirm_cover_missing"
            if cover_missing_retry
            else "confirm_body_missing"
            if body_missing_retry
            else _recommended_action(
                status, environment_issue=environment_issue, remaining=remaining
            )
        ),
        "availableActions": (
            ["confirm_cover_missing", "open_page"]
            if cover_missing_retry
            else ["confirm_body_missing", "open_page"]
            if body_missing_retry
            else _available_actions(status, remaining=remaining)
        ),
        "verificationSource": verification_source,
        "editorMatched": editor_matched,
        "hasContent": has_content,
        "attempts": attempts,
        "attemptsRemaining": remaining,
        "operationId": _safe_identifier_value(operation.get("operation_id")),
        "targetRef": _safe_target_ref(target_ref),
        "technicalDetail": _technical_detail(
            operation,
            failure_code=failure_code,
            evidence=evidence,
            platform_slice=operation_slice,
        ),
    }


def build_platform_cards(
    *,
    target_platforms: Sequence[str],
    approved_package: Mapping[str, Any],
    filled_draft: Mapping[str, Any],
    fill_verification: Mapping[str, Any],
    operations: Sequence[Mapping[str, Any]],
    filled_artifact_id: str,
    skipped_platforms: Sequence[str] = (),
    attempts_budget: int = 4,
) -> list[dict[str, Any]]:
    """返回目标平台全集的只读状态投影，不访问数据库也不改写输入。"""

    targets = _normalize_targets(target_platforms, field="target_platforms")
    skipped = set(
        _normalize_targets(skipped_platforms, field="skipped_platforms")
    )
    unknown_skips = skipped.difference(targets)
    if unknown_skips:
        raise ValueError(
            "skipped_platforms 包含非目标平台：" + ", ".join(sorted(unknown_skips))
        )
    if isinstance(attempts_budget, bool) or not isinstance(attempts_budget, int):
        raise ValueError("attempts_budget 必须是非负整数")
    if attempts_budget < 0:
        raise ValueError("attempts_budget 必须是非负整数")
    if isinstance(operations, (str, bytes)) or not isinstance(operations, Sequence):
        raise ValueError("operations 必须是对象数组")

    approved = _mapping(approved_package)
    approved_id = _text(approved.get("artifact_id"))
    approved_hash = _text(approved.get("content_hash"))
    approved_content = _mapping(approved.get("content"))
    filled = _mapping(filled_draft)
    verification = _mapping(fill_verification)
    preserved = _preserved_platforms(approved_content)
    operations_by_platform: dict[str, list[Mapping[str, Any]]] = {
        platform: [] for platform in targets
    }
    expected_hashes = {
        platform: _expected_payload_hash(approved_content, platform)
        for platform in targets
    }
    for item in operations:
        if not isinstance(item, Mapping):
            continue
        for platform in _operation_platforms(item):
            if platform not in operations_by_platform:
                continue
            binding = _preserved_operation_binding(
                item,
                approved_content,
                platform,
                preserved=platform in preserved,
            )
            effective_id, effective_hash = (
                binding if binding is not None else (approved_id, approved_hash)
            )
            if _operation_is_current(
                item,
                approved_id=effective_id,
                approved_hash=effective_hash,
                expected_payload_hash=expected_hashes[platform],
            ):
                operations_by_platform[platform].append(item)

    return [
        _build_card(
            platform,
            approved_content=approved_content,
            approved_id=approved_id,
            approved_hash=approved_hash,
            filled_draft=filled,
            fill_verification=verification,
            filled_artifact_id=_text(filled_artifact_id),
            platform_operations=operations_by_platform[platform],
            skipped=platform in skipped,
            attempts_budget=attempts_budget,
            preserved=platform in preserved,
        )
        for platform in targets
    ]


__all__ = [
    "PLATFORM_STATUSES",
    "build_platform_cards",
    "is_cover_missing_retry_evidence",
    "is_human_confirmed_cover_gap",
]
