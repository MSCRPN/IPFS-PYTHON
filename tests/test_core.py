from __future__ import annotations

import hashlib

import pytest

from ipfs_node.core import (
    DEFAULT_CHUNK_SIZE,
    assemble_bytes,
    canonical_json,
    chunk_bytes,
    cid_for,
    is_cid,
    make_manifest,
    manifest_cid,
    validate_manifest,
)

class TestChunking:
    def test_splits_into_equal_chunks_with_short_tail(self):
        data = b"abcdefghij"
        assert chunk_bytes(data, 4) == [b"abcd", b"efgh", b"ij"]

    @pytest.mark.parametrize("size", [0, 1, 5, 255, 256, 257, 1000])
    def test_chunks_reassemble_to_original(self, size):
        data = bytes(range(256)) * 4
        data = data[:size]
        chunks = chunk_bytes(data, 256)
        assert b"".join(chunks) == data

    def test_empty_file_gives_no_chunks(self):
        assert chunk_bytes(b"", 256) == []
        assert chunk_bytes(b"") == []

    @pytest.mark.parametrize("size,count", [(256, 1), (512, 2), (768, 3), (1024, 4)])
    def test_exact_multiple_has_no_empty_tail(self, size, count):
        data = b"x" * size
        chunks = chunk_bytes(data, 256)
        assert len(chunks) == count
        assert all(len(chunk) == 256 for chunk in chunks)

    def test_default_chunk_size_is_256_kib(self):
        data = b"x" * (DEFAULT_CHUNK_SIZE + 1)
        chunks = chunk_bytes(data)
        assert [len(chunk) for chunk in chunks] == [DEFAULT_CHUNK_SIZE, 1]

    @pytest.mark.parametrize("bad", [0, -1, -256])
    def test_rejects_non_positive_chunk_size(self, bad):
        with pytest.raises(ValueError):
            chunk_bytes(b"data", bad)

class TestCid:
    def test_cid_is_sha256_hex(self):
        data = b"hello"
        assert cid_for(data) == hashlib.sha256(data).hexdigest()
        assert cid_for(data) == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
        assert is_cid(cid_for(data))

    def test_same_data_same_cid(self):
        assert cid_for(b"same bytes") == cid_for(b"same bytes")

    def test_one_byte_changes_cid(self):
        assert cid_for(b"hello world") != cid_for(b"hello worle")

    def test_cid_is_64_lowercase_hex_chars(self):
        cid = cid_for(b"abc")
        assert len(cid) == 64
        assert cid == cid.lower()
        assert all(ch in "0123456789abcdef" for ch in cid)

    def test_is_cid_rejects_garbage(self):
        assert not is_cid("")
        assert not is_cid("abc")
        assert not is_cid("z" * 64)
        assert not is_cid("A" * 64)
        assert not is_cid(None)

class TestManifest:
    def test_structure(self):
        data = b"a" * 1000
        manifest = make_manifest(data, chunk_size=256)
        assert manifest["version"] == 1
        assert manifest["chunk_size"] == 256
        assert manifest["size"] == 1000
        assert manifest["chunks"] == [cid_for(chunk) for chunk in chunk_bytes(data, 256)]
        assert len(manifest["chunks"]) == 4

    def test_empty_file_manifest(self):
        manifest = make_manifest(b"")
        assert manifest["size"] == 0
        assert manifest["chunks"] == []
        assert is_cid(manifest_cid(manifest))

    def test_manifest_cid_matches_sha256_of_canonical_json(self):
        manifest = make_manifest(b"some content", chunk_size=8)
        assert manifest_cid(manifest) == cid_for(canonical_json(manifest))

    def test_manifest_cid_is_independent_of_key_order(self):
        manifest = make_manifest(b"key order matters not", chunk_size=8)
        shuffled = {
            "chunks": manifest["chunks"],
            "size": manifest["size"],
            "chunk_size": manifest["chunk_size"],
            "version": manifest["version"],
        }
        assert canonical_json(manifest) == canonical_json(shuffled)
        assert manifest_cid(manifest) == manifest_cid(shuffled)

    def test_content_change_changes_manifest_cid(self):
        first = manifest_cid(make_manifest(b"first version"))
        second = manifest_cid(make_manifest(b"second version"))
        assert first != second

    @pytest.mark.parametrize(
        "broken",
        [
            None,
            [],
            "manifest",
            {},
            {"version": 2, "chunk_size": 8, "size": 1, "chunks": []},
            {"version": 1, "chunk_size": 0, "size": 1, "chunks": ["a" * 64]},
            {"version": 1, "chunk_size": 8, "size": -1, "chunks": []},
            {"version": 1, "chunk_size": 8, "size": 5, "chunks": []},
            {"version": 1, "chunk_size": 8, "size": 0, "chunks": ["a" * 64]},
            {"version": 1, "chunk_size": 8, "size": 5, "chunks": ["not-a-cid"]},
            {"version": 1, "chunk_size": 8, "size": 16, "chunks": ["a" * 64] * 3},
            {"version": 1, "chunk_size": 8, "size": 25, "chunks": ["a" * 64] * 3},
        ],
    )
    def test_validation_rejects_broken_manifests(self, broken):
        with pytest.raises(ValueError):
            validate_manifest(broken)

    def test_validation_accepts_valid_manifest(self):
        manifest = make_manifest(b"valid data", chunk_size=4)
        assert validate_manifest(manifest) is manifest

class TestAssemble:
    @pytest.mark.parametrize("size", [0, 1, 255, 256, 257, 512, 1000])
    def test_roundtrip_chunk_to_manifest_to_file(self, size):
        data = bytes((i * 31) % 251 for i in range(size))
        manifest = make_manifest(data, chunk_size=256)
        chunks = chunk_bytes(data, chunk_size=256)
        assert assemble_bytes(chunks, manifest) == data

    def test_assembly_checks_chunk_count(self):
        data = b"a" * 300
        manifest = make_manifest(data, chunk_size=256)
        chunks = chunk_bytes(data, chunk_size=256)
        with pytest.raises(ValueError, match="chunks"):
            assemble_bytes(chunks[:-1], manifest)

    def test_assembly_detects_corrupted_chunk(self):
        data = b"a" * 300
        manifest = make_manifest(data, chunk_size=256)
        chunks = chunk_bytes(data, chunk_size=256)
        corrupted = [bytes([chunks[0][0] ^ 0xFF]) + chunks[0][1:], chunks[1]]
        with pytest.raises(ValueError, match="CID mismatch"):
            assemble_bytes(corrupted, manifest)

    def test_assembly_detects_swapped_chunks(self):
        data = bytes(range(256)) + b"second chunk"
        manifest = make_manifest(data, chunk_size=256)
        chunks = chunk_bytes(data, chunk_size=256)
        with pytest.raises(ValueError, match="CID mismatch"):
            assemble_bytes([chunks[1], chunks[0]], manifest)

    def test_assembly_detects_wrong_size(self):
        data = b"a" * 300
        manifest = make_manifest(data, chunk_size=256)
        chunks = chunk_bytes(data, chunk_size=256)
        tampered = dict(manifest)
        tampered["size"] = 299
        with pytest.raises(ValueError, match="size"):
            assemble_bytes(chunks, tampered)

class TestEndToEndInMemory:

    def test_two_nodes_with_same_cid_hold_identical_data(self):
        file_bytes = b"coursework demo " * 100
        chunk_size = 128
        manifest = make_manifest(file_bytes, chunk_size=chunk_size)
        manifest_id = manifest_cid(manifest)

        blocks_a = {cid_for(chunk): chunk for chunk in chunk_bytes(file_bytes, chunk_size)}
        blocks_b = dict(blocks_a)

        restored = assemble_bytes(
            (blocks_b[cid] for cid in manifest["chunks"]),
            manifest,
        )
        assert restored == file_bytes
        assert manifest_cid(manifest) == manifest_id

        broken = bytearray(file_bytes)
        broken[0] ^= 0xFF
        broken_manifest = make_manifest(bytes(broken), chunk_size=chunk_size)
        assert manifest_cid(broken_manifest) != manifest_id
        with pytest.raises(ValueError):
            assemble_bytes((blocks_b[cid] for cid in manifest["chunks"]), broken_manifest)
