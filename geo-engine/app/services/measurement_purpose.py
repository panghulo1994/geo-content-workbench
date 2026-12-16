"""Industry measurement purposes stay out of the existing content workflow."""
MEASUREMENT_PURPOSES = frozenset({'industry_baseline', 'canary'})

def is_measurement(metadata):
    return isinstance(metadata, dict) and metadata.get('purpose') in MEASUREMENT_PURPOSES

# json_valid protects old manually imported metadata; absent purpose is legacy business.
BUSINESS_RECORD_SQL = "COALESCE(json_extract(CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END, '$.purpose'), '') NOT IN ('industry_baseline', 'canary')"
