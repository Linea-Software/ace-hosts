"""Build Ace Engine-compatible ACEP v1 site-pack archives from ace-hosts outputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import struct
import sys
import tempfile
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import xxhash

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils import extract_domains

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOSTS_DIR = PROJECT_ROOT / "hosts"

PACK_FILE_NAME = "pack.acep"
ACEP_MAGIC = b"ACEP"
ACEP_FORMAT_VERSION = 1
ACEP_HEADER_FORMAT = "<4sHBBQqII32s"
ACEP_LAYOUT_FLAT64 = 0
ACEP_LAYOUT_BUCKETED16X48 = 1
BUCKETED_THRESHOLD = 32_768
BUCKET_COUNT = 65_536


@dataclass(frozen=True)
class SitePackDefinition:
    pack_id: str
    name: str
    category: str

    @property
    def asset_name(self) -> str:
        return f"site-pack-{self.pack_id.removeprefix('pack-')}.zip"


STARTER_CATEGORIES = frozenset({"gambling-starter", "streaming-starter"})

SITE_PACKS: tuple[SitePackDefinition, ...] = (
    SitePackDefinition("pack-adult-free", "Adult Websites — Free", "adult"),
    SitePackDefinition("pack-adult-pro", "Adult Websites — Pro", "adult-extended"),
    SitePackDefinition("pack-social-free", "Social Media Websites — Free", "social"),
    SitePackDefinition("pack-gaming-free", "Gaming Websites — Free", "gaming"),
    SitePackDefinition("pack-gambling-free", "Gambling Websites — Free", "gambling-starter"),
    SitePackDefinition("pack-streaming-free", "Streaming Websites — Free", "streaming-starter"),
    SitePackDefinition("pack-gambling-pro", "Gambling Websites — Pro", "gambling"),
    SitePackDefinition("pack-streaming-pro", "Streaming Websites — Pro", "streaming"),
    SitePackDefinition("pack-shopping-pro", "Shopping Websites — Pro", "shopping"),
    SitePackDefinition("pack-anime-manga-pro", "Anime & Manga Websites — Pro", "anime-manga"),
    SitePackDefinition("pack-forums-pro", "Forums & Communities — Pro", "forums"),
    SitePackDefinition("pack-news-pro", "News Websites — Pro", "news"),
    SitePackDefinition("pack-sports-pro", "Sports Websites — Pro", "sports"),
    SitePackDefinition("pack-messaging-pro", "Messaging Websites — Pro", "messaging"),
    SitePackDefinition("pack-ai-tools-pro", "AI Tools Websites — Pro", "ai-tools"),
    SitePackDefinition("pack-dating-pro", "Dating Websites — Pro", "dating"),
)


def xxh3_host_hash(host: str) -> int:
    """Return the unsigned 64-bit XXH3-64 hash used by ACEP v1."""
    return xxhash.xxh3_64_intdigest(host.encode("utf-8"))


def iter_host_hashes(hosts_file: Path) -> Iterable[int]:
    """Yield ACEP v1 unsigned hashes for every valid domain in a merged hosts file."""
    with hosts_file.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            for domain in extract_domains(line):
                yield xxh3_host_hash(domain)


def _resolve_built_at_unix(built_at: int | str | None) -> int:
    if built_at is None:
        return int(datetime.now(timezone.utc).timestamp())
    if isinstance(built_at, int):
        return built_at
    parsed = datetime.fromisoformat(built_at.replace("Z", "+00:00"))
    return int(parsed.astimezone(timezone.utc).timestamp())


def write_acep_file(
    output_path: Path,
    hashes: Iterable[int],
    *,
    pack_id: str,
    name: str | None = None,
    built_at: int | str | None = None,
) -> int:
    """Write one deterministic ACEP v1 file and return its unique entry count."""
    unique_hashes = sorted(set(hashes))
    entry_count = len(unique_hashes)
    built_at_unix = _resolve_built_at_unix(built_at)

    meta_obj: dict[str, str] = {"id": pack_id}
    if name is not None:
        meta_obj["name"] = name
    meta_bytes = json.dumps(
        meta_obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    padding_len = (8 - (len(meta_bytes) % 8)) % 8
    padding = b"\x00" * padding_len

    hasher = hashlib.sha256()
    hasher.update(meta_bytes)
    if padding:
        hasher.update(padding)

    if entry_count < BUCKETED_THRESHOLD:
        layout = ACEP_LAYOUT_FLAT64
        payload_chunks: list[bytes | bytearray] = [
            struct.pack(f"<{entry_count}Q", *unique_hashes)
        ]
        hasher.update(payload_chunks[0])
    else:
        layout = ACEP_LAYOUT_BUCKETED16X48
        counts = [0] * BUCKET_COUNT
        for value in unique_hashes:
            counts[value >> 48] += 1
        offsets: list[int] = [0] * (BUCKET_COUNT + 1)
        running = 0
        for bucket_index, bucket_count in enumerate(counts):
            offsets[bucket_index] = running
            running += bucket_count
        offsets[BUCKET_COUNT] = running

        raw_offsets = struct.pack(f"<{BUCKET_COUNT + 1}I", *offsets)
        suffixes = bytearray(entry_count * 6)
        write_pos = 0
        for value in unique_hashes:
            suffixes[write_pos : write_pos + 6] = value.to_bytes(8, "little")[:6]
            write_pos += 6

        hasher.update(raw_offsets)
        hasher.update(suffixes)
        payload_chunks = [raw_offsets, suffixes]

    header = struct.pack(
        ACEP_HEADER_FORMAT,
        ACEP_MAGIC,
        ACEP_FORMAT_VERSION,
        layout,
        0,
        entry_count,
        built_at_unix,
        len(meta_bytes),
        0,
        hasher.digest(),
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("wb") as handle:
        handle.write(header)
        handle.write(meta_bytes)
        if padding:
            handle.write(padding)
        for chunk in payload_chunks:
            handle.write(chunk)

    return entry_count


def build_pack_file(
    definition: SitePackDefinition,
    hosts_file: Path,
    pack_path: Path,
    *,
    built_at: int | str | None = None,
) -> int:
    """Build one pack.acep from a merged hosts file and return its unique entry count."""
    if not hosts_file.is_file():
        raise FileNotFoundError(f"missing merged hosts file: {hosts_file}")
    return write_acep_file(
        pack_path,
        iter_host_hashes(hosts_file),
        pack_id=definition.pack_id,
        name=definition.name,
        built_at=built_at,
    )


def build_site_pack(
    definition: SitePackDefinition,
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    output_dir: Path = DEFAULT_HOSTS_DIR,
) -> Path:
    """Build one release ZIP_DEFLATED archive containing a single pack.acep."""
    hosts_file = hosts_dir / f"{definition.category}.txt"
    if definition.category in STARTER_CATEGORIES:
        # These intentionally tiny Free presets are maintained in source control
        # rather than scraped from the full Pro datasets. Emit the plaintext
        # asset alongside the ZIP so both the app catalog and release agree.
        source = PROJECT_ROOT / "starter" / f"{definition.category}.txt"
        hosts_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, hosts_file)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / definition.asset_name

    # Keep the staging ZIP on the destination filesystem so replace() remains
    # an atomic publication even when the system temp directory is elsewhere.
    with tempfile.TemporaryDirectory(prefix="ace-hosts-site-pack-", dir=output_dir) as temp_dir:
        pack_path = Path(temp_dir) / PACK_FILE_NAME
        build_pack_file(definition, hosts_file, pack_path)

        temp_zip = Path(temp_dir) / definition.asset_name
        with zipfile.ZipFile(
            temp_zip,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=6,
            allowZip64=True,
        ) as archive:
            archive.write(pack_path, arcname=PACK_FILE_NAME)
        temp_zip.replace(output_path)

    return output_path


def build_all_site_packs(
    hosts_dir: Path = DEFAULT_HOSTS_DIR,
    output_dir: Path = DEFAULT_HOSTS_DIR,
) -> list[Path]:
    """Build every Ace-managed site pack."""
    return [
        build_site_pack(definition, hosts_dir, output_dir)
        for definition in SITE_PACKS
    ]


class BuildSitePackArgs(argparse.Namespace):
    hosts_dir: Path = DEFAULT_HOSTS_DIR
    output_dir: Path = DEFAULT_HOSTS_DIR
    packs: list[str] | None = None


def parse_args(argv: list[str] | None = None) -> BuildSitePackArgs:
    parser = argparse.ArgumentParser(
        description="Build Ace Engine-compatible ACEP v1 site-pack ZIPs."
    )
    parser.add_argument(
        "--hosts-dir",
        type=Path,
        default=DEFAULT_HOSTS_DIR,
        help="Directory containing merged <category>.txt files.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_HOSTS_DIR,
        help="Directory for site-pack-*.zip release artifacts.",
    )
    parser.add_argument(
        "--pack",
        action="append",
        dest="packs",
        help="Build only the given pack id; repeatable.",
    )
    return parser.parse_args(argv, namespace=BuildSitePackArgs())


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    definitions = SITE_PACKS
    if args.packs:
        requested = set(args.packs)
        definitions = tuple(
            definition
            for definition in SITE_PACKS
            if definition.pack_id in requested
        )
        missing = requested - {definition.pack_id for definition in definitions}
        if missing:
            raise SystemExit(
                f"unknown site pack id(s): {', '.join(sorted(missing))}"
            )

    for definition in definitions:
        output = build_site_pack(definition, args.hosts_dir, args.output_dir)
        print(f"{definition.pack_id}: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
