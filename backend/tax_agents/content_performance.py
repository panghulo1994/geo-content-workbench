"""Read-only, evidence-bounded content performance audit.

API: summarize_snapshots(records), compare_snapshots(before, after),
select_recent_growth(summary, since=..., until=..., limit=10).
CLI: PYTHONPATH=backend python -m tax_agents.content_performance
     --input daily1.json --input daily2.json --output audit.json
Only the optional output is written; inputs and production stores are untouched.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from .work_identity import (
    canonical_platform, derive_public_work_url, extract_work_id,
    normalize_public_work_url,
)

_TZ = timezone(timedelta(hours=8))
_TYPE_ALIASES = {'article': '文章', 'long_form': '文章', 'long': '文章', '长文': '文章',
                 'micro_headline': '微头条', 'micro': '微头条', 'video': '视频',
                 'graphic': '图文', 'image': '图文', 'note': '图文'}
OBSERVED_METRIC_FIELDS = ('exposure', 'reads', 'likes', 'comments', 'shares', 'collects',
                          'fans_gain', 'finish_rate', 'click_rate', 'revenue')
_RATE_FIELDS = frozenset({'finish_rate', 'click_rate'})
_CREATION_SOURCES = frozenset({'t0_creation_agent', 't0_baseline_autogen'})


def _number(value):
    if value is None or isinstance(value, bool) or str(value).strip() == '':
        return None
    try:
        n = Decimal(str(value))
        return int(n) if n.is_finite() and n >= 0 and n == n.to_integral_value() else None
    except (InvalidOperation, ValueError):
        return None


def normalize_observed_metrics(mapping) -> dict:
    """Normalize stated observations only; missing/invalid values remain None.

    Counts retain the historical integer-valued numeric-string convention.
    Rates are bounded to [0, 1]; revenue has no inferred currency or unit.
    No rate, counter or revenue is calculated from another field.
    """
    source = mapping if isinstance(mapping, Mapping) else {}
    normalized = {}
    for field in OBSERVED_METRIC_FIELDS:
        value = source.get(field)
        if field not in _RATE_FIELDS and field != 'revenue':
            normalized[field] = _number(value)
            continue
        number = None
        if value is not None and not isinstance(value, bool) and str(value).strip():
            try:
                decimal = Decimal(str(value))
                if decimal.is_finite() and decimal >= 0 and (field not in _RATE_FIELDS or decimal <= 1):
                    candidate = float(decimal)
                    if math.isfinite(candidate):
                        number = candidate
            except (InvalidOperation, ValueError, OverflowError):
                pass
        normalized[field] = number
    return normalized


def _time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        # The warehouse's historical naive timestamps are China local time.
        return parsed.replace(tzinfo=_TZ) if parsed.tzinfo is None else parsed.astimezone(_TZ)
    except (ValueError, TypeError):
        return None


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _normalize(record, index):
    meta, metrics, snapshot = (_mapping(record.get(k)) for k in ('meta', 'metrics', 'snapshot'))
    if (str(snapshot.get('source') or '').strip().lower() in _CREATION_SOURCES
            or record.get('metrics_type') == 't0_initial_baseline'):
        return None, {'index': index, 'reason': 'creation_placeholder',
                      'platform': canonical_platform(meta.get('platform'))}
    raw_platform = str(meta.get('platform') or '').strip()
    platform = canonical_platform(raw_platform)
    extra = _mapping(_mapping(record.get('platform_extra')).get(platform))
    payload = {**extra, **meta}
    direct_url = next((clean for field in ('url', 'work_url', 'share_url', 'article_url')
                       for clean in [normalize_public_work_url(platform, payload.get(field))] if clean), '')
    url = derive_public_work_url(platform, payload)
    stated_id = str(meta.get('work_id') or extra.get('work_id') or '').strip()
    url_id = extract_work_id(platform, url) if url else ''
    # /s?... WeChat has no path id. Require all article-identifying query fields;
    # keep the precise validated URL, never collapse all such works to id "s".
    if platform == 'wechat' and url and urlsplit(url).path == '/s':
        query = parse_qs(urlsplit(url).query)
        url_id = ''
        if not all(query.get(k) for k in ('__biz', 'mid', 'idx', 'sn')):
            url = ''
    if stated_id and url_id and stated_id != url_id:
        return None, {'index': index, 'reason': 'identity_conflict', 'platform': platform}
    work_id = url_id
    if not work_id and stated_id:
        derived = derive_public_work_url(platform, {'work_id': stated_id})
        derived_id = extract_work_id(platform, derived)
        if derived_id == stated_id:
            work_id, url = stated_id, url or derived
    identity = (platform, 'id:' + work_id) if work_id else (platform, 'url:' + url) if url else None
    if not platform or not identity:
        return None, {'index': index, 'reason': 'missing_work_identity', 'platform': platform}
    flags = []
    capture_text = str(snapshot.get('recorded_at') or '').strip()
    captured = _time(capture_text) if 'T' in capture_text or ' ' in capture_text else None
    if not captured:
        flags.append('missing_capture_time')
    raw_type = str(meta.get('content_type') or '').strip()
    declared = _TYPE_ALIASES.get(raw_type.lower(), raw_type)
    declared = declared if declared in {'视频', '图文', '文章', '微头条'} else ''
    path = urlsplit(url).path if url else ''
    observed = ''
    if platform == 'douyin':
        observed = '图文' if path.startswith(('/note/', '/article/')) else '视频' if path.startswith('/video/') and direct_url else ''
    elif platform == 'toutiao':
        # /item/ also carries micro posts; only /article/ proves long form.
        observed = '微头条' if path.startswith('/w/') or raw_platform == 'toutiao_micro' else '文章' if path.startswith('/article/') and direct_url else ''
    if declared and observed and declared != observed:
        kind = 'unknown_conflict'
        flags.append('content_type_conflict')
    else:
        kind = declared or observed or 'unknown'
    publish_date = str(meta.get('publish_date') or '').strip()
    raw_publish_time = str(meta.get('publish_time') or '').strip()
    publication_time = _time(raw_publish_time) if 'T' in raw_publish_time or ' ' in raw_publish_time else None
    # A publication date is not a known publication timestamp.
    publish_raw = raw_publish_time if publication_time is not None else ''
    published = publication_time or _time(publish_date)
    precise_publication = publication_time is not None
    age = (captured - published).total_seconds() / 3600 if captured and precise_publication else None
    stated_age = _number(snapshot.get('hours_after_publish'))
    if age is not None and (age < 0 or (stated_age is not None and abs(stated_age - age) > 1.1)):
        flags.append('publication_age_conflict')
        age = None
    elif captured and published and stated_age is not None and not precise_publication:
        if (captured - timedelta(hours=stated_age)).date() != published.date():
            flags.append('publication_age_conflict')
    observed_metrics = normalize_observed_metrics(metrics)
    reads = observed_metrics['reads']
    if reads is None:
        flags.append('missing_or_invalid_reads')
    return {'identity': identity, 'platform': platform, 'work_id': work_id, 'url': url,
            'topic': str(meta.get('title') or '').strip()[:80], 'content_type': kind,
            'reads_cumulative': reads, 'likes': observed_metrics['likes'],
            'metrics': observed_metrics, 'publish_date': publish_date,
            'publish_time': publish_raw, 'captured_at': captured.isoformat() if captured else '',
            'age_hours': age, 'quality_flags': flags, '_time': captured}, None


def summarize_snapshots(records: list[dict]) -> dict:
    """Separate latest cumulative counters from adjacent same-work increments.

    Cohorts are platform × observed content form. Totals are sampled works only,
    never account growth. Negative/unknown/conflicting deltas are null, with the
    raw negative difference retained for diagnosis. No exposure-to-reads fallback.
    """
    grouped, rejected = defaultdict(list), []
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            rejected.append({'index': index, 'reason': 'invalid_record'})
            continue
        normalized, rejection = _normalize(record, index)
        if rejection:
            rejected.append(rejection)
        else:
            grouped[normalized['identity']].append(normalized)
    works, intervals = [], []
    for identity, rows in sorted(grouped.items()):
        flags = set(f for row in rows for f in row['quality_flags'])
        kinds = {row['content_type'] for row in rows if row['content_type'] != 'unknown'}
        if len(kinds) > 1:
            flags.add('content_type_conflict')
        # Different offsets for the same publication instant are equivalent.
        # Date-only metadata can corroborate a day, never manufacture a time.
        precise = {_time(row['publish_time']) for row in rows if row['publish_time']}
        pub_dates = {parsed.date() for row in rows
                     for value in (row['publish_time'], row['publish_date'])
                     if (parsed := _time(value)) is not None}
        if len(pub_dates) > 1 or len(precise) > 1:
            flags.add('publication_time_conflict')
        captures = defaultdict(list)
        unknown_time = []
        for row in rows:
            (captures[row['captured_at']] if row['_time'] else unknown_time).append(row)
        snapshots = []
        for capture, batch in sorted(captures.items(), key=lambda item: item[1][0]['_time']):
            snap = dict(batch[0])
            snap['metrics'] = dict(snap['metrics'])
            point_flags = {flag for row in batch for flag in row['quality_flags']}
            point_flags.update(flags & {'content_type_conflict', 'publication_time_conflict'})
            if len(batch) > 1:
                point_flags.add('duplicate_capture')
                for field in OBSERVED_METRIC_FIELDS:
                    if len({row['metrics'][field] for row in batch}) > 1:
                        snap['metrics'][field] = None
                        point_flags.add(f'conflicting_{field}_capture')
                        if field == 'reads':
                            point_flags.add('conflicting_capture')
            snap['reads_cumulative'] = snap['metrics']['reads']
            snap['likes'] = snap['metrics']['likes']
            snap['quality_flags'] = sorted(point_flags)
            if 'publication_time_conflict' in point_flags:
                snap['age_hours'] = None
            flags.update(point_flags)
            snapshots.append(snap)
        latest = dict(snapshots[-1] if snapshots else unknown_time[-1])
        if 'content_type_conflict' in flags:
            latest['content_type'] = 'unknown_conflict'
        if flags & {'publication_age_conflict', 'publication_time_conflict'}:
            latest['age_hours'] = None
        work_intervals = []
        for previous, current in zip(snapshots, snapshots[1:]):
            interval_flags = set(previous['quality_flags'] + current['quality_flags'])
            interval_flags.update(flags & {'content_type_conflict', 'publication_time_conflict'})
            before, after = previous['reads_cumulative'], current['reads_cumulative']
            raw_delta = after - before if before is not None and after is not None else None
            delta = raw_delta
            if raw_delta is not None and raw_delta < 0:
                interval_flags.add('negative_delta')
                delta = None
            if interval_flags & {'conflicting_capture', 'content_type_conflict', 'publication_time_conflict'}:
                delta = None
            interval = {'platform': latest['platform'], 'work_id': latest['work_id'], 'url': latest['url'],
                        'identity': list(identity), 'content_type': latest['content_type'],
                        'start': previous['captured_at'], 'end': current['captured_at'],
                        'elapsed_hours': (current['_time'] - previous['_time']).total_seconds() / 3600,
                        'reads_increment': delta, 'raw_reads_delta': raw_delta,
                        'quality_flags': sorted(interval_flags)}
            work_intervals.append(interval)
            intervals.append(interval)
        latest.pop('_time', None)
        latest['identity'] = list(identity)
        latest['reads_increment'] = work_intervals[-1]['reads_increment'] if work_intervals else None
        latest['latest_interval'] = work_intervals[-1] if work_intervals else None
        latest['snapshot_count'] = len(snapshots)
        latest['quality_flags'] = sorted(flags | {f for i in work_intervals for f in i['quality_flags']})
        latest['snapshots'] = [
            {'captured_at': snap['captured_at'], 'metrics': dict(snap['metrics']),
             'age_hours': snap['age_hours'], 'publish_time': snap['publish_time'],
             'quality_flags': list(snap['quality_flags'])}
            for snap in snapshots
        ]
        latest['observation_window'] = {
            'start': snapshots[0]['captured_at'] if snapshots else None,
            'end': snapshots[-1]['captured_at'] if snapshots else None,
            'elapsed_hours': ((snapshots[-1]['_time'] - snapshots[0]['_time']).total_seconds() / 3600
                              if snapshots else None),
            'observation_count': len(snapshots),
            'kind': ('multiple_snapshots' if len(snapshots) > 1 else
                     'single_snapshot' if snapshots else 'unavailable'),
        }
        works.append(latest)
    cohorts = defaultdict(list)
    for work in works:
        cohorts[(work['platform'], work['content_type'])].append(work)
    totals = []
    for (platform, kind), members in sorted(cohorts.items()):
        values = [w['reads_cumulative'] for w in members if w['reads_cumulative'] is not None]
        totals.append({'platform': platform, 'content_type': kind, 'sample_work_count': len(members),
                       'known_reads_count': len(values), 'sample_reads_cumulative': sum(values) if values else None,
                       'scope': 'sampled_latest_cumulative_only'})
    return {'schema_version': 1, 'scope': 'sampled_works_only', 'input_count': len(records),
            'works': works, 'intervals': intervals, 'rejected': rejected, 'cohort_totals': totals}


def compare_snapshots(before_records: list[dict], after_records: list[dict]) -> dict:
    """Compare each side's latest real observation; page changes remain unmatched."""
    before, after = summarize_snapshots(before_records), summarize_snapshots(after_records)
    b = {tuple(w['identity']): w for w in before['works']}
    a = {tuple(w['identity']): w for w in after['works']}
    matched = []
    for identity in sorted(b.keys() & a.keys()):
        left, right = b[identity], a[identity]
        flags = set(left['quality_flags'] + right['quality_flags'])
        start, end = _time(left['captured_at']), _time(right['captured_at'])
        prior, current = left['reads_cumulative'], right['reads_cumulative']
        raw = current - prior if current is not None and prior is not None else None
        if not start or not end or end <= start:
            flags.add('non_increasing_capture_time')
        if raw is not None and raw < 0:
            flags.add('negative_delta')
        if left['content_type'] != right['content_type']:
            flags.add('content_type_conflict')
        invalid = flags & {'non_increasing_capture_time', 'negative_delta', 'conflicting_capture', 'content_type_conflict', 'publication_time_conflict'}
        matched.append({'identity': list(identity), 'platform': right['platform'], 'work_id': right['work_id'],
                        'content_type': right['content_type'], 'start': left['captured_at'], 'end': right['captured_at'],
                        'elapsed_hours': (end - start).total_seconds() / 3600 if start and end else None,
                        'reads_increment': raw if not invalid else None, 'raw_reads_delta': raw, 'quality_flags': sorted(flags)})
    values = [r['reads_increment'] for r in matched if r['reads_increment'] is not None]
    return {'scope': 'matched_sample_only', 'matched_count': len(matched), 'valid_increment_count': len(values),
            'valid_reads_increment': sum(values) if values else None, 'matched': matched,
            'before_only': [b[k] for k in sorted(b.keys() - a.keys())],
            'after_only': [a[k] for k in sorted(a.keys() - b.keys())],
            'rejected': {'before': before['rejected'], 'after': after['rejected']}}


def select_recent_growth(summary: dict, *, since: datetime, until: datetime, limit: int = 10) -> list[dict]:
    """Rank within platform/form/observation-duration buckets, then interleave.

    Requires the latest platform collection wave and a bounded interval. This is
    measured sample growth, not virality, CTR, causality or same-age performance.
    Duration buckets are one hour wide for intervals >=2h and one minute wide
    below 2h. Shorter buckets are visited first; there is no daily-rate estimate
    and bucket order is sampling order, not evidence of superiority across buckets.
    """
    latest_wave = {}
    for work in summary['works']:
        captured = _time(work['captured_at'])
        if captured:
            latest_wave[work['platform']] = max(captured, latest_wave.get(work['platform'], captured))
    cohorts = defaultdict(list)
    for work in summary['works']:
        interval = work['latest_interval']
        if not interval or work['reads_increment'] is None or work['reads_increment'] <= 0 or not work['topic']:
            continue
        start, end = _time(interval['start']), _time(interval['end'])
        # A collection wave can span minutes; a disappeared old page is excluded.
        if not (start and end and since <= start < end <= until) or (latest_wave[work['platform']] - end).total_seconds() > 3600:
            continue
        if work['content_type'] in {'unknown', 'unknown_conflict'} or set(work['quality_flags']) & {'publication_age_conflict', 'publication_time_conflict'}:
            continue
        elapsed = interval['elapsed_hours']
        bucket_width_minutes = 60 if elapsed >= 2 else 1
        lower_minutes = math.floor(elapsed * 60 / bucket_width_minutes) * bucket_width_minutes
        cohorts[(work['platform'], work['content_type'], lower_minutes, bucket_width_minutes)].append(work)
    for members in cohorts.values():
        members.sort(key=lambda w: (-w['reads_increment'], tuple(w['identity'])))
    result = []
    while any(cohorts.values()) and len(result) < max(0, limit):
        for cohort in sorted(cohorts):
            if not cohorts[cohort] or len(result) >= limit:
                continue
            work = cohorts[cohort].pop(0)
            _, _, lower_minutes, width_minutes = cohort
            result.append({k: work[k] for k in ('topic', 'platform', 'work_id', 'url', 'content_type', 'likes', 'publish_date', 'publish_time', 'captured_at', 'age_hours', 'reads_increment', 'quality_flags')} | {
                'reads': work['reads_cumulative'], 'reads_cumulative': work['reads_cumulative'],
                'growth_evidence': work['latest_interval'], 'signal': 'measured_sample_growth',
                'comparison_scope': 'within_platform_content_type_and_observation_duration_bucket_only',
                'observation_duration_bucket': {'lower_hours': lower_minutes / 60,
                                                'upper_hours_exclusive': (lower_minutes + width_minutes) / 60},
                'bucket_selection_order': 'interleave_shorter_buckets_first_not_cross_bucket_performance_rank',
                'same_age_comparison': False})
    return result


_TITLE_FEATURES = (
    ('含数字', re.compile(r'\d')),
    ('含疑问句', re.compile(r'[？?]|怎么|如何|为什么|为啥')),
    ('含警示词', re.compile(r'注意|警惕|紧急|马上|立刻|千万|务必|新规|重磅|别|不要')),
)


def title_feature_evidence(summary: dict, *, min_per_side: int = 5, limit: int = 6) -> list[dict]:
    """Observed title-feature vs click-rate association inside one platform x form.

    A group is emitted only when BOTH sides (title has / lacks the feature) have at
    least ``min_per_side`` distinct works carrying a platform-stated ``click_rate``.
    No click rate is derived from reads/exposure, mixed platforms or forms are never
    pooled, and publication age is NOT controlled (``same_age_comparison`` is False),
    so this is a weak association hint, never a causal or ranking claim. Works with
    unknown/conflicting form or time/age conflicts are excluded.
    """
    cohorts = defaultdict(list)
    for work in summary.get('works', []):
        rate = (work.get('metrics') or {}).get('click_rate')
        if rate is None or not work.get('topic') or work['content_type'] in {'unknown', 'unknown_conflict'}:
            continue
        if set(work['quality_flags']) & {'publication_age_conflict', 'publication_time_conflict', 'content_type_conflict'}:
            continue
        cohorts[(work['platform'], work['content_type'])].append(work)
    result = []
    for (platform, kind), members in sorted(cohorts.items()):
        for feature, pattern in _TITLE_FEATURES:
            with_feature = [w for w in members if pattern.search(w['topic'])]
            without_feature = [w for w in members if not pattern.search(w['topic'])]
            if len(with_feature) < min_per_side or len(without_feature) < min_per_side:
                continue
            mean = lambda items: round(sum(w['metrics']['click_rate'] for w in items) / len(items), 4)
            result.append({
                'platform': platform, 'content_type': kind, 'feature': feature,
                'n_with': len(with_feature), 'n_without': len(without_feature),
                'mean_click_rate_with': mean(with_feature), 'mean_click_rate_without': mean(without_feature),
                'evidence_refs': [{'platform': platform, 'work_id': w['work_id'] or w['url']}
                                  for w in sorted(with_feature + without_feature,
                                                  key=lambda w: (w['work_id'], w['url']))],
                'comparison_scope': 'within_platform_and_content_type_only',
                'same_age_comparison': False,
            })
    result.sort(key=lambda item: (-abs(item['mean_click_rate_with'] - item['mean_click_rate_without']),
                                  item['platform'], item['content_type'], item['feature']))
    return result[:max(0, limit)]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', action='append', required=True, type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    records = []
    for path in args.input:
        document = json.loads(path.read_text(encoding='utf-8-sig'))
        records.extend(document if isinstance(document, list) else document.get('records', []))
    output = json.dumps(summarize_snapshots(records), ensure_ascii=False, indent=2)
    if args.output:
        if args.output.resolve() in {path.resolve() for path in args.input}:
            parser.error('output must differ from every input')
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + '\n', encoding='utf-8')
    else:
        print(output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
