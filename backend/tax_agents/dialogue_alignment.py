from __future__ import annotations

import difflib
import re
import sys
from hashlib import sha256
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

_LOADED_MODULE_CODE = sys._getframe().f_code
try:
    _LOADED_SOURCE_SHA256 = sha256(Path(__file__).read_bytes()).hexdigest()
except OSError:
    _LOADED_SOURCE_SHA256 = None


class AlignmentQualityError(RuntimeError):
    """Known acoustic alignment rejection, never an ASR/provider runtime error."""

    def __init__(self, message: str, *, reason: str, coverage: float, min_coverage: float) -> None:
        super().__init__(message)
        self.reason = reason
        self.coverage = coverage
        self.min_coverage = min_coverage


@dataclass(frozen=True)
class AlignedWord:
    text: str
    start_s: float
    end_s: float
    confidence: float


@dataclass(frozen=True)
class AlignedPhraseCue:
    turn_index: int
    speaker: str
    text: str
    start_s: float
    end_s: float
    words: tuple[AlignedWord, ...]


_PUNCT_AND_SPACE_RE = re.compile(
    r"[\s，,。？！?!、；;:：\"\"''“”‘’（）()【】\[\]《》<>—…\-\.·]+"
)

_CN_DIGIT_MAP = {
    "0": "零",
    "1": "一",
    "2": "二",
    "3": "三",
    "4": "四",
    "5": "五",
    "6": "六",
    "7": "七",
    "8": "八",
    "9": "九",
}

_CLAUSE_SPLIT_RE = re.compile(r"([，,。？！?!；;：:、]+)")
NEGATION_CHARS = "不未无非"
_HOTWORD_SPLIT_RE = re.compile(r"[，,。；;！!？?：:\n]+")


def negation_hotwords(text: str, *, max_clauses: int = 4, max_chars: int = 60) -> str:
    """抽出含否定词的短句作为 ASR 热词。

    中文 ASR 对同音词会翻车（实测「未核实」被听成「为何时」），而把整句台词
    当 initial_prompt/hotwords 会让长句解码退化。这里只喂含否定词的短句，
    既纠正语义关键位，又不会让识别崩坏。
    """
    clauses = [item.strip() for item in _HOTWORD_SPLIT_RE.split(str(text or "")) if item.strip()]
    picked: list[str] = []
    total = 0
    for clause in clauses:
        if not any(character in NEGATION_CHARS for character in clause):
            continue
        if picked and total + len(clause) > max_chars:
            break
        picked.append(clause)
        total += len(clause)
        if len(picked) >= max_clauses:
            break
    return " ".join(picked)


_NATURAL_BREAK_PREFIXES = (
    "而且",
    "但是",
    "如果",
    "或者",
    "并且",
    "同时",
    "其中",
    "另外",
    "比如",
    "因为",
    "所以",
    "但",
    "而",
    "并",
    "或",
)
_NATURAL_BREAK_PARTICLES = ("的", "了", "呢", "吗", "吧", "啊")


def _is_punct_or_space(ch: str) -> bool:
    return bool(_PUNCT_AND_SPACE_RE.fullmatch(ch))


def _normalize_char(ch: str) -> str:
    if _is_punct_or_space(ch):
        return ""
    return _CN_DIGIT_MAP.get(ch, ch.lower())


def _extract_token_fields(token: Any) -> tuple[str, float, float, float]:
    if isinstance(token, dict):
        word = str(token.get("word") or token.get("text") or "")
        start = float(token.get("start") if token.get("start") is not None else token.get("start_s", 0.0))
        end = float(token.get("end") if token.get("end") is not None else token.get("end_s", start))
        prob = float(
            token.get("probability")
            if token.get("probability") is not None
            else token.get("confidence", 1.0)
        )
        return word, start, end, prob
    word = str(getattr(token, "word", getattr(token, "text", "")) or "")
    start = float(getattr(token, "start", getattr(token, "start_s", 0.0)))
    end = float(getattr(token, "end", getattr(token, "end_s", start)))
    prob = float(getattr(token, "probability", getattr(token, "confidence", 1.0)))
    return word, start, end, prob


def align_spoken_text(
    spoken_text: str,
    whisper_tokens: Sequence[Any],
    *,
    audio_duration_s: float,
    min_coverage: float = 0.90,
) -> tuple[tuple[AlignedWord, ...], float]:
    """将 faster-whisper 产出的 token 时间戳与权威 spoken_text 做字符级 difflib 对齐。

    返回 (AlignedWord 元组, coverage_ratio)。
    当 coverage_ratio < min_coverage 时抛出 RuntimeError。
    """
    text = str(spoken_text or "").strip()
    if not text:
        raise ValueError("spoken_text 不能为空")

    duration = max(float(audio_duration_s), 0.05)

    # 展开 spoken_text 的可发声字符索引
    spoken_clean_chars: list[str] = []
    spoken_orig_indices: list[int] = []
    for idx, ch in enumerate(text):
        norm = _normalize_char(ch)
        if norm:
            spoken_clean_chars.append(norm)
            spoken_orig_indices.append(idx)

    if not spoken_clean_chars:
        raise ValueError("spoken_text 不包含有效可对齐字符")

    # 展开 whisper_tokens 到字符级时间区间
    whisper_clean_chars: list[str] = []
    whisper_char_windows: list[tuple[float, float, float]] = []
    for tok in whisper_tokens:
        raw_word, t_start, t_end, t_prob = _extract_token_fields(tok)
        t_start = max(0.0, min(t_start, duration))
        t_end = max(t_start, min(t_end, duration))
        norm_chars = [_normalize_char(c) for c in raw_word]
        norm_chars = [c for c in norm_chars if c]
        if not norm_chars:
            continue
        if t_end <= t_start:
            continue
        k = len(norm_chars)
        span = max(t_end - t_start, 0.0)
        for i, nc in enumerate(norm_chars):
            c_start = t_start + span * (i / k)
            c_end = t_start + span * ((i + 1) / k)
            whisper_clean_chars.append(nc)
            whisper_char_windows.append((c_start, c_end, t_prob))

    n_spoken = len(spoken_clean_chars)
    if not whisper_clean_chars:
        coverage = 0.0
        if coverage < min_coverage:
            raise AlignmentQualityError(
                f"字幕对齐覆盖率过低: coverage={coverage:.4f} < {min_coverage:.2f} (无有效识别词时间区间)",
                reason="alignment_low_coverage", coverage=coverage, min_coverage=min_coverage,
            )

    spoken_norm_str = "".join(spoken_clean_chars)
    whisper_norm_str = "".join(whisper_clean_chars)
    matcher = difflib.SequenceMatcher(None, spoken_norm_str, whisper_norm_str, autojunk=False)
    matching_blocks = matcher.get_matching_blocks()
    matched_count = sum(block.size for block in matching_blocks)
    coverage = matched_count / max(n_spoken, 1)

    if coverage < min_coverage:
        raise AlignmentQualityError(
            f"字幕对齐覆盖率不足: coverage={coverage:.4f} < {min_coverage:.2f} "
            f"(spoken={spoken_norm_str!r}, recognized={whisper_norm_str!r})",
            reason="alignment_low_coverage", coverage=coverage, min_coverage=min_coverage,
        )

    # 为每个 spoken_clean_chars 分配或插值 (start_s, end_s, confidence)
    clean_times: list[tuple[float, float, float] | None] = [None] * n_spoken
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op != 'equal' and any(ch in '不未无非' for ch in spoken_clean_chars[i1:i2]):
            raise AlignmentQualityError('关键否定词未被识别，需核对语音后重试',
                reason="critical_negation_missing", coverage=coverage, min_coverage=min_coverage)
        if op == "equal":
            for offset in range(i2 - i1):
                clean_times[i1 + offset] = whisper_char_windows[j1 + offset]
        elif op == "replace" and (i2 - i1) > 0 and (j2 - j1) > 0:
            # 局部同音替换区间直接按识别出的对应时间窗线性分配
            w_start = whisper_char_windows[j1][0]
            w_end = whisper_char_windows[j2 - 1][1]
            avg_prob = sum(whisper_char_windows[j][2] for j in range(j1, j2)) / (j2 - j1)
            span = max(w_end - w_start, 0.01 * (i2 - i1))
            count = i2 - i1
            for offset in range(count):
                cs = w_start + span * (offset / count)
                ce = w_start + span * ((offset + 1) / count)
                clean_times[i1 + offset] = (cs, ce, avg_prob)

    # 对剩余未赋值的字符 (delete 区间) 进行前后锚点线性插值
    idx = 0
    while idx < n_spoken:
        if clean_times[idx] is not None:
            idx += 1
            continue
        gap_start = idx
        while idx < n_spoken and clean_times[idx] is None:
            idx += 1
        gap_end = idx  # exclusive

        prev_end = clean_times[gap_start - 1][1] if gap_start > 0 and clean_times[gap_start - 1] is not None else 0.0
        if gap_end < n_spoken and clean_times[gap_end] is not None:
            next_start = clean_times[gap_end][0]
        else:
            next_start = duration

        if next_start < prev_end:
            next_start = prev_end

        count = gap_end - gap_start
        span = next_start - prev_end
        if span <= 0.002 * count:
            step = 0.01
            for offset in range(count):
                cs = prev_end + step * offset
                ce = cs + step
                clean_times[gap_start + offset] = (cs, ce, 0.5)
        else:
            for offset in range(count):
                cs = prev_end + span * (offset / count)
                ce = prev_end + span * ((offset + 1) / count)
                clean_times[gap_start + offset] = (cs, ce, 0.5)

    # 组装完整 spoken_text 的逐字/逐符号 AlignedWord
    full_words: list[AlignedWord] = []
    orig_to_clean_idx = {orig_i: clean_i for clean_i, orig_i in enumerate(spoken_orig_indices)}

    last_end = 0.0
    for orig_i, ch in enumerate(text):
        if ch.isspace():
            continue
        if orig_i in orig_to_clean_idx:
            c_idx = orig_to_clean_idx[orig_i]
            cs, ce, conf = clean_times[c_idx]  # type: ignore[misc]
            cs = min(duration, max(last_end, cs))
            ce = min(duration, max(cs + 0.005, ce))
            if ce <= cs:
                ce = min(duration, cs + 0.005)
            last_end = ce
            full_words.append(
                AlignedWord(
                    text=ch,
                    start_s=round(cs, 4),
                    end_s=round(ce, 4),
                    confidence=round(conf, 4),
                )
            )
        else:
            cs = min(last_end, duration)
            ce = min(duration, cs + 0.005)
            last_end = ce
            full_words.append(
                AlignedWord(
                    text=ch,
                    start_s=round(cs, 4),
                    end_s=round(ce, 4),
                    confidence=1.0,
                )
            )

    return tuple(full_words), round(coverage, 4)


def _split_long_clause_tokens(tokens: list[AlignedWord], max_chars: int) -> list[list[AlignedWord]]:
    """将超过 max_chars 的单句 token 列表在自然连词/助词或中点处二次切分。"""
    text = "".join(t.text for t in tokens)
    if len(text) <= max_chars:
        return [tokens]

    mid = len(text) // 2
    best_split: int | None = None
    best_dist = len(text)

    # 优先在连词前缀前切分
    for prefix in _NATURAL_BREAK_PREFIXES:
        pos = text.find(prefix, 3)
        while pos != -1:
            if 3 <= pos <= len(text) - 3:
                dist = abs(pos - mid)
                if dist < best_dist:
                    best_dist = dist
                    best_split = pos
            pos = text.find(prefix, pos + 1)

    # 其次在助词后切分
    if best_split is None:
        for particle in _NATURAL_BREAK_PARTICLES:
            pos = text.find(particle, 2)
            while pos != -1:
                split_idx = pos + 1
                if 3 <= split_idx <= len(text) - 3:
                    dist = abs(split_idx - mid)
                    if dist < best_dist:
                        best_dist = dist
                        best_split = split_idx
                pos = text.find(particle, pos + 1)

    if best_split is None:
        best_split = max(1, min(mid, max_chars))

    # Preserve a legal document number or decimal number that fits one cue.
    # Moving the boundary preserves every AlignedWord and acoustic timestamp.
    # A short tax authority/document abbreviation is part of the reference,
    # e.g. 苏园税稽处〔2026〕206号 (15 chars). Start at a known province
    # abbreviation or a narrow national prefix; arbitrary preceding prose
    # must never be swallowed into the protected span.
    document_prefix = (
        r'(?:[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼]'
        r'[\u4e00-\u9fff]{0,3}(?:税稽处|税稽罚|税稽通|税处|税罚|税通)'
        r'|(?:税总|国税|财税)(?:发|函|公告)?)?'
    )
    for span in re.finditer(document_prefix + r'〔\d{4}〕\d+号?|\d+(?:[.,]\d+)*(?:元|%|％|‰)?', text):
        if span.start() < best_split < span.end() and len(span.group()) <= max_chars:
            best_split = span.start() or span.end()
            break
    previous_split = best_split
    while best_split > 0 and text[best_split] in '，,。！？?!；;：:、）)]〕】》>’”':
        best_split -= 1
    if best_split == 0:
        best_split = previous_split

    left = tokens[:best_split]
    right = tokens[best_split:]
    result: list[list[AlignedWord]] = []
    if left:
        result.extend(_split_long_clause_tokens(left, max_chars))
    if right:
        result.extend(_split_long_clause_tokens(right, max_chars))
    return result


def build_phrase_cues(
    turn_index: int,
    speaker: str,
    words: Sequence[AlignedWord],
    *,
    offset_s: float = 0.0,
    max_chars: int = 16,
) -> tuple[AlignedPhraseCue, ...]:
    """按标点与长度上限切分为短句级字幕块，并将词级时间戳平移 offset_s。"""
    if not words:
        return ()
    if max_chars < 4:
        raise ValueError("max_chars 不能小于 4")

    # 1. 先按标点切分为基础子句
    clauses: list[list[AlignedWord]] = []
    current: list[AlignedWord] = []
    for w in words:
        current.append(w)
        if _CLAUSE_SPLIT_RE.fullmatch(w.text):
            clauses.append(current)
            current = []
    if current:
        clauses.append(current)

    # 2. 清理每个子句首尾纯标点，并对超长子句二次切分
    raw_chunks: list[list[AlignedWord]] = []
    for clause in clauses:
        trimmed = list(clause)
        while trimmed and _is_punct_or_space(trimmed[0].text):
            trimmed.pop(0)
        while trimmed and _is_punct_or_space(trimmed[-1].text):
            trimmed.pop()
        if not trimmed:
            continue
        raw_chunks.extend(_split_long_clause_tokens(trimmed, max_chars))

    # 3. 合并过短碎片
    merged_chunks: list[list[AlignedWord]] = []
    for chunk in raw_chunks:
        if (
            merged_chunks
            and len(chunk) <= 2
            and len(merged_chunks[-1]) + len(chunk) <= max_chars
        ):
            merged_chunks[-1].extend(chunk)
        else:
            merged_chunks.append(chunk)

    cues: list[AlignedPhraseCue] = []
    for chunk in merged_chunks:
        shifted_words = tuple(
            AlignedWord(
                text=w.text,
                start_s=round(w.start_s + offset_s, 4),
                end_s=round(w.end_s + offset_s, 4),
                confidence=w.confidence,
            )
            for w in chunk
        )
        phrase_text = "".join(w.text for w in shifted_words)
        start_s = shifted_words[0].start_s
        end_s = max(shifted_words[-1].end_s, round(start_s + 0.08, 4))
        cues.append(
            AlignedPhraseCue(
                turn_index=int(turn_index),
                speaker=str(speaker),
                text=phrase_text,
                start_s=start_s,
                end_s=end_s,
                words=shifted_words,
            )
        )

    return tuple(cues)


def _format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours = ms_total // 3_600_000
    rem = ms_total % 3_600_000
    minutes = rem // 60_000
    rem %= 60_000
    secs = rem // 1000
    ms = rem % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def _format_ass_timestamp(seconds: float) -> str:
    cs_total = max(0, int(round(seconds * 100)))
    hours = cs_total // 360_000
    rem = cs_total % 360_000
    minutes = rem // 6000
    rem %= 6000
    secs = rem // 100
    cs = rem % 100
    return f"{hours:d}:{minutes:02d}:{secs:02d}.{cs:02d}"


def write_srt(cues: Sequence[AlignedPhraseCue], path: Path) -> Path:
    """写出短句级 SRT 字幕文件，含说话人前缀。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    for idx, cue in enumerate(cues, start=1):
        start_str = _format_srt_timestamp(cue.start_s)
        end_str = _format_srt_timestamp(max(cue.end_s, cue.start_s + 0.05))
        blocks.append(f"{idx}\n{start_str} --> {end_str}\n{cue.speaker}：{cue.text}\n")
    target.write_text("\n".join(blocks), encoding="utf-8")
    return target


def write_words_srt(cues: Sequence[AlignedPhraseCue], path: Path) -> Path:
    """写出逐词/逐字级 SRT 字幕文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    counter = 1
    for cue in cues:
        for w in cue.words:
            start_str = _format_srt_timestamp(w.start_s)
            end_str = _format_srt_timestamp(max(w.end_s, w.start_s + 0.02))
            blocks.append(f"{counter}\n{start_str} --> {end_str}\n{w.text}\n")
            counter += 1
    target.write_text("\n".join(blocks), encoding="utf-8")
    return target


def write_dialogue_ass(
    cues: Sequence[AlignedPhraseCue],
    path: Path,
    *,
    width: int = 1080,
    height: int = 1920,
    font_name: str = "Microsoft YaHei UI",
) -> Path:
    """写出支持逐字卡拉OK进度及角色区分样式的 ASS 字幕文件。

    字幕安全区固定在底部 Y≈1490 (MarginV=370, Alignment=2)。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    margin_v = max(120, int(round(height * (370 / 1920))))
    font_size = max(28, int(round(height * (50 / 1920))))

    header = "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            f"PlayResX: {width}",
            f"PlayResY: {height}",
            "WrapStyle: 2",
            "ScaledBorderAndShadow: yes",
            "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding",
            # PrimaryColour = 高亮色 (深暖琥珀/深蓝), SecondaryColour = 未读底色 (深墨色)
            f"Style: Question,{font_name},{font_size},&H008A3A1E,&H002A170F,&H00FFFFFF,&H00FFFFFF,"
            f"1,0,0,0,100,100,1,0,1,4,0,2,84,84,{margin_v},1",
            f"Style: Answer,{font_name},{font_size},&H000A53B4,&H002A170F,&H00FFFFFF,&H00FFFFFF,"
            f"1,0,0,0,100,100,1,0,1,4,0,2,84,84,{margin_v},1",
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )

    lines: list[str] = [header]
    for cue in cues:
        is_question = "企业主" in cue.speaker or "问" in cue.speaker
        style = "Question" if is_question else "Answer"
        start_str = _format_ass_timestamp(cue.start_s)
        end_str = _format_ass_timestamp(max(cue.end_s, cue.start_s + 0.08))
        prefix = f"{cue.speaker}："

        if cue.words:
            karaoke_parts: list[str] = [f"{{\\k0}}{prefix}"]
            prev_end = cue.start_s
            for w in cue.words:
                gap_cs = max(0, int(round((w.start_s - prev_end) * 100)))
                if gap_cs > 0:
                    karaoke_parts.append(f"{{\\k{gap_cs}}}")
                dur_cs = max(1, int(round((w.end_s - max(w.start_s, prev_end)) * 100)))
                safe_ch = w.text.replace("{", "（").replace("}", "）")
                karaoke_parts.append(f"{{\\kf{dur_cs}}}{safe_ch}")
                prev_end = max(prev_end, w.end_s)
            body = "".join(karaoke_parts)
        else:
            safe_text = cue.text.replace("{", "（").replace("}", "）")
            body = f"{prefix}{safe_text}"

        lines.append(f"Dialogue: 0,{start_str},{end_str},{style},{cue.speaker},0,0,0,,{body}")

    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


__all__ = [
    "AlignmentQualityError",
    "AlignedPhraseCue",
    "AlignedWord",
    "align_spoken_text",
    "build_phrase_cues",
    "write_dialogue_ass",
    "write_srt",
    "write_words_srt",
]
