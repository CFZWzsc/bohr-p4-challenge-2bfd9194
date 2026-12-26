#!/usr/bin/env python3
"""Safe single-command wrapper for offline 3-state smoke validation (normal / missing / empty)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parents[1]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from bin.ziliao_cli import run_selftest  # noqa: E402
from ziliao_archiver.archive_materializer import materialize_archive  # noqa: E402
from ziliao_archiver.contract_finalizer import finalize_package  # noqa: E402
from ziliao_archiver.lineage_resolver import resolve_lineage  # noqa: E402
from ziliao_archiver.scanner_codec import scan_corpus  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Safe offline wrapper for 3-state smoke tests")
    ap.add_argument("--case", type=Path, default=None, help="Path to case.json")
    ap.add_argument("--output", type=Path, default=None, help="Target result.json output path")
    ap.add_argument("--selftest", action="store_true", help="Run built-in 6-scenario selftest")
    args = ap.parse_args()

    try:
        if args.selftest:
            return run_selftest()
        if args.case is None or args.output is None:
            ap.print_help()
            return 0
        out_path = args.output.resolve()
        out_dir = out_path.parent
        work_dir = out_dir.parent / "work"
        in_dir = args.case.resolve().parent if args.case.exists() else (out_dir.parent / "_missing_case_dir")

        if args.case.exists():
            snap = scan_corpus(in_dir)
            lin = resolve_lineage(snap)
            materialize_archive(snap, lin, work_dir, out_dir, dry_run=False)
        rep = finalize_package(in_dir, work_dir, out_dir, autofix=True)
        # Ensure exact requested --output path exists even if caller named it differently
        produced = out_dir / "result.json"
        if produced.is_file() and produced.resolve() != out_path:
            out_path.write_text(produced.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        print(json.dumps({"ok": rep["ok"], "status": rep["status"], "bytes": rep["result_bytes"]}, ensure_ascii=False))
        return 0
    except Exception as exc:
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps({"case_id": "unknown", "status": "failed", "error": str(exc)[:200]}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
