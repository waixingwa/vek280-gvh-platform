#!/usr/bin/env python3
"""Build helper for the VEK280 Native JTAG/QDMA hardware project.

Defaults to ``--mode jtag`` (pure USB-JTAG, no QDMA/PCIe IP) while preserving
``--mode dual-qdma`` for future PCIe-attached hosts. Never touches or programs
hardware; defaults to ``--dry-run``.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def build_plan(
    *,
    native_root: Path,
    ibex_src_root: Path,
    out_dir: Path,
    mode: str,
    stage: str,
    vivado: str,
) -> dict:
    tcl = native_root / "hw" / "scripts" / "create_vek280_bd.tcl"
    env_overrides = {
        "AVP_NATIVE_ROOT": str(native_root),
        "AVP_IBEX_SRC_ROOT": str(ibex_src_root),
        "AVP_PROBE_DIR": str(out_dir),
        "AVP_VEK280_MODE": mode,
        "AVP_BD_VALIDATE_ONLY": "1" if stage == "validate-only" else "0",
        "AVP_RUN_SYNTH": "1" if stage in {"synthesis", "implementation", "bitstream"} else "0",
        "AVP_RUN_IMPL": "1" if stage in {"implementation", "bitstream"} else "0",
        "AVP_RUN_BITSTREAM": "1" if stage == "bitstream" else "0",
    }
    command = [
        vivado,
        "-mode",
        "batch",
        "-source",
        str(tcl),
        "-log",
        str(out_dir / "build.log"),
        "-journal",
        str(out_dir / "build.jou"),
    ]
    return {
        "mode": mode,
        "stage": stage,
        "hardware_operations": False,
        "output": str(out_dir),
        "environment": env_overrides,
        "command": command,
    }


def resolve_ibex_src_root(explicit: Path | None) -> Path:
    """Locate upstream lowRISC Ibex vendor primitives without hardcoding legacy repo names."""
    marker = Path("ibex") / "vendor" / "lowrisc_ip" / "ip" / "prim" / "rtl" / "prim_util_pkg.sv"

    def _has_ibex(base: Path) -> bool:
        return (base / marker).is_file() or (base / "pcov_project" / marker).is_file()

    if explicit is not None:
        return explicit.resolve() if explicit.exists() else explicit

    env_val = os.environ.get("AVP_IBEX_SRC_ROOT", "").strip() or os.environ.get("AVP_REPO_ROOT", "").strip()
    if env_val:
        p = Path(env_val)
        return p.resolve() if p.exists() else p

    home = Path.home()
    candidates = [
        home / "vek280-ibex-src",
        *sorted((home / "tmp").glob("*/pcov_project") if (home / "tmp").is_dir() else ()),
        *sorted(home.glob("*/pcov_project") if home.is_dir() else ()),
    ]
    for cand in candidates:
        if _has_ibex(cand):
            return cand.resolve()
    return home / "vek280-ibex-src"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("jtag", "dual-qdma"),
        default="jtag",
        help="hardware master topology (default: jtag; dual-qdma preserves PCIe QDMA 5.0)",
    )
    stage_group = parser.add_mutually_exclusive_group()
    stage_group.add_argument("--dry-run", action="store_true", help="print build plan only (default)")
    stage_group.add_argument("--validate-only", action="store_true", help="run fast BD validation only (~2 min)")
    stage_group.add_argument("--project-only", action="store_true", help="generate Vivado project + BD wrapper")
    stage_group.add_argument("--synthesis", action="store_true", help="run through synthesis + reports")
    stage_group.add_argument("--implementation", action="store_true", help="run through route_design + reports")
    stage_group.add_argument("--bitstream", action="store_true", help="generate local .pdi device image")
    parser.add_argument(
        "--ibex-src-root",
        "--repo-root",
        dest="ibex_src_root",
        type=Path,
        default=None,
        help="path supplying upstream lowRISC Ibex vendor primitives (auto-detected on g10 if omitted)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="empty output build directory (default: hw/build/<mode>)",
    )
    parser.add_argument("--vivado", default=os.environ.get("VIVADO", "vivado"))
    args = parser.parse_args(argv)

    native_root = Path(__file__).resolve().parents[2]
    stage = (
        "bitstream"
        if args.bitstream
        else "implementation"
        if args.implementation
        else "synthesis"
        if args.synthesis
        else "project-only"
        if args.project_only
        else "validate-only"
        if args.validate_only
        else "dry-run"
    )
    out_dir = (args.output or (native_root / "hw" / "build" / f"{args.mode}_{stage}")).resolve()
    ibex_src_root = resolve_ibex_src_root(args.ibex_src_root)
    plan = build_plan(
        native_root=native_root,
        ibex_src_root=ibex_src_root,
        out_dir=out_dir,
        mode=args.mode,
        stage=stage,
        vivado=args.vivado,
    )
    if stage == "dry-run":
        print(json.dumps(plan, indent=2))
        return 0

    if out_dir.exists() and any(out_dir.iterdir()):
        parser.error(f"output directory must be empty or absent: {out_dir}")
    vivado_exe = shutil.which(args.vivado)
    if not vivado_exe:
        parser.error(f"Vivado executable not found: {args.vivado}")
    plan["command"][0] = vivado_exe

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "build_plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    started = datetime.datetime.now().astimezone().isoformat()
    with (out_dir / "build.console.log").open("w", encoding="utf-8") as log:
        proc = subprocess.run(
            plan["command"],
            cwd=out_dir,
            env={**os.environ, **plan["environment"]},
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    status = {
        "mode": args.mode,
        "stage": stage,
        "started_at": started,
        "finished_at": datetime.datetime.now().astimezone().isoformat(),
        "returncode": proc.returncode,
    }
    (out_dir / "build_status.json").write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
