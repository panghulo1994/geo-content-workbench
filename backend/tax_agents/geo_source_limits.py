"""Bounds for the private response-snapshot chunk transport.

A full chunk expands to 87,384 base64 bytes. It is permitted only on the
protected response-snapshot route, never on the ordinary asset upload path.
"""
SOURCE_CHUNK_BYTES = 64 * 1024
SOURCE_CHUNK_BASE64_BYTES = 4 * ((SOURCE_CHUNK_BYTES + 2) // 3)
SOURCE_CHUNK_JSON_BYTES = SOURCE_CHUNK_BASE64_BYTES + 1024
SOURCE_CHUNK_RECEIPT_BYTES = SOURCE_CHUNK_JSON_BYTES + 2048
