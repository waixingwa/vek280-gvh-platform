"""1168-point PCOV RTL metadata joiner and uncovered-frontier slicer.

Joins ``pcov_bitmap_map.json``, ``pcov_control_path_counters.json``, and
``pcov_source_regions.json`` (all 154 counters / 1168 points) into an O(1)
bit-index lookup table. When optional SystemVerilog source files are present,
it also slices a bounded RTL code window around each uncovered decision site;
otherwise it degrades gracefully to structured source-location and decision
summaries.
"""

from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .types import CoverageFrontier, ModuleGap, UncoveredPointInfo


# Default control ranges mirrored from host/protocol.py (CONTROL_SCHEMA)
DEFAULT_CONTROL_HINTS: dict[str, tuple[int, int]] = {
    "irq_software_enable": (0, 1),
    "irq_timer_enable": (0, 1),
    "irq_external_enable": (0, 1),
    "irq_fast_enable": (0, 1),
    "irq_fast_mask": (0, 32767),
    "irq_nm_enable": (0, 1),
    "instr_err_enable": (0, 1),
    "data_err_enable": (0, 1),
    "fetch_disable_enable": (0, 1),
    "mem_wait_cycles": (0, 64),
    "instr_wait_cycles": (0, 64),
    "data_wait_cycles": (0, 64),
    "instr_latency_cycles": (0, 64),
    "event_trigger_mode": (0, 3),
    "event_trigger_count": (0, 1024),
    "event_cycle": (1, 100000),
    "event_length": (1, 10000),
}


def bit_is_set(bitmap: bytes, bit_index: int) -> bool:
    byte_idx = bit_index // 8
    if byte_idx >= len(bitmap):
        return False
    return bool(bitmap[byte_idx] & (1 << (bit_index % 8)))


def _format_decision(dec: Mapping[str, Any]) -> str:
    loc = str(dec.get("source_location", ""))
    outcome = str(dec.get("outcome", ""))
    cid = dec.get("control_id", "")
    op = str(dec.get("condition_operation", ""))
    if loc:
        return f"{loc} [ctrl={cid}, outcome={outcome}]"
    return f"ctrl={cid}, outcome={outcome}, op={op}"


class RtlSlicer:
    """Indexes all 1168 PCOV points and builds compact coverage frontiers."""

    def __init__(
        self,
        bitmap_map_path: str | Path,
        *,
        counters_path: str | Path | None = None,
        source_regions_path: str | Path | None = None,
        rtl_source_dirs: Sequence[str | Path] = (),
        excerpt_radius: int = 3,
    ) -> None:
        self.bitmap_map_path = Path(bitmap_map_path)
        self.counters_path = Path(counters_path) if counters_path else None
        self.source_regions_path = Path(source_regions_path) if source_regions_path else None
        self.rtl_source_dirs = tuple(Path(p) for p in rtl_source_dirs if p)
        self.excerpt_radius = max(0, int(excerpt_radius))

        self._file_cache: dict[str, list[str] | None] = {}
        self.total_points: int = 0
        self.points_by_bit: dict[int, UncoveredPointInfo] = {}
        self.bits_by_module: dict[str, list[int]] = defaultdict(list)

        self._load_all()

    @classmethod
    def from_paths(
        cls,
        bitmap_map_path: str | Path,
        *,
        pcov_build_dir: str | Path | None = None,
        rtl_source_dirs: Sequence[str | Path] = (),
    ) -> "RtlSlicer":
        counters = None
        regions = None
        if pcov_build_dir is not None:
            bdir = Path(pcov_build_dir)
            c_cand = bdir / "pcov_control_path_counters.json"
            r_cand = bdir / "pcov_source_regions.json"
            if c_cand.is_file():
                counters = c_cand
            if r_cand.is_file():
                regions = r_cand
        return cls(
            bitmap_map_path,
            counters_path=counters,
            source_regions_path=regions,
            rtl_source_dirs=rtl_source_dirs,
        )

    def _load_all(self) -> None:
        bmap = json.loads(self.bitmap_map_path.read_text(encoding="utf-8"))
        self.total_points = int(bmap["points"])
        entries = bmap["entries"]

        counters_list: list[dict[str, Any]] = []
        if self.counters_path and self.counters_path.is_file():
            cdata = json.loads(self.counters_path.read_text(encoding="utf-8"))
            counters_list = list(cdata.get("counters") or [])

        region_index: dict[tuple[str, str, int, int], dict[str, Any]] = {}
        if self.source_regions_path and self.source_regions_path.is_file():
            rdata = json.loads(self.source_regions_path.read_text(encoding="utf-8"))
            for mod in rdata.get("modules") or []:
                mname = str(mod.get("module_name", ""))
                for proc in mod.get("procedures") or []:
                    fam = str(proc.get("family", ""))
                    pidx = int(proc.get("proc_index", -1))
                    for reg in proc.get("regions") or []:
                        rid = int(reg.get("region_id", -1))
                        region_index[(mname, fam, pidx, rid)] = reg

        for entry in entries:
            offset = int(entry["offset"])
            point_count = int(entry["point_count"])
            module_name = str(entry["module_name"])
            instance_path = str(entry["instance_path"])
            signal_path = str(entry["signal_path"])
            counter_index = int(entry["counter_index"])

            family = ""
            proc_index = -1
            region_id = -1
            reg_obj: dict[str, Any] | None = None
            if 0 <= counter_index < len(counters_list):
                c = counters_list[counter_index]
                family = str(c.get("family", ""))
                proc_index = int(c.get("proc_index", -1))
                region_id = int(c.get("region_id", -1))
                reg_obj = region_index.get((module_name, family, proc_index, region_id))

            reg_points: dict[int, dict[str, Any]] = {}
            if reg_obj is not None:
                for pt in reg_obj.get("points") or []:
                    reg_points[int(pt.get("point_index", -1))] = pt

            for pt_idx in range(point_count):
                bit = offset + pt_idx
                locs: list[str] = []
                decs: list[str] = []
                pt_obj = reg_points.get(pt_idx)
                if pt_obj is not None:
                    seen_loc: set[str] = set()
                    for dec in pt_obj.get("decisions") or []:
                        loc = str(dec.get("source_location", "")).strip()
                        if loc and loc not in seen_loc:
                            seen_loc.add(loc)
                            locs.append(loc)
                        decs.append(_format_decision(dec))

                info = UncoveredPointInfo(
                    bit_index=bit,
                    module_name=module_name,
                    instance_path=instance_path,
                    signal_path=signal_path,
                    family=family,
                    proc_index=proc_index,
                    region_id=region_id,
                    point_index=pt_idx,
                    source_locations=tuple(locs),
                    decisions_summary=tuple(decs),
                    rtl_excerpt="",
                )
                self.points_by_bit[bit] = info
                self.bits_by_module[module_name].append(bit)

    def _read_rtl_file(self, filename: str) -> list[str] | None:
        if filename in self._file_cache:
            return self._file_cache[filename]
        for root in self.rtl_source_dirs:
            direct = root / filename
            if direct.is_file():
                lines = direct.read_text(encoding="utf-8", errors="replace").splitlines()
                self._file_cache[filename] = lines
                return lines
            # One-level search inside subdirectories
            for cand in root.glob(f"**/{filename}"):
                if cand.is_file():
                    lines = cand.read_text(encoding="utf-8", errors="replace").splitlines()
                    self._file_cache[filename] = lines
                    return lines
        self._file_cache[filename] = None
        return None

    def _slice_excerpt(self, source_locations: Sequence[str]) -> str:
        if not source_locations or not self.rtl_source_dirs or self.excerpt_radius <= 0:
            return ""
        first = source_locations[0]
        parts = first.split(":")
        if len(parts) < 2:
            return ""
        fname = parts[0]
        try:
            line_no = int(parts[1])
        except ValueError:
            return ""
        lines = self._read_rtl_file(fname)
        if not lines:
            return ""
        lo = max(1, line_no - self.excerpt_radius)
        hi = min(len(lines), line_no + self.excerpt_radius)
        out = [f"// {fname}:{lo}-{hi}"]
        for ln in range(lo, hi + 1):
            marker = ">>" if ln == line_no else "  "
            out.append(f"{marker} {ln:4d}: {lines[ln - 1]}")
        return "\n".join(out)

    def get_point(self, bit_index: int, *, include_excerpt: bool = True) -> UncoveredPointInfo | None:
        info = self.points_by_bit.get(bit_index)
        if info is None:
            return None
        if not include_excerpt or not self.rtl_source_dirs:
            return info
        excerpt = self._slice_excerpt(info.source_locations)
        if not excerpt:
            return info
        return UncoveredPointInfo(
            bit_index=info.bit_index,
            module_name=info.module_name,
            instance_path=info.instance_path,
            signal_path=info.signal_path,
            family=info.family,
            proc_index=info.proc_index,
            region_id=info.region_id,
            point_index=info.point_index,
            source_locations=info.source_locations,
            decisions_summary=info.decisions_summary,
            rtl_excerpt=excerpt,
        )

    def slice_points(self, bits: Iterable[int], *, limit: int = 12) -> list[dict[str, Any]]:
        """Read-only helper exposed to ``stimulus_harness`` via ``tools``."""
        out: list[dict[str, Any]] = []
        for bit in bits:
            if len(out) >= limit:
                break
            info = self.get_point(int(bit), include_excerpt=True)
            if info is not None:
                out.append(info.to_prompt_dict())
        return out

    def build_frontier(
        self,
        union_bitmap: bytes,
        *,
        round_index: int,
        recent_zero_gain_streak: int = 0,
        recent_tags: Sequence[str] = (),
        focus_limit: int = 12,
    ) -> CoverageFrontier:
        covered_total = 0
        module_gaps: list[ModuleGap] = []
        uncovered_by_mod: dict[str, list[int]] = {}

        for mod_name, bits in sorted(self.bits_by_module.items()):
            uncov: list[int] = []
            cov = 0
            for b in bits:
                if bit_is_set(union_bitmap, b):
                    cov += 1
                else:
                    uncov.append(b)
            covered_total += cov
            if uncov:
                uncovered_by_mod[mod_name] = uncov
            module_gaps.append(
                ModuleGap(
                    module_name=mod_name,
                    covered=cov,
                    total=len(bits),
                    uncovered_bits=tuple(uncov),
                )
            )

        # Rank modules with the most uncovered points first
        module_gaps.sort(key=lambda g: (-g.uncovered, g.module_name))

        # Round-robin pick diverse focus points across top uncovered modules
        focus_bits: list[int] = []
        active_mods = [g.module_name for g in module_gaps if g.uncovered > 0]
        cursor = 0
        while len(focus_bits) < focus_limit and active_mods:
            progressed = False
            for mname in list(active_mods):
                ulist = uncovered_by_mod.get(mname, [])
                if cursor < len(ulist):
                    focus_bits.append(ulist[cursor])
                    progressed = True
                    if len(focus_bits) >= focus_limit:
                        break
            if not progressed:
                break
            cursor += 1

        focus_infos = tuple(
            info
            for b in focus_bits
            if (info := self.get_point(b, include_excerpt=True)) is not None
        )
        pct = round(100.0 * covered_total / self.total_points, 2) if self.total_points else 0.0
        return CoverageFrontier(
            round_index=round_index,
            total_points=self.total_points,
            covered_points=covered_total,
            coverage_percent=pct,
            uncovered_count=self.total_points - covered_total,
            top_module_gaps=tuple(module_gaps),
            focus_points=focus_infos,
            recent_zero_gain_streak=recent_zero_gain_streak,
            control_schema_hints=dict(DEFAULT_CONTROL_HINTS),
            recent_tags=tuple(recent_tags[-256:]),
        )
