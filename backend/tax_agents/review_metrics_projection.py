"""Pure, task-bound projection for automatic review inputs.

Historical creation artifacts remain in the ledger. Observed input is rebuilt
from an empty metric skeleton, so T0 counters, windows and human corrections
cannot leak from an older artifact into a later automatic review.
"""
from __future__ import annotations

import hashlib
import json

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone

from .work_identity import canonical_platform, content_type_for_work, normalize_public_work_url
from .content_performance import normalize_observed_metrics, summarize_snapshots
from .observed_platform_metrics import merge_observed_metrics


def resolve_review_identities(task: Mapping, confirmation: Mapping) -> tuple[dict, list]:
    """Resolve confirmed target forms without assigning one work to two forms."""
    if isinstance(confirmation.get('content'), Mapping):
        confirmation = confirmation['content']
    published = confirmation.get('published_works')
    if confirmation.get('confirmed') is not True or not isinstance(published, Mapping):
        return {}, []
    targets = task.get('target_platforms') or list(published)
    targets = list(dict.fromkeys(p for p in targets if isinstance(p, str) and p.strip()))
    identities, invalid, assigned = {}, [], {}
    for platform in targets:
        source = platform if platform in published else None
        if source is None:
            candidates = [p for p in published if canonical_platform(p) == canonical_platform(platform)]
            forms = [p for p in targets if canonical_platform(p) == canonical_platform(platform)]
            if len(candidates) == 1 and len(forms) == 1:
                source = candidates[0]
            elif candidates and any(p not in targets for p in candidates):
                invalid.append(platform)
        if source is None:
            continue
        item = published[source]
        if not isinstance(item, Mapping):
            invalid.append(platform)
            continue
        explicit_url = item.get('work_url')
        if explicit_url and not normalize_public_work_url(platform, explicit_url):
            invalid.append(platform)
            continue
        summary = summarize_snapshots([{'meta': {**item, 'platform': platform}}])
        if not summary['works']:
            invalid.append(platform)
            continue
        work = summary['works'][0]
        identity = tuple(work['identity'])
        if identity in assigned:
            previous = assigned[identity]
            identities.pop(previous, None)
            invalid.extend(p for p in (previous, platform) if p not in invalid)
            continue
        assigned[identity] = platform
        identities[platform] = {'work_id': work['work_id'],
            'work_url': item.get('work_url') or work['url']}
    return identities, invalid


def review_metrics_rows(real_metrics: Mapping) -> list[dict]:
    """Adapt already task/confirmed-work-filtered summaries without losing fields."""
    result = []
    works = real_metrics.get('results') if isinstance(real_metrics, Mapping) else None
    if not isinstance(works, Sequence) or isinstance(works, (str, bytes)):
        return result
    for work in works:
        if not isinstance(work, Mapping):
            continue
        values = work.get('metrics')
        if not isinstance(values, Mapping):
            # Compatibility for old pure-summary fixtures/callers. Missing
            # fields stay missing; no creation artifact participates here.
            values = {'reads': work.get('reads_cumulative'), 'likes': work.get('likes')}
        metrics = normalize_observed_metrics(values)
        snapshots = []
        for snapshot in work.get('snapshots') or []:
            if not isinstance(snapshot, Mapping):
                continue
            snapshots.append({
                'captured_at': snapshot.get('captured_at'),
                'metrics': normalize_observed_metrics(snapshot.get('metrics') or {}),
                'age_hours': snapshot.get('age_hours'),
                'publish_time': snapshot.get('publish_time') or None,
                'quality_flags': deepcopy(snapshot.get('quality_flags') or []),
            })
        result.append({
            'platform': canonical_platform(work.get('platform')),
            'work_id': str(work.get('work_id') or ''),
            'work_url': str(work.get('url') or ''),
            'recorded_at': work.get('captured_at') or '',
            'metrics': metrics, 'content_type': work.get('content_type'),
            'publish_time': work.get('publish_time') or None,
            'hours_after_publish': work.get('age_hours'),
            'reads_increment': work.get('reads_increment'),
            'latest_interval': deepcopy(work.get('latest_interval')),
            'quality_flags': deepcopy(work.get('quality_flags') or []),
            'snapshots': snapshots,
            'observation_window': deepcopy(work.get('observation_window')),
        })
    return result


def build_review_metrics_payload(task: Mapping, identities: Mapping, rows: Sequence,
                                 *, source: str) -> dict:
    """Construct a fresh platform_metrics payload, never an overlay of old T0."""
    platforms = list(dict.fromkeys(p for p in task.get('target_platforms') or []
                                  if isinstance(p, str) and p.strip()))
    identities, _ = resolve_review_identities({'target_platforms': platforms},
        {'confirmed': True, 'published_works': {
            key: value for key, value in identities.items() if key in platforms}})
    empty = normalize_observed_metrics({})
    skeleton = {}
    for platform in platforms:
        identity = identities.get(platform)
        confirmed = isinstance(identity, Mapping)
        identity = identity if confirmed else {}
        skeleton[platform] = {
            **deepcopy(empty), 'views': None, 'metrics': deepcopy(empty),
            'work_id': identity.get('work_id') or None,
            'work_url': identity.get('work_url') or None,
            'content_type': content_type_for_work(platform, identity.get('work_url') or ''),
            'publication_confirmed': confirmed, 'observation': 'unavailable',
            'status': 'published_unobserved' if confirmed else 'publication_unconfirmed',
            'publish_time': None, 'hours_after_publish': None,
            'reads_cumulative': None, 'reads_increment': None,
            'snapshots': [], 'latest_interval': None,
            'observation_window': {'start': None, 'end': None, 'elapsed_hours': None,
                                   'observation_count': 0, 'kind': 'unavailable'},
        }
    base = {'metrics_type': 'pending_verification', 'platforms': skeleton,
            'summary': {'total_platforms': len(platforms)}}
    accepted_rows, form_conflicts = [], set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        conflicts = []
        for platform, identity in identities.items():
            same_platform = canonical_platform(platform) == canonical_platform(row.get('platform'))
            same_work = (identity.get('work_id') and identity['work_id'] == row.get('work_id')) or (
                identity.get('work_url') and normalize_public_work_url(platform, identity['work_url'])
                == normalize_public_work_url(platform, row.get('work_url')))
            expected, actual = skeleton[platform]['content_type'], row.get('content_type')
            # An article-oriented platform default does not prove a work's
            # form (e.g. Baijiahao /s also carries image posts). Only explicit
            # target forms and unambiguous video/note URLs constrain it here.
            proven_form = platform in {'toutiao_long', 'toutiao_micro'} or (
                canonical_platform(platform) == 'douyin' and any(
                    marker in str(identity.get('work_url') or '')
                    for marker in ('/video/', '/note/', '/article/')))
            known_mismatch = (expected in {'文章', '微头条', '视频', '图文'}
                and actual in {'文章', '微头条', '视频', '图文'} and expected != actual)
            if (proven_form and same_platform and same_work and (known_mismatch
                    or actual == 'unknown_conflict'
                    or 'content_type_conflict' in (row.get('quality_flags') or []))):
                conflicts.append(platform)
        if conflicts:
            form_conflicts.update(conflicts)
        else:
            accepted_rows.append(row)
    merged = merge_observed_metrics(base, accepted_rows, work_identities=identities)
    observed, unobserved, unconfirmed = [], [], []
    for platform, item in merged['platforms'].items():
        confirmed = platform in identities
        item['publication_confirmed'] = confirmed
        if confirmed and item.get('observation') == 'observed':
            observed.append(platform)
            item['metrics'] = normalize_observed_metrics(item)
            item['reads_cumulative'] = item['metrics']['reads']
            item['status'] = 'published_observed'
            item['publish_time'] = item.get('publish_time') or None
            for snapshot in item.get('snapshots') or []:
                snapshot['publish_time'] = snapshot.get('publish_time') or None
            item['views'] = (item['metrics']['reads']
                             if item.get('content_type') == '视频'
                             and canonical_platform(platform) in {'douyin', 'bilibili', 'kuaishou', 'shipinhao'}
                             else None)
        else:
            # Missing samples and unconfirmed targets never inherit historical
            # workflow counters (including comments=1) or stale observations.
            item.update(deepcopy(skeleton[platform]))
            if platform in form_conflicts:
                item['quality_flags'] = ['content_type_conflict']
            (unobserved if confirmed else unconfirmed).append(platform)
    summary = merged.setdefault('summary', {})
    summary.update(
        observed_platforms=sorted(observed), unobserved_platforms=sorted(unobserved),
        unconfirmed_target_platforms=sorted(unconfirmed),
        publication_confirmed_platforms=sorted(identities),
        confirmed_work_count=len(identities), observed_work_count=len(observed),
        real_observation_count=sum(
            item.get('observation_window', {}).get('observation_count', 0)
            for key, item in merged['platforms'].items() if key in observed),
    )
    summary.setdefault('observation_window', {'start': None, 'end': None,
        'elapsed_hours': None, 'observation_count': 0, 'kind': 'unavailable'})
    merged.update(task_id=task['task_id'], title=task.get('title') or '',
        target_platforms=platforms, platform_works=deepcopy(dict(identities)),
        timestamp=datetime.now(timezone.utc).isoformat(), sync_source=source)
    return merged


def _sample_key_parts(key: str) -> tuple[tuple, str]:
    """Split a sample key back into its work identity and normalized capture time."""
    parts = json.loads(key)
    return tuple(parts[:-1]), parts[-1]


def _sample_instant(value) -> datetime | None:
    """Parse one declared timestamp; ambiguous or naive values stay unusable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _normalized_instant(value) -> str | None:
    parsed = _sample_instant(value)
    return parsed.isoformat() if parsed is not None else None


def _conflicting_flags(flags) -> list[str]:
    """Flags that make one capture point unusable as a comparable sample."""
    return sorted(str(flag) for flag in (flags or [])
        if str(flag).startswith('conflicting_')
        or str(flag) == 'content_type_conflict')


def _observed_sample_map(payload, *, strict_latest: bool = True) -> dict:
    """Map each observed capture point to its normalized values.

    Every snapshot becomes a sample, so the digest covers the full consumed
    history rather than only the latest row. Comparability is decided per exact
    capture point: the platform-level flag list aggregates the whole history,
    so an old duplicate or conflict must not invalidate a clean later sample.
    Identical repeated captures keep their values and stay comparable.
    """
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise TypeError('sample payload is not a mapping')
    platforms = payload.get('platforms')
    if platforms is None:
        return {}
    if not isinstance(platforms, Mapping):
        raise TypeError('sample platforms is not a mapping')
    samples = {}
    for platform, item in platforms.items():
        if not isinstance(item, Mapping):
            raise TypeError('observed sample entry is not a mapping')
        if item.get('observation') != 'observed':
            continue
        summary = summarize_snapshots([{'meta': {'platform': platform,
            'work_id': item.get('work_id'), 'work_url': item.get('work_url')}}])
        works = summary.get('works') or []
        if summary.get('rejected') or len(works) != 1:
            raise ValueError('observed sample identity is not unique')
        identity = list(works[0]['identity'])
        observed_at = _normalized_instant(item.get('observed_at'))
        if observed_at is None:
            raise ValueError('observed sample has no capture time')
        points = []
        snapshots = item.get('snapshots')
        if isinstance(snapshots, Sequence) and not isinstance(snapshots, (str, bytes)):
            for snapshot in snapshots:
                if not isinstance(snapshot, Mapping):
                    continue
                captured = _normalized_instant(snapshot.get('captured_at'))
                if captured is None:
                    continue
                points.append((captured, snapshot.get('metrics') or {},
                               snapshot.get('publish_time'),
                               snapshot.get('quality_flags')))
        if not any(captured == observed_at for captured, *_ in points):
            # Compatibility for callers/fixtures that declare the sample only
            # at the platform level; its flags are that single point's flags.
            points.append((observed_at, item.get('metrics') or item,
                           item.get('publish_time'), item.get('quality_flags')))
        for captured, values, published, flags in points:
            if strict_latest and captured == observed_at and _conflicting_flags(flags):
                raise ValueError('latest observed capture carries conflicting flags')
            key = json.dumps([*identity, captured], ensure_ascii=False, separators=(',', ':'))
            normalized_published = _normalized_instant(published)
            value = {'metrics': normalize_observed_metrics(values),
                     'content_type': item.get('content_type'),
                     'publish_time': normalized_published or None}
            if key in samples and samples[key] != value:
                raise ValueError('duplicate sample key carries different values')
            samples[key] = value
    return samples


def _classify_review_samples(prior: dict, conflicts: set, current) -> dict:
    """Classify current samples against a merged consumed baseline."""
    try:
        samples = _observed_sample_map(current)
    except (TypeError, ValueError):
        return {'state': 'invalid', 'reason': 'invalid_current_payload',
                'digest': None, 'sample_count': None}
    try:
        digest = hashlib.sha256(json.dumps(sorted(samples.items()), sort_keys=True,
            ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    except (TypeError, ValueError):
        return {'state': 'invalid', 'reason': 'invalid_current_payload',
                'digest': None, 'sample_count': None}
    result = {'digest': digest, 'sample_count': len(samples)}
    if not samples:
        return {**result, 'state': 'none'}
    for key, value in samples.items():
        if key in conflicts:
            return {**result, 'state': 'conflict'}
        if key in prior and prior[key] != value:
            return {**result, 'state': 'conflict'}
    prior_latest = {}
    for key in prior:
        identity, observed_at = _sample_key_parts(key)
        if identity not in prior_latest or observed_at > prior_latest[identity]:
            prior_latest[identity] = observed_at
    for key in samples:
        if key in prior:
            continue
        identity, observed_at = _sample_key_parts(key)
        if identity in prior_latest and observed_at <= prior_latest[identity]:
            return {**result, 'state': 'invalid', 'reason': 'stale_capture'}
    return {**result, 'state': 'consumed' if samples.keys() <= prior.keys() else 'new'}


def _merge_consumed_samples(payloads: Sequence) -> tuple[dict, set]:
    """Merge every successfully consumed payload into one baseline."""
    prior, conflicts = {}, set()
    for payload in payloads:
        if payload is None:
            continue
        try:
            samples = _observed_sample_map(payload, strict_latest=False)
        except (TypeError, ValueError) as error:
            raise ValueError('invalid consumed sample payload') from error
        for key, value in samples.items():
            if key in prior and prior[key] != value:
                conflicts.add(key)
                continue
            prior.setdefault(key, value)
    return prior, conflicts


def review_sample_history_state(payloads: Sequence, current) -> dict:
    """Classify current samples against every successful review consumption.

    The active metrics artifact may already hold a newer, unconsumed pending
    sample set; it must not erase the success baseline. Unreadable consumed
    payloads are reported as invalid rather than silently treated as a first
    observation. Failed, blocked and pending runs never enter the history.
    """
    try:
        prior, conflicts = _merge_consumed_samples(payloads or [])
    except (TypeError, ValueError):
        return {'state': 'invalid', 'reason': 'invalid_previous_payload',
                'digest': None, 'sample_count': None}
    return _classify_review_samples(prior, conflicts, current)


def review_sample_state(previous: Mapping | None, current: Mapping | None) -> dict:
    """Classify a review payload's observed samples against the previous payload.

    An unreadable prior payload is reported as invalid, never silently treated
    as a first observation. Timestamps are compared as normalized UTC strings.
    """
    try:
        prior = _observed_sample_map(previous, strict_latest=False)
    except (TypeError, ValueError):
        return {'state': 'invalid', 'reason': 'invalid_previous_payload',
                'digest': None, 'sample_count': None}
    return _classify_review_samples(prior, set(), current)


def project_review_model_inputs(inputs: Mapping, packed: dict, task: Mapping | None) -> dict:
    """Project an automatic review from task-bound observations at the model boundary.

    The ledger artifact and its hash remain historical provenance. Explicit
    manual API inputs have a separate, service-written evidence marker.
    """
    artifact = inputs.get('platform_metrics') or {}
    historical = artifact.get('content') or {}
    extra = packed.get('_enrichment_real_metrics')
    trusted_task = dict(task) if isinstance(task, Mapping) else {
        'task_id': historical.get('task_id') if isinstance(historical, Mapping) else ''}
    task_id = str(trusted_task.get('task_id') or '').strip()
    valid_extra = (isinstance(extra, Mapping) and task_id
                   and extra.get('task_id') == task_id
                   and extra.get('source') == 'data_system'
                   and extra.get('scope') == 'current_task_confirmed_works_only')
    if not valid_extra:
        packed.pop('_enrichment_real_metrics', None)
        extra = {}
    # In production the orchestrator task defines the target scope. The
    # optional fallback supports pure callers of the input packing helper.
    if not trusted_task.get('target_platforms'):
        trusted_task['target_platforms'] = (
            extra.get('target_platforms') or
            (historical.get('target_platforms') if isinstance(historical, Mapping) else None) or
            list((historical.get('platforms') or {}) if isinstance(historical, Mapping) else {}))
    evidence = artifact.get('evidence') or []
    explicit_manual = any(isinstance(item, Mapping)
        and item.get('source') == 'refresh_performance_review'
        and item.get('input_mode') == 'explicit_metrics' for item in evidence)
    # The service freezes observed samples into the prepared metrics artifact.
    # A second enrichment at execution time must not swap those samples for a
    # different capture set: the successful review's parent stays the artifact
    # whose digest was consumed. Only the service-written evidence marker binds
    # this provenance; the model cannot declare it.
    prepared_observed = (any(isinstance(item, Mapping)
        and item.get('input_mode') == 'observed_provider'
        and item.get('source') in {'refresh_performance_review', 'blocked_review_refresh'}
        for item in evidence)
        and isinstance(historical, Mapping)
        and isinstance(historical.get('review_refresh'), Mapping)
        and bool(task_id)
        and historical.get('task_id') == task_id)
    reference = {'artifact_id': artifact.get('artifact_id'),
                 'content_hash': artifact.get('content_hash')}
    if explicit_manual and isinstance(historical, Mapping):
        payload = deepcopy(dict(historical))
        payload['input_provenance'] = 'explicit_manual_metrics'
    elif prepared_observed:
        payload = deepcopy(dict(historical))
        # Internal authorization/digest bookkeeping stays out of model input;
        # the sample values themselves remain exactly the frozen payload.
        payload.pop('review_refresh', None)
        payload['input_provenance'] = 'service_prepared_observed_samples'
        packed.pop('_enrichment_real_metrics', None)
    else:
        identities, _ = resolve_review_identities(trusted_task,
            packed.get('manual_publish_confirmation') or {})
        payload = build_review_metrics_payload(trusted_task, identities,
            review_metrics_rows(extra), source='automatic_review_model_projection')
    payload['historical_metrics_artifact_reference'] = reference
    packed['platform_metrics'] = payload
    for receipt_key in ('first_comment_receipt', 'first_comment_publish_receipt'):
        receipt = packed.get(receipt_key)
        if isinstance(receipt, Mapping) and isinstance(receipt.get('platform_results'), Mapping):
            projected_receipt = deepcopy(dict(receipt))
            projected_results = dict(projected_receipt['platform_results'])
            for platform, item in list(projected_results.items()):
                if isinstance(item, Mapping) and item.get('status') == 'skipped_by_user' and item.get('confirmed_by'):
                    item_copy = dict(item)
                    item_copy['resolution'] = 'user_manual_completion_declared'
                    if item_copy.get('recommended_action') == 'manual_review':
                        item_copy['recommended_action'] = 'none_resolved_by_user'
                    projected_results[platform] = item_copy
            projected_receipt['platform_results'] = projected_results
            packed[receipt_key] = projected_receipt
    return packed
