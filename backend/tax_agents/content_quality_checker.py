"""Deterministic, domain-neutral checks for publishable content."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

_UNIT_FACTORS = {
    "元": 1.0,
    "万": 10_000.0,
    "万元": 10_000.0,
    "亿": 100_000_000.0,
    "亿元": 100_000_000.0,
}
_AMOUNT_RE = re.compile(
    r"(?<![\d.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(亿元|万元|亿|万|元)"
)
_APPROX_RE = re.compile(r"(约|大约|近|超过|不足|不低于|不高于|左右|上下)")
_STRUCTURAL_LABEL_RE = re.compile(
    r"【\s*(?:开篇|主体[一二三四五六七八九十0-9]*|结尾)(?:[：:][^】]*)?\s*】"
)
_INTERNAL_JARGON_RE = re.compile(r"(原文本轮|本轮|本阶段|本次执行|当前任务)")
_DISCLAIMER_RE = re.compile(
    r"（据[^）]{0,30}(?:转述|未核实|未取得)[^）]*）"
    r"|（转述[^）]*）"
    r"|原文(?:本轮)?未核实"
    r"|未取得原文"
)
_SOURCE_REF_RE = re.compile(r"\[(\d+)\]")
_BANNED_WORDS = (
    "震惊", "奇迹", "绝密", "必看", "刚刚", "疯了", "暴利", "此外",
    "另外", "再者", "综上所述", "由此可见", "显然", "毋庸置疑",
)


def _issue(
    code: str,
    message: str,
    *,
    severity: str = "warning",
    actual: Any = None,
    expected: Any = None,
    location: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"code": code, "severity": severity, "message": message}
    if actual is not None:
        result["actual"] = actual
    if expected is not None:
        result["expected"] = expected
    if location is not None:
        result["location"] = location
    return result


def canonical_amount(value: float, unit: str) -> float:
    """Convert a Chinese currency amount to yuan for comparison."""
    factor = _UNIT_FACTORS.get(unit)
    if factor is None:
        raise ValueError(f"unsupported unit: {unit}")
    return float(value) * factor


def extract_amounts(text: str) -> list[dict[str, Any]]:
    """Extract amounts and retain their source positions."""
    amounts: list[dict[str, Any]] = []
    for match in _AMOUNT_RE.finditer(text or ""):
        raw_value, unit = match.group(1), match.group(2)
        try:
            value = float(raw_value.replace(",", ""))
        except ValueError:
            continue
        amounts.append({
            "raw": match.group(0), "value": value, "unit": unit,
            "yuan": canonical_amount(value, unit),
            "start": match.start(), "end": match.end(),
        })
    return amounts


def _baseline_amounts(baseline_values: Iterable[str] | None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for value in baseline_values or ():
        if isinstance(value, str):
            result.extend(extract_amounts(value))
    return result


def check_numeric_consistency(
    text: str,
    baseline_values: Iterable[str] | None,
    *,
    close_ratio: float = 0.05,
) -> list[dict[str, Any]]:
    """Compare amounts in copy with amounts in the supplied source material."""
    baseline = _baseline_amounts(baseline_values)
    issues: list[dict[str, Any]] = []
    if not baseline:
        return issues
    for amount in extract_amounts(text):
        if any(abs(item["yuan"] - amount["yuan"]) <= 0.01 for item in baseline):
            continue
        same_digits = [
            item for item in baseline
            if item["unit"] != amount["unit"]
            and item["value"] > 0
            and abs(item["value"] - amount["value"]) / item["value"] <= 0.01
        ]
        if same_digits:
            issues.append(_issue(
                "NUMERIC_UNIT_MISMATCH",
                f"数值 {amount['raw']} 与基线 {same_digits[0]['raw']} 数值相同但单位不同，请核对单位。",
                severity="error", actual=amount["raw"], expected=same_digits[0]["raw"],
            ))
            continue
        close = [
            item for item in baseline
            if item["yuan"] > 0
            and abs(item["yuan"] - amount["yuan"]) / item["yuan"] <= close_ratio
        ]
        if close:
            nearby = text[max(0, amount["start"] - 4): amount["end"] + 4]
            if _APPROX_RE.search(nearby):
                continue
            issues.append(_issue(
                "NUMERIC_VALUE_MISMATCH",
                f"数值 {amount['raw']} 与基线 {close[0]['raw']} 接近但不一致，请核对原始材料或标明概数。",
                severity="error", actual=amount["raw"], expected=close[0]["raw"],
            ))
            continue
        issues.append(_issue(
            "UNSOURCED_NUMBER",
            f"数值 {amount['raw']} 未在输入材料的数值基线中找到；若为自算结果请写出算式，否则核对来源。",
            severity="warning", actual=amount["raw"],
        ))
    return issues


def check_arithmetic(text: str) -> list[dict[str, Any]]:
    """Verify explicit amount × percentage = amount formulas."""
    issues: list[dict[str, Any]] = []
    pattern = re.compile(
        r"(?<![\d.])(\d+(?:\.\d+)?)\s*(亿元|万元|亿|万|元)\s*(?:×|\*|乘以)\s*(\d+(?:\.\d+)?)\s*[%％]\s*(?:=|＝|为|是)\s*(\d+(?:\.\d+)?)\s*(亿元|万元|亿|万|元)"
    )
    for match in pattern.finditer(text or ""):
        base = canonical_amount(float(match.group(1)), match.group(2))
        percentage = float(match.group(3)) / 100.0
        actual = canonical_amount(float(match.group(4)), match.group(5))
        expected = base * percentage
        if abs(expected - actual) <= max(0.01, abs(expected) * 0.001):
            continue
        issues.append(_issue(
            "ARITHMETIC_MISMATCH",
            f"算式 {match.group(0)} 计算不成立：按金额单位换算，结果应为 {expected:.2f} 元。",
            severity="error", actual=match.group(0), expected=f"{expected:.2f} 元",
        ))
    return issues


def check_structural_markers(text: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for match in _STRUCTURAL_LABEL_RE.finditer(text or ""):
        issues.append(_issue(
            "STRUCTURAL_MARKER_LEAKED",
            f"正文残留结构标签「{match.group(0)}」，发布前应剥离。",
            severity="warning", actual=match.group(0),
        ))
    return issues


def check_internal_jargon(text: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for match in _INTERNAL_JARGON_RE.finditer(text or ""):
        issues.append(_issue(
            "INTERNAL_JARGON_LEAKED",
            f"正文出现内部流程词「{match.group(0)}」，发布稿不应出现。",
            severity="warning", actual=match.group(0),
        ))
    return issues


def check_disclaimer_density(text: str) -> list[dict[str, Any]]:
    """Allow one boundary statement per referenced source."""
    text = text or ""
    source_refs = {match.group(1) for match in _SOURCE_REF_RE.finditer(text)}
    allowed = max(1, len(source_refs))
    hits = len(_DISCLAIMER_RE.findall(text))
    if hits <= allowed:
        return []
    return [_issue(
        "EXCESSIVE_DISCLAIMER_SPAM",
        f"同一篇出现 {hits} 处来源/核实边界说明，按来源数只允许 {allowed} 处；请合并说明。",
        severity="warning", actual=hits, expected=allowed,
    )]


def check_banned_words(text: str) -> list[dict[str, Any]]:
    """Flag exaggerated or formulaic transition words as style suggestions."""
    hits = [word for word in _BANNED_WORDS if word in (text or "")]
    if not hits:
        return []
    return [_issue(
        "BANNED_WORD",
        f"正文含夸张/过渡词：{'、'.join(hits)}；发布稿建议替换为中性表述。",
        severity="warning", actual="、".join(hits),
    )]


def check_platform_text(
    text: str,
    *,
    baseline_values: Iterable[str] | None = None,
    profile_id: str | None = None,
) -> list[dict[str, Any]]:
    """Run general content checks; profile_id remains for call compatibility."""
    _ = profile_id
    issues: list[dict[str, Any]] = []
    issues.extend(check_structural_markers(text))
    issues.extend(check_internal_jargon(text))
    issues.extend(check_disclaimer_density(text))
    issues.extend(check_arithmetic(text))
    if baseline_values is not None:
        issues.extend(check_numeric_consistency(text, baseline_values))
    return issues
