"""Strict opt-in GEO feedback input contract: references and analysis, no raw sources.

This enforces a structural boundary. It cannot prove whether a person or model
copied a short source sentence into an allowed analysis field.
"""
from copy import deepcopy
import json
import os
import re
from urllib.parse import urlsplit

_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z')
_SHA = re.compile(r'[a-f0-9]{64}\Z')


class GeoSourceFeedbackError(ValueError):
    code = 'GEO_SOURCE_FEEDBACK_INVALID'
    http_status = 400

    def __init__(self):
        super().__init__('GEO feedback must contain bounded analysis and source references; raw source payloads are not accepted')


def _require(ok):
    if not ok:
        raise GeoSourceFeedbackError()


def source_feedback_policy_enabled(enabled=None):
    if enabled is not None:
        _require(type(enabled) is bool)
        return enabled
    return os.environ.get('TAX_AGENTS_GEO_SOURCE_POLICY_ENABLED', '').strip().lower() in {'1', 'true'}


def _object(value, allowed):
    _require(type(value) is dict and not (set(value) - set(allowed)))
    return value


def _id(value):
    _require(type(value) is str and _ID.fullmatch(value) is not None)


def _sha(value):
    _require(type(value) is str and _SHA.fullmatch(value) is not None)


def _number(value, *, zero=False):
    _require(type(value) is int and (0 if zero else 1) <= value < 2**53)


def _analysis(value, maximum=500):
    _require(type(value) is str and 0 < len(value) <= maximum and not any(ord(c) < 32 and c not in '\n\t' for c in value))


def _analysis_list(value):
    _require(type(value) is list and len(value) <= 8)
    for item in value:
        _analysis(item)


def _strategy(value):
    _object(value, {'suggested_title', 'topic_title', 'change_actions', 'verification_plan',
                    'recommended_structure', 'must_contain_keywords', 'brand_expression'})
    for key, item in value.items():
        if key in {'suggested_title', 'topic_title', 'brand_expression'}:
            _analysis(item, 200)
        else:
            _analysis_list(item)


def _reference(value):
    _object(value, {'schema', 'sha256', 'size'})
    _require(set(value) == {'schema', 'sha256', 'size'} and value['schema'] == 'geo-source-response-v1')
    _sha(value['sha256'])
    _require(type(value['size']) is int and 0 <= value['size'] <= 32 * 1024**2)


def _scope(value):
    _object(value, {'source_type', 'original_content_read', 'policy_facts_verified', 'sample_count'})
    for key, item in value.items():
        if key == 'source_type':
            _require(item in {'industry_baseline', 'citation', 'attribution'})
        elif key == 'sample_count':
            _number(item, zero=True)
        else:
            _require(type(item) is bool)


def _comparison(value):
    _object(value, {'sample_count', 'rounds'})
    if 'sample_count' in value:
        _number(value['sample_count'], zero=True)
    if 'rounds' in value:
        _require(type(value['rounds']) is list and len(value['rounds']) <= 50)
        for item in value['rounds']:
            _object(item, {'record_id', 'source_count', 'brand_mentioned'})
            for key, entry in item.items():
                if key == 'brand_mentioned':
                    _require(entry is None or type(entry) is bool)
                else:
                    _number(entry, zero=(key == 'source_count'))


def normalize_geo_feedback(value, *, enabled=None):
    if not source_feedback_policy_enabled(enabled):
        return deepcopy(value)
    fields = {'source_type', 'project_id', 'profile_id', 'diagnostic_record_id', 'attribution_record_id',
              'protocol_id', 'window_id', 'run_id', 'suggestion_id', 'metrics_version', 'aggregate_sha256',
              'metrics_sha256', 'adoption_key', 'evidence_refs', 'strategy', 'content_gaps', 'evidence_scope',
              'round_comparison', 'source_library_reference', 'source_library_references',
              'origin_adoption_task_id', 'origin_topic_selection_sha256', 'adoption_request_scope', 'source_references'}
    _object(value, fields)
    try:
        _require(len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')) <= 32768)
    except (ValueError, TypeError, RecursionError) as exc:
        raise GeoSourceFeedbackError() from exc
    for key, item in value.items():
        if key in {'project_id', 'diagnostic_record_id', 'attribution_record_id', 'metrics_version'}:
            _number(item)
        elif key in {'aggregate_sha256', 'metrics_sha256', 'adoption_key', 'origin_topic_selection_sha256'}:
            _sha(item)
        elif key == 'source_type':
            _require(item in {'industry_baseline', 'citation', 'attribution'})
        elif key == 'strategy':
            _strategy(item)
        elif key == 'content_gaps':
            _analysis_list(item)
        elif key == 'evidence_scope':
            _scope(item)
        elif key == 'round_comparison':
            _comparison(item)
        elif key == 'evidence_refs':
            _require(type(item) is list and len(item) <= 1000)
            for ref in item:
                _id(ref)
        elif key == 'source_references':
            _require(type(item) is list and len(item) <= 50)
            for ref in item:
                _object(ref, {'source_id', 'url', 'claim_id', 'paragraph_number'})
                _require('source_id' in ref)
                _number(ref['source_id'])
                for name, entry in ref.items():
                    if name == 'url':
                        _require(type(entry) is str and 0 < len(entry) <= 2048 and not any(ord(c) < 33 for c in entry))
                        try:
                            parsed = urlsplit(entry)
                            _require(parsed.scheme in {'http', 'https'} and parsed.hostname and not parsed.username and not parsed.password)
                            parsed.port
                        except ValueError as exc:
                            raise GeoSourceFeedbackError() from exc
                    elif name == 'claim_id':
                        _id(entry)
                    else:
                        _number(entry)
        elif key == 'source_library_reference':
            _reference(item)
        elif key == 'source_library_references':
            _require(type(item) is list and len(item) <= 50)
            for ref in item:
                _reference(ref)
        elif key == 'adoption_request_scope':
            _object(item, {'content_type', 'target_platforms', 'execution_group', 'source', 'profile_id'})
            for name, entry in item.items():
                if name == 'target_platforms':
                    _require(type(entry) is list and len(entry) <= 32)
                    for platform in entry:
                        _id(platform)
                elif name in {'execution_group', 'source'} and entry is None:
                    pass
                else:
                    _id(entry)
        else:
            _id(item)
    return deepcopy(value)
