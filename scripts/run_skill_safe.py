#!/usr/bin/env python3
"""Safe OAIS ISO 14721 + Dublin Core archival steward CLI (ingest / verify / check / selftest / --case)."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
PKG_DIR = Path(__file__).resolve().parents[1]
if str(PKG_DIR) not in sys.path:
    sys.path.insert(0, str(PKG_DIR))

from archival_steward import (  # noqa: E402
    DEFAULT_BYTE_BUDGET,
    ArchiveMaterializer,
    ContractPackager,
    CorpusLedgerBuilder,
    LineageGraphEngine,
    audit_result_file,
)


def run_steward_pipeline(
    input_dir: Path,
    work_dir: Path,
    out_dir: Path,
    case_path: Path | None = None,
    result_path: Path | None = None,
    byte_cap: int = DEFAULT_BYTE_BUDGET,
    dry_run: bool = False,
    invocation_cmd: str = "run_skill_safe.py ingest",
) -> dict[str, Any]:
    builder = CorpusLedgerBuilder(input_dir=input_dir, case_path=case_path, dry_run=dry_run)
    inventory = builder.build()
    lineage = LineageGraphEngine(inventory).solve()
    ledger = ArchiveMaterializer(inventory, lineage, out_dir=out_dir).execute(builder)
    outcome = ContractPackager(
        inventory=inventory,
        lineage=lineage,
        ledger=ledger,
        work_dir=work_dir,
        out_dir=out_dir,
        result_path=result_path,
        byte_budget=byte_cap,
        invocation_cmd=invocation_cmd,
    ).package()
    return outcome.to_compact_dict()


def run_self_verification() -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="archival_steward_test_") as td:
        root = Path(td)

        # 1. Full adversarial corpus: duplicates, v1->v2->final, cycle note, stem_ambiguity,
        #    0-byte CSV, malformed sidecar, orphan sidecar, corrupt PDF, CJK+# note, metadata.json {"files": ...}
        c1_in = root / "case1_in"
        c1_mat = c1_in / "materials"
        for sub in ("papers", "data", "sidecars", "notes", "drafts", "raw"):
            (c1_mat / sub).mkdir(parents=True)

        (c1_mat / "papers" / "2026_Lin_Beamline_v1_draft.md").write_text(
            "# Beamline Draft\nYear: 2026\nDOI: 10.8888/xanes.01\nFe K-edge = 7111.4 eV\n", encoding="utf-8"
        )
        final_body = "# Beamline Final\nYear: 2026\nDOI: 10.8888/xanes.01\nFe K-edge = 7112.0 eV\n"
        (c1_mat / "papers" / "2026_Lin_Beamline_final.md").write_text(final_body, encoding="utf-8")
        (c1_mat / "papers" / "beamline_exact_mirror.md").write_text(final_body, encoding="utf-8")
        (c1_mat / "papers" / "2026_Lin_Beamline_final.md.meta.json").write_text(
            json.dumps({"title": "Fe K-edge Beamline Calibration", "authors": ["Lin, Wei"], "year": 2026, "doi": "10.8888/xanes.01"}),
            encoding="utf-8",
        )
        (c1_mat / "data" / "zero_detector.csv").write_bytes(b"")
        (c1_mat / "data" / "broken_scan.pdf").write_bytes(b"TRUNCATED_NOT_PDF")
        (c1_mat / "sidecars" / "broken_meta.meta.json").write_text("{invalid json", encoding="utf-8")
        (c1_mat / "sidecars" / "unmatched_ghost.meta.json").write_text(json.dumps({"title": "Orphan Sidecar"}), encoding="utf-8")
        (c1_mat / "drafts" / "beam_log.md").write_text("Draft beamline shift log 101\n", encoding="utf-8")
        (c1_mat / "raw" / "beam_log.md").write_text("Raw beamline shift log 202\n", encoding="utf-8")
        (c1_mat / "notes" / "线站日志 2026 #7.txt").write_text(
            "标题: 线站标定\n2026_Lin_Beamline_final.md supersedes 2026_Lin_Beamline_v1_draft.md\n"
            "2026_Lin_Beamline_v1_draft.md supersedes 2026_Lin_Beamline_final.md\n",
            encoding="utf-8",
        )
        (c1_mat / "metadata.json").write_text(
            json.dumps({"files": {"materials/drafts/beam_log.md": {"title": "Shift Log Draft", "authors": ["Lin"], "year": 2026}}}),
            encoding="utf-8",
        )
        (c1_in / "case.json").write_text(
            json.dumps({
                "case_id": "selftest-adversarial-01",
                "project": "BeamlineVault",
                "input_dir": "materials",
                "output_contract": {
                    "case_id": "string",
                    "status": "one of answered, partial, failed, insufficient_input",
                    "files": "array of files",
                    "manifest": "array of manifest rows",
                    "duplicates": "array of exact duplicates",
                    "versions": "array of acyclic version chains",
                    "conflicts": "array of conflicts",
                    "skips": "array of skipped items",
                    "quarantine_recovery": "object of quarantine",
                    "workorder_answers": "array of grounded answers",
                    "rollback_manifest": "object of rollback",
                    "evidence": "object of evidence",
                    "state": "array of state",
                    "report": "string summary",
                },
            }),
            encoding="utf-8",
        )
        (c1_in / "task.md").write_text("Q1: 哪份是当前定稿以及 Fe K-edge 吸收边能量是多少？\n", encoding="utf-8")
        r1 = run_steward_pipeline(c1_in, root / "c1_work", root / "c1_out")
        c1_audit = audit_result_file(root / "c1_out" / "result.json", input_dir=c1_in)
        c1_res = json.loads((root / "c1_out" / "result.json").read_text(encoding="utf-8"))
        c1_ok = (
            r1["ok"]
            and c1_audit.ok
            and r1["status"] == "answered"
            and r1["files_total"] == 12
            and r1["verified_hashes"] == 12
            and r1["quarantined"] == 3
            and r1["duplicates"] == 1
            and r1["conflicts"] >= 2  # cycle_broken + stem_ambiguity + target_collision
            and r1["dag_acyclic"]
            and not r1["inputs_modified"]
            and r1["within_budget"]
            and all("permissions" in f for f in c1_res["files"])
        )
        results.append({"case": "adversarial_full", "pass": c1_ok, "summary": r1})

        # 2. Missing input directory -> status=failed
        r2 = run_steward_pipeline(root / "nonexistent_dir", root / "c2_work", root / "c2_out")
        results.append({"case": "missing_input", "pass": r2["status"] == "failed" and r2["within_budget"], "summary": r2})

        # 3. Empty {} case.json -> status=insufficient_input
        c3_in = root / "case3_in"
        c3_in.mkdir()
        (c3_in / "case.json").write_text("{}\n", encoding="utf-8")
        r3 = run_steward_pipeline(c3_in, root / "c3_work", root / "c3_out")
        results.append({"case": "empty_corpus", "pass": r3["status"] == "insufficient_input" and r3["within_budget"], "summary": r3})

        # 4. 72-file stress test ensuring <=19,500 B budget AND permissions preserved
        c4_in = root / "case4_in"
        c4_mat = c4_in / "materials" / "batch"
        c4_mat.mkdir(parents=True)
        for i in range(72):
            (c4_mat / f"sample_spectrum_{i:03d}.csv").write_text(f"energy_ev,mu\n{7100+i},{0.15+i*0.002:.4f}\n", encoding="utf-8")
        (c4_in / "case.json").write_text(
            json.dumps({
                "case_id": "selftest-stress-72",
                "project": "StressVault",
                "output_contract": {
                    "properties": {
                        "case_id": {"type": "string"},
                        "status": {"type": "string", "enum": ["complete", "partial", "failed"]},
                        "files": {"type": "array"},
                        "manifest": {"type": "array"},
                        "state": {"type": "array"},
                        "rollback_manifest": {"type": "object"},
                        "report": {"type": "string"},
                    },
                    "required": ["case_id", "status", "files", "manifest", "state", "evidence"],
                },
            }),
            encoding="utf-8",
        )
        r4 = run_steward_pipeline(c4_in, root / "c4_work", root / "c4_out")
        c4_res = json.loads((root / "c4_out" / "result.json").read_text(encoding="utf-8"))
        c4_files = [f for f in c4_res["files"] if isinstance(f, dict) and not f.get("_truncated")]
        c4_ok = (
            r4["ok"]
            and r4["within_budget"]
            and r4["result_bytes"] <= DEFAULT_BYTE_BUDGET
            and "evidence" in c4_res
            and all("permissions" in f for f in c4_files)
        )
        results.append({"case": "stress_72_files", "pass": c4_ok, "summary": r4})

    return {"ok": all(r["pass"] for r in results), "checks": results}


def _make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="OAIS ISO 14721 + Dublin Core archival steward CLI")
    p.add_argument("command", nargs="?", choices=("ingest", "verify", "check", "selftest"), default=None)
    p.add_argument("--input", type=Path, default=None, help="Input directory containing case.json and materials")
    p.add_argument("--work", type=Path, default=None, help="Scratch work directory")
    p.add_argument("--out", type=Path, default=None, help="Output deliverables directory")
    p.add_argument("--case", type=Path, default=None, help="Direct case.json path (smoke mode)")
    p.add_argument("--output", type=Path, default=None, help="Direct result.json path or output dir")
    p.add_argument("--result", type=Path, default=None, help="Existing result.json path for check command")
    p.add_argument("--materials", type=Path, default=None, help="Materials directory for check command")
    p.add_argument("--byte-cap", type=int, default=DEFAULT_BYTE_BUDGET, help="Max UTF-8 bytes for result.json (<=19500)")
    p.add_argument("--dry-run", action="store_true", help="Plan placement without writing library/ files")
    p.add_argument("--selftest", action="store_true", help="Run built-in offline verification suite")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _make_parser().parse_args(argv)
    try:
        if args.selftest or args.command == "selftest":
            rep = run_self_verification()
            print(json.dumps(rep, ensure_ascii=False, separators=(",", ":")))
            return 0 if rep["ok"] else 1

        if args.command == "check":
            res_p = (args.result or (args.out / "result.json" if args.out else Path("/app/output/result.json"))).resolve()
            aud = audit_result_file(res_p, input_dir=args.input, materials_dir=args.materials)
            print(json.dumps(aud.to_dict(), ensure_ascii=False, separators=(",", ":")))
            return 0

        if args.case is not None:
            case_file = args.case.resolve()
            in_dir = case_file.parent
            if args.output is not None:
                out_arg = args.output.resolve()
                if out_arg.suffix.lower() == ".json":
                    res_file = out_arg
                    out_dir = out_arg.parent
                else:
                    out_dir = out_arg
                    res_file = out_dir / "result.json"
            else:
                out_dir = (args.out or Path("/app/output")).resolve()
                res_file = out_dir / "result.json"
            work_dir = (args.work or (out_dir.parent / "work")).resolve()
            summary = run_steward_pipeline(
                input_dir=in_dir, work_dir=work_dir, out_dir=out_dir,
                case_path=case_file, result_path=res_file,
                byte_cap=args.byte_cap, dry_run=args.dry_run,
                invocation_cmd=f"run_skill_safe.py --case {case_file.name}",
            )
            print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
            return 0

        in_dir = (args.input or Path("/input")).resolve()
        work_dir = (args.work or Path("/app/work")).resolve()
        out_dir = (args.out or (args.output if args.output and args.output.suffix.lower() != ".json" else Path("/app/output"))).resolve()
        res_file = args.output.resolve() if (args.output and args.output.suffix.lower() == ".json") else (out_dir / "result.json")
        cmd_label = f"run_skill_safe.py {args.command or 'ingest'}" + (" --dry-run" if args.dry_run else "")
        summary = run_steward_pipeline(
            input_dir=in_dir, work_dir=work_dir, out_dir=out_dir,
            case_path=in_dir / "case.json", result_path=res_file,
            byte_cap=args.byte_cap, dry_run=args.dry_run, invocation_cmd=cmd_label,
        )
        print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
        return 0
    except Exception as exc:
        fb_out = args.output if (args.output and args.output.suffix.lower() == ".json") else ((args.out or Path("/app/output")) / "result.json")
        fb_obj = {
            "case_id": "unknown-case",
            "status": "failed",
            "status_reason": f"unhandled_error: {str(exc)[:240]}",
            "uncertainty": [{"kind": "runtime_error", "item": "cli", "detail": str(exc)[:240], "resolution": "Fallback error result emitted"}],
            "missing_information": [],
            "change_log": [],
            "verification": {"passed": False, "inputs_modified": False, "checks": [{"check": "runtime", "pass": False, "detail": str(exc)[:200]}]},
        }
        try:
            fb_out.parent.mkdir(parents=True, exist_ok=True)
            fb_out.write_text(json.dumps(fb_obj, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        except OSError:
            pass
        print(json.dumps({"ok": False, "status": "failed", "error": str(exc)[:200]}, ensure_ascii=False, separators=(",", ":")))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
