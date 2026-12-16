"""Keep workflow baselines and retired records out of official performance totals."""

OBSERVED_METRIC_SQL = """
    status != 'archived'
    AND COALESCE(json_extract(metadata, '$.is_baseline'), 0) != 1
    AND COALESCE(json_extract(metadata, '$.metrics_type'), '') != 't0_initial_baseline'
    AND COALESCE(json_extract(metadata, '$.sample_window'), '') != '0h_baseline'
    AND COALESCE(json_extract(metadata, '$.status'), '') != 'published_t0'
    AND COALESCE(json_extract(metadata, '$.is_stale'), 0) != 1
"""


def is_observed_metric(metadata: dict, status: str) -> bool:
    return not (
        status == "archived"
        or metadata.get("is_baseline") is True
        or metadata.get("metrics_type") == "t0_initial_baseline"
        or metadata.get("sample_window") == "0h_baseline"
        or metadata.get("status") == "published_t0"
        or bool(metadata.get("is_stale"))
    )
