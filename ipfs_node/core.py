from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

DEFAULT_CHUNK_SIZE = 256 * 1024
MANIFEST_VERSION = 1
_CID_RE = re.compile(r"^[0-9a-f]{64}$")

def chunk_bytes(data: bytes, chunk_size: int = DEFAULT_CHUNK_SIZE) -> list[bytes]:
    if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer")
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("data must be bytes")
    if not data:
        return []
    view = bytes(data)
    return [view[offset:offset + chunk_size] for offset in range(0, len(view), chunk_size)]

def cid_for(data: bytes) -> str:
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("data must be bytes")
    return hashlib.sha256(bytes(data)).hexdigest()

def is_cid(value: Any) -> bool:
    return isinstance(value, str) and _CID_RE.match(value) is not None

def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

def make_manifest(data: bytes, chunk_size: int = DEFAULT_CHUNK_SIZE) -> dict[str, Any]:
    chunks = chunk_bytes(data, chunk_size)
    return {
        "version": MANIFEST_VERSION,
        "chunk_size": chunk_size,
        "size": len(data),
        "chunks": [cid_for(chunk) for chunk in chunks],
    }

def validate_manifest(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    if manifest.get("version") != MANIFEST_VERSION:
        raise ValueError(f"unsupported manifest version: {manifest.get('version')!r}")

    chunk_size = manifest.get("chunk_size")
    size = manifest.get("size")
    chunks = manifest.get("chunks")
    if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ValueError("size must be a non-negative integer")
    if not isinstance(chunks, list) or any(not is_cid(cid) for cid in chunks):
        raise ValueError("chunks must be a list of valid CIDs")

    count = len(chunks)
    if count == 0:
        if size != 0:
            raise ValueError("an empty chunk list is only valid for an empty file")
    else:
        if size == 0:
            raise ValueError("a non-empty chunk list is not valid for an empty file")
        if size <= (count - 1) * chunk_size or size > count * chunk_size:
            raise ValueError("size is inconsistent with chunk_size and the number of chunks")

    return manifest

def manifest_cid(manifest: dict[str, Any]) -> str:
    validate_manifest(manifest)
    return cid_for(canonical_json(manifest))

def assemble_bytes(chunks: Iterable[bytes], manifest: dict[str, Any]) -> bytes:
    validate_manifest(manifest)
    parts = [bytes(chunk) for chunk in chunks]
    expected = manifest["chunks"]
    if len(parts) != len(expected):
        raise ValueError(f"expected {len(expected)} chunks, got {len(parts)}")
    for index, (chunk, wanted_cid) in enumerate(zip(parts, expected)):
        if cid_for(chunk) != wanted_cid:
            raise ValueError(f"CID mismatch for chunk #{index}")
    data = b"".join(parts)
    if len(data) != manifest["size"]:
        raise ValueError(f"size mismatch: expected {manifest['size']}, got {len(data)}")
    return data
