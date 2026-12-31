"""1168-point PCOV sticky bitmap decoding and union coverage accounting."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from .protocol import PCOV_TOTAL_POINTS, RESPONSE_BITMAP_BYTES


@dataclass(frozen=True)
class BitmapEntry:
    offset: int
    point_count: int
    module_name: str
    instance_path: str
    signal_path: str
    counter_index: int


@dataclass(frozen=True)
class BitmapMap:
    total_points: int
    entries: tuple[BitmapEntry, ...]

    @property
    def bitmap_bytes(self) -> int:
        return (self.total_points + 7) // 8


@dataclass(frozen=True)
class CoverageSummary:
    total_points: int
    covered_points: int
    coverage_percent: float
    by_module: dict[str, tuple[int, int]]
    hit_bit_indices: tuple[int, ...]


def load_bitmap_map(path: str | Path) -> BitmapMap:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    total = int(data["points"])
    entries = tuple(
        BitmapEntry(
            offset=int(e["offset"]),
            point_count=int(e["point_count"]),
            module_name=str(e["module_name"]),
            instance_path=str(e["instance_path"]),
            signal_path=str(e["signal_path"]),
            counter_index=int(e["counter_index"]),
        )
        for e in data["entries"]
    )
    covered_span = sum(e.point_count for e in entries)
    if covered_span != total:
        raise ValueError(f"bitmap map point sum {covered_span} != declared points {total}")
    return BitmapMap(total_points=total, entries=entries)


def bit_is_set(bitmap: bytes, bit_index: int) -> bool:
    byte_idx = bit_index // 8
    if byte_idx >= len(bitmap):
        return False
    return bool(bitmap[byte_idx] & (1 << (bit_index % 8)))


def merge_bitmaps(union_bitmap: bytes, new_bitmap: bytes, *, total_points: int = PCOV_TOTAL_POINTS) -> tuple[bytes, int]:
    """Bitwise-OR ``new_bitmap`` into ``union_bitmap`` and return (merged, newly_hit_count)."""
    width = (total_points + 7) // 8
    a = bytearray(union_bitmap[:width]) + bytearray(max(0, width - len(union_bitmap)))
    b = bytes(new_bitmap[:width]) + bytes(max(0, width - len(new_bitmap)))
    before = sum(x.bit_count() for x in a)
    for i in range(width):
        a[i] |= b[i]
    after = sum(x.bit_count() for x in a)
    return bytes(a), after - before


def decode_bitmap(bitmap: bytes, bitmap_map: BitmapMap) -> CoverageSummary:
    """Decode sticky bitmap bits via ``bitmap_bit = entry.offset + point_index``."""
    expected_len = bitmap_map.bitmap_bytes
    if len(bitmap) < expected_len:
        bitmap = bytes(bitmap) + bytes(expected_len - len(bitmap))
    by_mod_hit: dict[str, int] = defaultdict(int)
    by_mod_tot: dict[str, int] = defaultdict(int)
    hits: list[int] = []
    for entry in bitmap_map.entries:
        by_mod_tot[entry.module_name] += entry.point_count
        for point_idx in range(entry.point_count):
            bit = entry.offset + point_idx
            if bit_is_set(bitmap, bit):
                by_mod_hit[entry.module_name] += 1
                hits.append(bit)
    covered = len(hits)
    pct = round(100.0 * covered / bitmap_map.total_points, 2) if bitmap_map.total_points else 0.0
    by_module = {
        mod: (by_mod_hit[mod], by_mod_tot[mod])
        for mod in sorted(by_mod_tot)
    }
    return CoverageSummary(
        total_points=bitmap_map.total_points,
        covered_points=covered,
        coverage_percent=pct,
        by_module=by_module,
        hit_bit_indices=tuple(hits),
    )


def default_bitmap_map_path() -> Path:
    return Path(__file__).resolve().parents[1] / "data" / "pcov_bitmap_map.json"


def empty_bitmap() -> bytes:
    return bytes(RESPONSE_BITMAP_BYTES)
