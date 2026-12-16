"""双人问答口播结构契约（抖音 dialogue_video 专用，纯标准库）。

抖音新视频任务采用「企业主提问 + 专家解答」的双人问答形式：
- 口播文本来自 dialogue.turns[].spoken_text（不再复用 300~450 字正文）；
- 发布简介 body/publish_text 是与口播解耦的独立短文案；
- 音色与导演指令由系统固定并随任务冻结，模型只负责写对白内容。

本模块是结构校验与规范化的唯一真源：合同层（platform_content_contract）、
出站参数校验（outbound_media）、渲染层（local_media_renderer / 对话引擎）
都必须复用这里的 normalize_dialogue / dialogue_digest，不得各写一份。
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import json
import re
import sys
from typing import Any, Mapping, Sequence

_LOADED_MODULE_CODE = sys._getframe().f_code
try:
    _LOADED_SOURCE_SHA256 = sha256(Path(__file__).read_bytes()).hexdigest()
except OSError:
    _LOADED_SOURCE_SHA256 = None

DIALOGUE_VERSION = 1

# 一条视频最多几轮问答：与 platform_plan.MAX_SLIDE_COUNT 同量级，
# 一镜一轮，超过就无法在一支短片里讲完。
MAX_DIALOGUE_TURNS = 24
MIN_DIALOGUE_TURNS = 2
# 全部口播文本（所有轮次之和）的字符上限，兜底防止超长稿。
MAX_DIALOGUE_TOTAL_SPOKEN_CHARS = 4000

# 抖音双人视频目标成片时长（秒）约束：常规90~150秒，硬性边界60~180秒
MIN_DIALOGUE_DURATION_SECONDS = 60.0
MAX_DIALOGUE_DURATION_SECONDS = 180.0
TARGET_DIALOGUE_DURATION_MIN_SECONDS = 90.0
TARGET_DIALOGUE_DURATION_MAX_SECONDS = 150.0

# 口播字符预算按**实测语速**计算（2026-10-21 用正式 TTS 音色标定）：
# 216 净字→56.5s、273→64.3s、304→75.0s、335→88.5s、347→88.9s，
# 即 3.79–4.25 净字/秒；取中位 3.98。净字数＝去掉标点与空白后的字/数字/字母。
# 90 秒成片约 352 净字，目标带 345–375，验收带 325–400（约 82–100 秒）。
DIALOGUE_NET_CHARS_PER_SECOND = 3.98
DIALOGUE_SPOKEN_NET_CHARS_TARGET_MIN = 345
DIALOGUE_SPOKEN_NET_CHARS_TARGET_MAX = 375
DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MIN = 325
DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MAX = 400
_MAX_ROLE_LABEL_CHARS = 6
_MAX_SPOKEN_CHARS = 180
_MAX_CARD_TITLE_CHARS = 16
_MAX_CARD_BODY_CHARS = 60
_MAX_CARD_BODY_LINES = 2
_MAX_CITATION_CHARS = 80

# 系统固定角色：模型不得改写音色，也不得发明第三种说话人。
SPEAKER_SPECS: dict[str, dict[str, str]] = {
    "asker": {
        "role_label": "企业主",
        "voice": "苏打",
        "style": "用困惑、试探、略带侥幸心理的企业主语气，语速稍快，像在向专家请教",
    },
    "expert": {
        "role_label": "专家",
        "voice": "白桦",
        "style": "用沉稳、权威、严谨的资深行业专家口吻，语气平和坚定，重视规则边界",
    },
}
SPEAKER_ORDER: tuple[str, ...] = ("asker", "expert")
# 对话引擎的 TTS 模型标识；改动即视为新的语音后端版本。
DIALOGUE_TTS_MODEL = "mimo-v2.5-tts"
# 真实对齐后端标识（写进媒体回执，质检据此放行）。
ALIGNMENT_BACKEND = "faster-whisper-small-ct2"

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 口播净字数口径：去掉标点、空白与符号，只留汉字/数字/字母，避免标点密度
# 不同的模型被同一段话判成不同长度。
_SPOKEN_NON_WORD = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]")


def dialogue_spoken_net_chars(dialogue: Mapping[str, Any]) -> int:
    """统计全部轮次的口播净字数（不含标点/空白）。"""

    turns = dialogue.get("turns") if isinstance(dialogue, Mapping) else None
    if not isinstance(turns, Sequence) or isinstance(turns, (str, bytes)):
        return 0
    total = 0
    for turn in turns:
        if not isinstance(turn, Mapping):
            continue
        total += len(_SPOKEN_NON_WORD.sub("", str(turn.get("spoken_text") or "")))
    return total


def estimate_dialogue_duration_seconds(net_chars: int) -> float:
    """按实测语速把净字数折算为成片秒数（仅用于写稿预算与前置校验）。"""

    if net_chars <= 0:
        return 0.0
    return round(net_chars / DIALOGUE_NET_CHARS_PER_SECOND, 1)


def _clean_text(value: Any, field: str, *, maximum: int, minimum: int = 1) -> str:
    if not isinstance(value, str):
        raise ValueError(f"dialogue.{field} 必须是字符串")
    text = _CONTROL_CHARS.sub("", value).strip()
    if not text:
        raise ValueError(f"dialogue.{field} 不能为空")
    if len(text) < minimum:
        raise ValueError(f"dialogue.{field} 少于 {minimum} 字")
    if len(text) > maximum:
        raise ValueError(f"dialogue.{field} 超过 {maximum} 字：{len(text)}")
    return text


def _clean_card_body(value: Any) -> str:
    text = _clean_text(value, "card_body", maximum=_MAX_CARD_BODY_CHARS, minimum=2)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) > _MAX_CARD_BODY_LINES:
        raise ValueError(f"dialogue.card_body 最多 {_MAX_CARD_BODY_LINES} 行")
    return "\n".join(lines)


def normalize_turn(raw: Any, *, position: int) -> dict[str, Any]:
    """规范化单轮问答；position 从 1 开始，用于给出可定位的报错。"""

    if not isinstance(raw, Mapping):
        raise ValueError(f"dialogue.turns[{position}] 必须是对象")
    speaker = raw.get("speaker")
    if speaker not in SPEAKER_SPECS:
        allowed = "、".join(SPEAKER_SPECS)
        raise ValueError(
            f"dialogue.turns[{position}].speaker 必须是 {allowed}，实际为 {speaker!r}"
        )
    turn_id = raw.get("turn_id", position)
    if isinstance(turn_id, bool) or not isinstance(turn_id, int) or turn_id < 1:
        raise ValueError(f"dialogue.turns[{position}].turn_id 必须是正整数")
    if turn_id != position:
        raise ValueError(
            f"dialogue.turns[{position}].turn_id 必须按顺序从 1 递增，实际为 {turn_id}"
        )
    role_label = raw.get("role_label", SPEAKER_SPECS[speaker]["role_label"])
    citation = raw.get("citation")
    turn: dict[str, Any] = {
        "turn_id": turn_id,
        "speaker": speaker,
        "role_label": _clean_text(
            role_label, "role_label", maximum=_MAX_ROLE_LABEL_CHARS, minimum=2
        ),
        "spoken_text": _clean_text(
            raw.get("spoken_text"), "spoken_text", maximum=_MAX_SPOKEN_CHARS, minimum=2
        ),
        "card_title": _clean_text(
            raw.get("card_title"), "card_title", maximum=_MAX_CARD_TITLE_CHARS, minimum=2
        ),
        "card_body": _clean_card_body(raw.get("card_body")),
    }
    if citation is not None and str(citation).strip():
        turn["citation"] = _clean_text(
            citation, "citation", maximum=_MAX_CITATION_CHARS, minimum=2
        )
    return turn


def normalize_dialogue(raw: Any) -> dict[str, Any]:
    """校验并规范化 dialogue 结构；幂等，输出可直接进 JSON/媒体参数。

    接受：{"turns": [...], "version"?: 1, "cast"?: ...}。
    cast 由系统固定注入（SPEAKER_SPECS），模型不可覆盖音色；模型即使输出
    cast（含字符串简写）也一律忽略，只有 turns/version 参与校验。
    """

    if not isinstance(raw, Mapping):
        raise ValueError("dialogue 必须是对象")
    version = raw.get("version", DIALOGUE_VERSION)
    if version != DIALOGUE_VERSION:
        raise ValueError(f"dialogue.version 只支持 {DIALOGUE_VERSION}，实际为 {version!r}")
    turns_raw = raw.get("turns")
    if isinstance(turns_raw, (str, bytes)) or not isinstance(turns_raw, Sequence):
        raise ValueError("dialogue.turns 必须是数组")
    if len(turns_raw) > MAX_DIALOGUE_TURNS:
        raise ValueError(f"dialogue.turns 最多 {MAX_DIALOGUE_TURNS} 轮：{len(turns_raw)}")
    if len(turns_raw) < MIN_DIALOGUE_TURNS:
        raise ValueError(f"dialogue.turns 至少 {MIN_DIALOGUE_TURNS} 轮：{len(turns_raw)}")

    turns = [normalize_turn(item, position=index) for index, item in enumerate(turns_raw, 1)]
    speakers = {turn["speaker"] for turn in turns}
    missing = [speaker for speaker in SPEAKER_ORDER if speaker not in speakers]
    if missing:
        raise ValueError(
            "dialogue 必须同时包含两种角色（asker 提问、expert 解答），缺少：" + "、".join(missing)
        )
    total_spoken = sum(len(turn["spoken_text"]) for turn in turns)
    if total_spoken > MAX_DIALOGUE_TOTAL_SPOKEN_CHARS:
        raise ValueError(
            f"dialogue 全部口播合计超过 {MAX_DIALOGUE_TOTAL_SPOKEN_CHARS} 字：{total_spoken}"
        )
    # cast 一律由系统按 SPEAKER_SPECS 重建（下方返回值即权威音色），模型给不给、
    # 给成字符串简写（如 {"asker": "苏打"}）都不采纳也不报错：校验模型的 cast
    # 只会把"系统本就固定注入的字段"变成打回整稿的理由（2026-10-13 84d7a29e
    # 三次返修全废在此）。音色覆盖不可能发生，因为返回值不读 cast_raw。
    return {
        "version": DIALOGUE_VERSION,
        "turns": turns,
        "cast": {
            speaker: {
                "role_label": spec["role_label"],
                "voice": spec["voice"],
                "style": spec["style"],
            }
            for speaker, spec in SPEAKER_SPECS.items()
        },
    }


def dialogue_digest(dialogue: Mapping[str, Any]) -> str:
    """对规范化后的 dialogue 计算稳定摘要（用于内容哈希与缓存指纹）。"""

    encoded = json.dumps(
        normalize_dialogue(dialogue), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def iter_spoken_segments(dialogue: Mapping[str, Any]) -> list[dict[str, Any]]:
    """按轮次返回渲染引擎所需的最小字段（音色与导演指令一并给出）。"""

    cast = dialogue.get("cast") if isinstance(dialogue, Mapping) else None
    speakers = cast if isinstance(cast, Mapping) else {
        speaker: dict(spec) for speaker, spec in SPEAKER_SPECS.items()
    }
    segments: list[dict[str, Any]] = []
    for turn in dialogue.get("turns") or []:
        spec = speakers.get(turn["speaker"]) or SPEAKER_SPECS[turn["speaker"]]
        segments.append(
            {
                "turn_id": turn["turn_id"],
                "speaker": turn["speaker"],
                "role_label": turn["role_label"],
                "voice": spec["voice"],
                "style": spec["style"],
                "spoken_text": turn["spoken_text"],
                "card_title": turn["card_title"],
                "card_body": turn["card_body"],
                "citation": turn.get("citation", ""),
            }
        )
    return segments


__all__ = [
    "ALIGNMENT_BACKEND",
    "DIALOGUE_NET_CHARS_PER_SECOND",
    "DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MAX",
    "DIALOGUE_SPOKEN_NET_CHARS_ACCEPT_MIN",
    "DIALOGUE_SPOKEN_NET_CHARS_TARGET_MAX",
    "DIALOGUE_SPOKEN_NET_CHARS_TARGET_MIN",
    "DIALOGUE_TTS_MODEL",
    "DIALOGUE_VERSION",
    "MAX_DIALOGUE_TURNS",
    "MAX_DIALOGUE_TOTAL_SPOKEN_CHARS",
    "MIN_DIALOGUE_TURNS",
    "SPEAKER_ORDER",
    "SPEAKER_SPECS",
    "dialogue_digest",
    "dialogue_spoken_net_chars",
    "estimate_dialogue_duration_seconds",
    "iter_spoken_segments",
    "normalize_dialogue",
    "normalize_turn",
]
