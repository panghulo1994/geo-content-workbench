"""Standard-library source and renderer identities for Bilibili narration."""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from typing import Sequence


def narration_digest(lines: Sequence[str]) -> str:
    return hashlib.sha256(json.dumps(list(lines), ensure_ascii=False,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def narration_source_digest(*, title: str, body: str, hook: str = '') -> str:
    return hashlib.sha256(json.dumps({'title': title, 'body': body, 'hook': hook},
                                     ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def narration_engine_digest(engine: bytes, speech: bytes, contract: bytes) -> str:
    """Domain separated, length-delimited hash stable across checkout newlines."""
    identity = hashlib.sha256(b'bilibili-mimo-narration-v1\0')
    for source in (engine, speech, contract):
        normalized = source.replace(b'\r\n', b'\n')
        identity.update(len(normalized).to_bytes(8, 'big'))
        identity.update(normalized)
    return identity.hexdigest()


# Spoken Chinese changes the order of rate signs ("5‰" -> "千分之5").
# Verify every amount and each whole equation in acoustic order before mapping
# its measured interval back to the exact characters of the approved caption.

_NUMBER = r'[0-9]+(?:\.[0-9]+)?'
_UNIT = r'(?:亿元|万元|元|亿|万)?'
_AMOUNT = _NUMBER + _UNIT
_FORMULA = re.compile(
    rf'(?<![0-9.负－-])(?P<left>{_AMOUNT})\s*(?P<times>[×÷])\s*'
    rf'(?P<rate>{_NUMBER})\s*(?P<sign>[%％‰])\s*(?P<equals>[=＝])\s*'
    rf'(?P<result>{_AMOUNT})(?![0-9.万亿])'
)
_OTHER_AMOUNT = re.compile(rf'({_NUMBER})({_UNIT})([%％‰]?)')
_NUMERAL = '零一二三四五六七八九'
_RATE_WORDS = {'%': '百分之', '％': '百分之', '‰': '千分之'}
_OP_WORDS = {'×': '乘以', '÷': '除以'}


def dense_per_mille_multiplier(caption: str) -> bool:
    """Select a clearer per-mille multiplication reading among multiple rate equations."""
    formulas = list(_FORMULA.finditer(caption))
    return len(formulas) >= 2 and any(
        f['times'] == '×' and f['sign'] == '‰' for f in formulas
    )


def _decimal_multiplier(rate: str) -> str:
    # Shift the decimal exponent exactly, independently of the decimal context precision.
    value = format(Decimal(rate + 'e-3'), 'f')
    return value.rstrip('0').rstrip('.') if '.' in value else value


def _spoken_formula(match, *, clear: bool = False) -> str:
    left, operation, rate, sign, _, result = match.groups()
    reading = _RATE_WORDS[sign] + rate
    if clear and operation == '×' and sign == '‰':
        reading = _pronounce_number(_decimal_multiplier(rate))
    return f'{left}{_OP_WORDS[operation]}{reading}，等于{result}'


def spoken_formula_text(caption: str) -> str:
    """Leave other text verbatim and pronounce each complete rate calculation."""
    return _FORMULA.sub(_spoken_formula, caption)


def _cardinal(text: str) -> str:
    """Unambiguous Mandarin cardinal spelling for a four-digit group."""
    result = ''
    for index, digit in enumerate(text):
        power = len(text) - index - 1
        if digit != '0':
            prefix = '' if digit == '1' and power == 1 and not result else _NUMERAL[int(digit)]
            result += prefix + ('', '十', '百', '千')[power]
        elif result and not result.endswith('零'):
            result += '零'
    return result.rstrip('零') or '零'


def _pronounce_number(raw: str) -> str:
    integer, point, fraction = raw.partition('.')
    if len(integer) > 4 or (len(integer) > 1 and integer.startswith('0')):
        return raw
    return _cardinal(integer) + ('点' + ''.join(_NUMERAL[int(ch)] for ch in fraction) if point else '')


def clear_formula_text(caption: str) -> str:
    """Pronounce complete per-mille multipliers in exact decimal form on the sole retry."""
    spoken = _FORMULA.sub(lambda match: _spoken_formula(match, clear=True), caption)
    if spoken == caption:
        return caption

    # Leave identifiers, dates and unrelated numeric tokens untouched.
    target = rf'(?<![A-Za-z0-9.]){_NUMBER}(?=万|亿|元)|(?<=百分之){_NUMBER}|(?<=千分之){_NUMBER}'
    explicit = re.sub(target, lambda match: _pronounce_number(match.group()), spoken)
    return explicit if explicit.endswith(('。', '！', '？')) else explicit + '。'


def _number_pattern(text: str) -> str:
    integer, dot, fraction = text.partition('.')
    # Identifier-like/large strings can still match verbatim or digit by digit.
    alternatives = [integer, ''.join(_NUMERAL[int(ch)] for ch in integer)]
    if len(integer) <= 4 and (integer == '0' or not integer.startswith('0')):
        alternatives.append(_cardinal(integer))
    pattern = '(?:' + '|'.join(re.escape(s) for s in dict.fromkeys(alternatives)) + ')'
    if dot:
        digits = ''.join(f'(?:{ch}|{_NUMERAL[int(ch)]})' for ch in fraction)
        pattern += '[点.]' + digits
    return pattern


def _amount_pattern(number: str, unit: str, sign: str = '') -> str:
    value = _number_pattern(number) + re.escape(unit)
    if sign:
        symbol = '[%％]' if sign != '‰' else '‰'
        # ASR may write the same spoken denominator as Han text or Arabic digits.
        denominator = '(?:一?千|1000)' if sign == '‰' else '(?:一?百|100)'
        return '(?:' + value + symbol + '|' + denominator + '分之' + value + ')'
    return value


def _amount_atom(literal: str) -> str:
    match = _OTHER_AMOUNT.fullmatch(literal)
    return _amount_pattern(*match.groups())


def _protected_groups(caption: str, *, decimal_retry: bool, decimal_only: bool):
    offset = 0
    for formula in _FORMULA.finditer(caption):
        for amount in _OTHER_AMOUNT.finditer(caption, offset, formula.start()):
            yield amount.span(), [(amount.group(), _amount_pattern(*amount.groups()))]
        left, op, rate, sign, equals, result = formula.groups()
        rate_pattern = _amount_pattern(rate, '', sign)
        if (decimal_retry or decimal_only) and op == '×' and sign == '‰':
            literal = _number_pattern(_decimal_multiplier(rate))
            rate_pattern = literal if decimal_only else '(?:' + rate_pattern + '|' + literal + ')'
        yield formula.span(), [
            (left, _amount_atom(left)), (op, f'(?:{op}|{_OP_WORDS[op]})'),
            (rate + sign, rate_pattern), (equals, '(?:等于|[＝=])'),
            (result, _amount_atom(result)),
        ]
        offset = formula.end()
    for amount in _OTHER_AMOUNT.finditer(caption, offset):
        yield amount.span(), [(amount.group(), _amount_pattern(*amount.groups()))]


# A bare scale character in a prose gap can be a homophone (损益 → 损亿).
# A number, money-unit phrase, rate sign or extra negation remains material.
_CRITICAL_IN_GAP = re.compile(
    r'[0-9零〇一二两三四五六七八九十][0-9零〇一二两三四五六七八九十百千万亿点]*'
    r'|[百千万亿](?=[十百千万亿元]|分之)|(?<=[数几近上逾约超达])[百千万亿]'
    r'|[%％‰×÷=＝负不未无非]'
)


def project_formula_tokens(caption: str, tokens, *, rejection=None, decimal_retry: bool = False,
                           decimal_only: bool = False):
    """Return acoustic tokens with proven numeric spellings mapped to display, or None."""
    from .dialogue_alignment import _extract_token_fields
    chars = []
    for token in tokens:
        word, start, end, confidence = _extract_token_fields(token)
        if end <= start or not word:
            continue
        width = (end - start) / len(word)
        for i, ch in enumerate(word):
            if ch.isspace() or ch in '，,。：:；;、！？!?“”‘’—':
                continue
            chars.append(dict(word=ch, start=start + i * width, end=start + (i + 1) * width,
                              probability=confidence))
    heard = ''.join(ch['word'] for ch in chars)
    out = []
    cursor = source_cursor = 0
    def mark(reason, expected, offset):
        # Only consulted by local failure diagnostics. Keep at most twelve
        # acoustically timed characters, never a whole narration in the log.
        if rejection is not None:
            window = chars[max(0, offset - 4):offset + 8]
            rejection.update(reason=reason, expected=expected[:32],
                             window=[{k: w[k] for k in ('word', 'start', 'end')} for w in window])

    def gap_matches(start, end, source_gap):
        spoken_gap = heard[start:end]
        expected = _CRITICAL_IN_GAP.findall(source_gap)
        observed = _CRITICAL_IN_GAP.findall(spoken_gap)
        if expected == observed:
            return True
        if rejection is not None:
            i = next((i for i, (x, y) in enumerate(zip(expected, observed)) if x != y),
                     min(len(expected), len(observed)))
            spans = list(_CRITICAL_IN_GAP.finditer(spoken_gap))
            mark('critical_gap', expected[i] if i < len(expected) else '',
                 start + spans[i].start() if i < len(spans) else end)
        return False

    for (source_start, source_end), group in _protected_groups(caption, decimal_retry=decimal_retry, decimal_only=decimal_only):
        # The signs and both operands have to be consecutive in the acoustic tape.
        left = r'(?<![0-9零〇一二三四五六七八九十百千万亿点.负])'
        last = group[-1][0]
        right = r'(?![万亿元%％‰])' if last.endswith(('万','亿','元')) else r'(?![0-9零〇一二三四五六七八九十百千万亿点.%％‰])'
        pattern = left + ''.join('(' + expr + ')' for _, expr in group) + right
        match = re.search(pattern, heard[cursor:])
        if match is None:
            if rejection is not None:
                # Match successively longer complete prefixes using the same
                # grammar to locate the first unverified amount or operator.
                prefix = left
                offset = cursor
                for display, expression in group:
                    prefix += '(' + expression + ')'
                    partial = re.search(prefix, heard[cursor:])
                    if partial is None:
                        break
                    offset = cursor + partial.end()
                mark('protected_group', display, offset)
            return None
        first = cursor + match.start()
        # A correct repetition must not conceal an earlier contrary value or
        # an unexpected negation. Compare critical symbols in each intervening gap.
        if not gap_matches(cursor, first, caption[source_cursor:source_start]):
            return None
        out.extend(chars[cursor:first])
        for i, (display, _) in enumerate(group, 1):
            a, b = (cursor + n for n in match.span(i))
            span = chars[a:b]
            out.append(dict(word=display, start=span[0]['start'], end=span[-1]['end'],
                            probability=min(ch['probability'] for ch in span)))
        cursor += match.end()
        source_cursor = source_end
    if not gap_matches(cursor, len(heard), caption[source_cursor:]):
        return None
    return out + chars[cursor:]
