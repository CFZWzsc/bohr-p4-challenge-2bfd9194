#!/usr/bin/env python3
"""Safe OAIS ISO 14721 + Dublin Core research vault CLI (ingest / verify / selftest / --case)."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
PKG_ROOT = Path(__file__).resolve().parents[1]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from oais_vault_kit import (  # noqa: E402
    AipContractCompiler,
    LineageDagSolver,
    QuarantineMaterializer,
    SipCorpusScanner,
)
from oais_vault_kit.aip_manifest_builder import HARD_BYTE_CAP  # noqa: E402


def execute_vault_pipeline(
    input_dir: Path,
    work_dir: Path,
    out_dir: Path,
    case_path: Path | None = None,
    result_path: Path | None = None,
    byte_cap: int = HARD_BYTE_CAP,
) -> dict[str, Any]:
    scanner = SipCorpusScanner(input_dir=input_dir, case_path=case_path)
    bundle = scanner.scan()
    lineage = LineageDagSolver(bundle).solve()
    ledger = QuarantineMaterializer(bundle, lineage, out_dir=out_dir).materialize(scanner)
    outcome = AipContractCompiler(
        bundle=bundle,
        lineage=lineage,
        ledger=ledger,
        work_dir=work_dir,
        out_dir=out_dir,
        result_path=result_path,
        byte_cap=byte_cap,
    ).compile_and_write()
    return outcome.compact_summary()


def run_offline_selftest() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="oais_vault_selftest_") as td:
        root = Path(td)

        # Case 1: Full handover with duplicates, v1->v2->final, broken sidecar, 0-byte CSV, corrupt PDF, and cycle note
        c1_in = root / "c1_in"
        c1_mat = c1_in / "materials"
        (c1_mat / "papers").mkdir(parents=True)
        (c1_mat / "data").mkdir(parents=True)
        (c1_mat / "sidecars").mkdir(parents=True)
        (c1_mat / "notes").mkdir(parents=True)

        (c1_mat / "papers" / "2025_Wu_Spectra_v1.md").write_text("# Spectra Draft\nYear: 2025\nDOI: 10.9999/spec.001\nPeak: 14.2 eV\n", encoding="utf-8")
        v2_txt = "# Spectra Final\nYear: 2025\nDOI: 10.9999/spec.001\nPeak: 14.8 eV\n"
        (c1_mat / "papers" / "2025_Wu_Spectra_final.md").write_text(v2_txt, encoding="utf-8")
        (c1_mat / "papers" / "spectra_mirror_copy.md").write_text(v2_txt, encoding="utf-8")
        (c1_mat / "papers" / "2025_Wu_Spectra_final.md.meta.json").write_text(
            json.dumps({"title": "Spectra Study", "authors": ["Wu, Lin"], "year": 2025, "doi": "10.9999/spec.001"}),
            encoding="utf-8",
        )
        (c1_mat / "data" / "empty_flux.csv").write_bytes(b"")
        (c1_mat / "data" / "bad_scan.pdf").write_bytes(b"NOT_A_PDF_STREAM_BROKEN")
        (c1_mat / "sidecars" / "broken_calib.meta.json").write_text("{broken json", encoding="utf-8")
        (c1_mat / "notes" / "实验笔记 2025 #1.txt").write_text(
            "标题: 校准记录\n2025_Wu_Spectra_final.md supersedes 2025_Wu_Spectra_v1.md\n"
            "2025_Wu_Spectra_v1.md supersedes 2025_Wu_Spectra_final.md\n",
            encoding="utf-8",
        )
        (c1_in / "case.json").write_text(
            json.dumps(
                {
                    "case_id": "selftest-full-01",
                    "project": "SpectraVault",
                    "materials": ["materials"],
                    "output_contract": {
                        "case_id": "string",
                        "status": "one of answered, partial, failed, insufficient_input",
                        "files": "array of files",
                        "manifest": "array of manifest rows",
                        "duplicates": "array of duplicate groups",
                        "versions": "array of version chains",
                        "conflicts": "array of conflicts",
                        "quarantine_recovery": "object of quarantine",
                        "workorder_answers": "array of grounded answers",
                        "evidence": "object of evidence",
                        "state": "array of state",
                        "report": "string summary",
                    },
                }
            ),
            encoding="utf-8",
        )
        (c1_in / "task.md").write_text("Q1: 哪份是当前定稿以及峰值能量是多少？\n", encoding="utf-8")
        r1 = execute_vault_pipeline(c1_in, root / "c1_work", root / "c1_out")
        c1_ok = (
            r1["ok"]
            and r1["status"] == "answered"
            and r1["files_total"] == 8
            and r1["verified_hashes"] == 8
            and r1["quarantined"] == 3
            and r1["duplicates"] == 1
            and r1["dag_acyclic"]
            and not r1["inputs_modified"]
            and r1["within_budget"]
        )
        checks.append({"case": "full_cycle_quarantine", "pass": c1_ok, "summary": r1})

        # Case 2: Missing input directory
        r2 = execute_vault_pipeline(root / "absent_dir", root / "c2_work", root / "c2_out")
        checks.append({"case": "missing_input", "pass": r2["status"] == "failed" and r2["within_budget"], "summary": r2})

        # Case 3: Empty {} case.json with no materials
        c3_in = root / "c3_in"
        c3_in.mkdir()
        (c3_in / "case.json").write_text("{}\n", encoding="utf-8")
        r3 = execute_vault_pipeline(c3_in, root / "c3_work", root / "c3_out")
        checks.append({"case": "empty_corpus", "pass": r3["status"] == "insufficient_input" and r3["within_budget"], "summary": r3})

    return {"ok": all(c["pass"] for c in checks), "checks": checks}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="OAIS ISO 14721 + Dublin Core research vault CLI")
    parser.add_argument("command", nargs="?", choices=("ingest", "verify", "selftest"), default=None)
    parser.add_argument("--input", type=Path, default=None, help="Input directory containing case.json and materials")
    parser.add_argument("--work", type=Path, default=None, help="Scratch work directory")
    parser.add_argument("--out", type=Path, default=None, help="Output deliverables directory")
    parser.add_argument("--case", type=Path, default=None, help="Direct case.json path (smoke-compatible mode)")
    parser.add_argument("--output", type=Path, default=None, help="Direct result.json path or output dir")
    parser.add_argument("--byte-cap", type=int, default=HARD_BYTE_CAP, help="Max UTF-8 bytes for result.json (<=19500)")
    parser.add_argument("--selftest", action="store_true", help="Run offline self-test suite in temp dir")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.selftest or args.command == "selftest":
            report = run_offline_selftest()
            print(json.dumps(report, ensure_ascii=False, separators=(",", ":")))
            return 0 if report["ok"] else 1

        if args.case is not None:
            case_file = args.case.resolve()
            input_dir = case_file.parent
            if args.output is not None:
                out_arg = args.output.resolve()
                if out_arg.suffix.lower() == ".json":
                    result_file = out_arg
                    out_dir = out_arg.parent
                else:
                    out_dir = out_arg
                    result_file = out_dir / "result.json"
            else:
                out_dir = (args.out or Path("/app/output")).resolve()
                result_file = out_dir / "result.json"
            work_dir = (args.work or (out_dir.parent / "work")).resolve()
            summary = execute_vault_pipeline(
                input_dir=input_dir,
                work_dir=work_dir,
                out_dir=out_dir,
                case_path=case_file,
                result_path=result_file,
                byte_cap=args.byte_cap,
            )
            print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
            return 0

        input_dir = (args.input or Path("/input")).resolve()
        work_dir = (args.work or Path("/app/work")).resolve()
        out_dir = (args.out or (args.output if args.output and args.output.suffix.lower() != ".json" else Path("/app/output"))).resolve()
        result_file = args.output.resolve() if (args.output and args.output.suffix.lower() == ".json") else (out_dir / "result.json")
        summary = execute_vault_pipeline(
            input_dir=input_dir,
            work_dir=work_dir,
            out_dir=out_dir,
            case_path=input_dir / "case.json",
            result_path=result_file,
            byte_cap=args.byte_cap,
        )
        print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
        return 0
    except Exception as exc:
        fallback_out = args.output if (args.output and args.output.suffix.lower() == ".json") else ((args.out or Path("/app/output")) / "result.json")
        fallback_payload = {
            "case_id": "unknown-case",
            "status": "failed",
            "status_reason": f"unhandled_error: {exc}",
            "uncertainty": [{"kind": "runtime_error", "detail": str(exc)}],
            "missing_information": [],
            "change_log": [],
            "verification": {"passed": False, "inputs_modified": False},
        }
        try:
            fallback_out.parent.mkdir(parents=True, exist_ok=True)
            fallback_out.write_text(json.dumps(fallback_payload, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        except OSError:
            pass
        print(json.dumps({"ok": False, "status": "failed", "error": str(exc)}, ensure_ascii=False, separators=(",", ":")))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
