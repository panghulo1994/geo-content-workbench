"""Versioned acceptance for new evidence; never reinterpret legacy records."""
QUALITY_CONTRACT_VERSION = 1


def quality_evidence(metadata):
    """New queued/failed records keep evidence=None but are not legacy samples."""
    evidence = metadata.get('evidence') or {}
    if 'quality_contract_version' in metadata and not has_quality_contract(evidence):
        evidence = {**evidence, 'quality_contract_version': metadata['quality_contract_version'],
                    'quality_accepted': None}
    return evidence


def has_quality_contract(evidence):
    return isinstance(evidence, dict) and 'quality_contract_version' in evidence


def eligible_for_comparison(evidence):
    return (not has_quality_contract(evidence) or (
        type(evidence.get('quality_contract_version')) is int
        and evidence.get('quality_contract_version') == QUALITY_CONTRACT_VERSION
        and evidence.get('quality_accepted') is True
        and assess_quality(evidence)['quality_accepted'] is True))


def _count(value):
    return value if type(value) is int and value >= 0 else None


def assess_quality(evidence):
    quality = evidence.get('quality')
    quality = quality if isinstance(quality, dict) else {}
    flags = [quality.get(key) for key in ('conversation_isolated', 'submission_verified', 'answer_complete')]
    reasons = []
    status = True
    if any(value is False for value in flags):
        status = False
        reasons.append('turn_proof_rejected')
    elif not all(value is True for value in flags):
        status = None
        reasons.append('turn_proof_unknown')
    accounting = evidence.get('source_accounting')
    accounting = accounting if isinstance(accounting, dict) else {}
    collected = _count(accounting.get('collected_count'))
    persisted = _count(accounting.get('persisted_count'))
    existing = _count(accounting.get('already_persisted_count'))
    sources = evidence.get('sources')
    declared = _count(accounting.get('declared_count'))
    dropped = accounting.get('dropped')
    dropped = dropped if isinstance(dropped, dict) else {}
    explained = sum(_count(dropped.get(key)) or 0 for key in ('duplicate', 'non_http', 'same_origin', 'non_source_link'))
    scope = accounting.get('collection_scope')
    known_scope = isinstance(scope, str) and scope in {'reference_panel', 'reference_list', 'reference_drawer', 'search_panel', 'no_reference_panel'}
    if accounting.get('persist_error') is True:
        status = False
        reasons.append('source_persist_failed')
    if collected is not None and isinstance(sources, list) and collected != len(sources):
        status = False
        reasons.append('source_list_count_mismatch')
    if collected is not None and persisted is not None and existing is not None and persisted + existing != collected:
        status = False
        reasons.append('source_persist_count_mismatch')
    if declared is not None and collected is not None and declared > collected + explained:
        status = False
        reasons.append('source_declared_gap_unexplained')
    if not known_scope or not isinstance(sources, list) or collected is None or persisted is None or existing is None:
        if status is True:
            status = None
        reasons.append('source_completeness_unknown')
    return {'quality_contract_version': QUALITY_CONTRACT_VERSION,
            'quality_accepted': status, 'quality_reasons': reasons}
