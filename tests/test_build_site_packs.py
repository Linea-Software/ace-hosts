"""Tests for Ace Engine-compatible ACEP v1 site-pack generation."""

from __future__ import annotations

import hashlib
import json
import struct
import zipfile
from pathlib import Path
from typing import cast

from scripts.build_site_packs import (
    ACEP_FORMAT_VERSION,
    ACEP_HEADER_FORMAT,
    ACEP_LAYOUT_BUCKETED16X48,
    ACEP_LAYOUT_FLAT64,
    ACEP_MAGIC,
    BUCKET_COUNT,
    BUCKETED_THRESHOLD,
    PACK_FILE_NAME,
    SITE_PACKS,
    SitePackDefinition,
    build_pack_file,
    build_site_pack,
    write_acep_file,
    xxh3_host_hash,
)


def _parse_acep(data: bytes) -> tuple[int, int, int, int, dict[str, str], list[int]]:
    magic, version, layout, flags, entry_count, built_at_unix, meta_len, reserved, payload_sha256 = (
        struct.unpack(ACEP_HEADER_FORMAT, data[:64])
    )

    assert magic == ACEP_MAGIC
    assert version == ACEP_FORMAT_VERSION
    assert flags == 0
    assert reserved == 0
    assert hashlib.sha256(data[64:]).digest() == payload_sha256

    pad_len = (8 - (meta_len % 8)) % 8
    assert data[64 + meta_len : 64 + meta_len + pad_len] == b"\x00" * pad_len
    meta = cast(dict[str, str], json.loads(data[64 : 64 + meta_len].decode("utf-8")))
    payload = data[64 + meta_len + pad_len :]

    hashes: list[int] = []
    if layout == ACEP_LAYOUT_FLAT64:
        assert len(payload) == entry_count * 8
        hashes = list(cast(tuple[int, ...], struct.unpack(f"<{entry_count}Q", payload)))
    else:
        assert layout == ACEP_LAYOUT_BUCKETED16X48
        offsets_bytes = (BUCKET_COUNT + 1) * 4
        assert len(payload) == offsets_bytes + entry_count * 6
        offsets = cast(tuple[int, ...], struct.unpack(f"<{BUCKET_COUNT + 1}I", payload[:offsets_bytes]))
        assert offsets[0] == 0
        assert offsets[BUCKET_COUNT] == entry_count
        suffixes = payload[offsets_bytes:]
        for bucket in range(BUCKET_COUNT):
            start = offsets[bucket]
            end = offsets[bucket + 1]
            assert start <= end
            hi = bucket << 48
            for idx in range(start, end):
                raw_suffix = suffixes[idx * 6 : (idx + 1) * 6]
                suffix = int.from_bytes(raw_suffix, "little")
                hashes.append(hi | suffix)

    assert hashes == sorted(set(hashes))
    return version, layout, entry_count, built_at_unix, meta, hashes


def test_xxh3_hash_matches_engine_unsigned_xxh3_64_convention():
    assert xxh3_host_hash("hello") == 10760762337991515389


def test_build_pack_file_matches_acep_v1_flat64_spec(tmp_path: Path):
    hosts_file = tmp_path / "adult.txt"
    hosts_file.write_text(
        "\n".join(
            [
                "# generated",
                "127.0.0.1 example.com",
                "127.0.0.1 second.example",
                "127.0.0.1 example.com",
                "",
            ]
        ),
        encoding="utf-8",
    )
    pack_path = tmp_path / PACK_FILE_NAME
    definition = SitePackDefinition(
        "pack-adult-free",
        "Adult Websites — Free",
        "adult",
    )

    count = build_pack_file(
        definition,
        hosts_file,
        pack_path,
        built_at="2026-09-20T00:00:00Z",
    )

    assert count == 2
    version, layout, entry_count, built_at_unix, meta, hashes = _parse_acep(
        pack_path.read_bytes()
    )
    assert version == 1
    assert layout == ACEP_LAYOUT_FLAT64
    assert entry_count == 2
    assert built_at_unix == 1789862400
    assert meta == {"id": "pack-adult-free", "name": "Adult Websites — Free"}
    assert set(hashes) == {
        xxh3_host_hash("example.com"),
        xxh3_host_hash("second.example"),
    }


def test_write_acep_file_uses_bucketed16x48_at_threshold(tmp_path: Path):
    pack_path = tmp_path / PACK_FILE_NAME
    input_hashes = [xxh3_host_hash(f"host-{idx}.example") for idx in range(BUCKETED_THRESHOLD)]

    count = write_acep_file(
        pack_path,
        input_hashes,
        pack_id="pack-large",
        name="Large Pack",
        built_at=1_788_307_200,
    )

    assert count == BUCKETED_THRESHOLD
    _, layout, entry_count, built_at_unix, meta, hashes = _parse_acep(
        pack_path.read_bytes()
    )
    assert layout == ACEP_LAYOUT_BUCKETED16X48
    assert entry_count == BUCKETED_THRESHOLD
    assert built_at_unix == 1_788_307_200
    assert meta == {"id": "pack-large", "name": "Large Pack"}
    assert hashes == sorted(set(input_hashes))


def test_build_site_pack_is_one_deflated_zip_with_pack_acep(tmp_path: Path):
    hosts_dir = tmp_path / "hosts"
    output_dir = tmp_path / "release"
    hosts_dir.mkdir()
    (hosts_dir / "gaming.txt").write_text(
        "127.0.0.1 game.example\n127.0.0.1 play.example\n",
        encoding="utf-8",
    )
    definition = SitePackDefinition(
        "pack-gaming-free",
        "Gaming Websites — Free",
        "gaming",
    )

    output = build_site_pack(definition, hosts_dir, output_dir)

    assert output.name == "site-pack-gaming-free.zip"
    with zipfile.ZipFile(output) as archive:
        assert archive.namelist() == [PACK_FILE_NAME]
        info = archive.getinfo(PACK_FILE_NAME)
        assert info.compress_type == zipfile.ZIP_DEFLATED
        data = archive.read(PACK_FILE_NAME)

    _, _, entry_count, _, meta, _ = _parse_acep(data)
    assert entry_count == 2
    assert meta["id"] == "pack-gaming-free"


def test_curated_free_starter_packs_are_generated_from_tracked_domains(tmp_path: Path):
    for pack_id, category in [
        ("pack-gambling-free", "gambling-starter"),
        ("pack-streaming-free", "streaming-starter"),
    ]:
        definition = next(pack for pack in SITE_PACKS if pack.pack_id == pack_id)
        output = build_site_pack(definition, tmp_path, tmp_path)
        assert (tmp_path / f"{category}.txt").is_file()
        assert output.is_file()
        with zipfile.ZipFile(output) as archive:
            assert archive.namelist() == [PACK_FILE_NAME]
            data = archive.read(PACK_FILE_NAME)
            assert data[:4] == ACEP_MAGIC
            _, _, entry_count, _, meta, _ = _parse_acep(data)
            assert entry_count > 0
            assert meta["id"] == pack_id


def test_acep_v1_golden_sha256_matches_rust_engine(tmp_path: Path):
    flat_path = tmp_path / "flat.acep"
    write_acep_file(
        flat_path,
        [xxh3_host_hash(host) for host in ["blocked.example", "porn.example.com", "gamble.test"]],
        pack_id="pack-test",
        name="Test Pack — Free",
        built_at=1_788_307_200,
    )
    assert (
        hashlib.sha256(flat_path.read_bytes()).hexdigest()
        == "9b91bf83bfc4b18312d5be7098211e3c92625ef7a743b36471c70d66b6238d55"
    )

    bucketed_path = tmp_path / "bucketed.acep"
    write_acep_file(
        bucketed_path,
        [xxh3_host_hash(f"domain-{index}.example.test") for index in range(40_000)],
        pack_id="pack-test",
        name="Test Pack — Free",
        built_at=1_788_307_200,
    )
    assert (
        hashlib.sha256(bucketed_path.read_bytes()).hexdigest()
        == "86acd4843561a352599670b44667fe50db6793845fe9b4aa7dfa621269a9ad05"
    )
