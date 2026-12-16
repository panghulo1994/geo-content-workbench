"""Cross-task topic novelty advisory. Never auto-rejects; callers decide."""

from __future__ import annotations

from collections.abc import Sequence


def _bigrams(value: str) -> frozenset[str]:
    compact = "".join(ch.casefold() for ch in value if ch.isalnum())
    if len(compact) < 2:
        return frozenset({compact}) if compact else frozenset()
    return frozenset(compact[i : i + 2] for i in range(len(compact) - 1))


def dice_similarity(left: str, right: str) -> float:
    a, b = _bigrams(left), _bigrams(right)
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return 2 * len(a & b) / (len(a) + len(b))


def novelty_matches(
    candidate: str,
    history: Sequence[str],
    *,
    threshold: float = 0.6,
    limit: int = 5,
) -> list[dict[str, float | str]]:
    text = (candidate or "").strip()
    if not text:
        return []
    scored: list[dict[str, float | str]] = []
    for prior in history:
        if not isinstance(prior, str) or not prior.strip():
            continue
        score = dice_similarity(text, prior)
        if score >= threshold:
            scored.append({"prior": prior.strip(), "score": round(score, 4)})
    scored.sort(key=lambda item: float(item["score"]), reverse=True)
    return scored[:limit]
