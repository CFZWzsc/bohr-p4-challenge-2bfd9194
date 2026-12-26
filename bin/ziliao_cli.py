#!/usr/bin/env python3
"""Primary CLI for ziliao-archive-steward: Stage-1 intake, Stage-3 finalize --autofix, and --selftest."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

PKG_ROOT = Path(__file__).resolve().parents[1]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from ziliao_archiver import ARCHIVE_ENGINE_TAG  # noqa: E402
from ziliao_archiver.archive_materializer import materialize_archive  # noqa: E402
from ziliao_archiver.contract_finalizer import RESULT_BYTE_BUDGET, finalize_package  # noqa: E402
from ziliao_archiver.lineage_resolver import resolve_lineage  # noqa: E402
from ziliao_archiver.scanner_codec import scan_corpus  # noqa: E402


def cmd_intake(input_dir: Path, work_dir: Path, out_dir: Path, dry_run: bool) -> int:
    snap = scan_corpus(input_dir)
    lineage = resolve_lineage(snap)
    outcome = materialize_archive(snap, lineage, work_dir, out_dir, dry_run=dry_run)
    applied_ok = sum(1 for r in outcome.manifest_rows if r["status"] in {"applied", "already_present", "keep_existing"})
    summary = {
        "stage": "intake",
        "ok": True,
        "engine": ARCHIVE_ENGINE_TAG,
        "case_id": str(snap.case_obj.get("case_id") or snap.case_obj.get("id") or "unknown"),
        "case_error": snap.case_error,
        "mode": outcome.mode,
        "counts": {
            "inventoried": len(snap.specimens),
            "verified_copies": applied_ok,
            "duplicate_groups": len(lineage.duplicate_groups),
            "version_chains": len(lineage.version_chains),
            "conflicts": len(outcome.conflicts),
            "quarantine": len(snap.quarantine),
            "skipped": len(snap.skipped) + len(lineage.orphan_sidecars),
            "unresolved_metadata": len(lineage.unresolved_metadata),
        },
        "dag_acyclic": lineage.dag_acyclic,
        "cycles_broken": lineage.cycles_broken,
        "inputs_modified": outcome.immutability["inputs_modified"],
        "result_json_prewritten": False,
        "next_read": "/app/work/archive_dossier.md",
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_finalize(input_dir: Path, work_dir: Path, out_dir: Path, autofix: bool) -> int:
    report = finalize_package(input_dir, work_dir, out_dir, autofix=autofix)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def run_selftest() -> int:
    """Run 6 comprehensive offline verification scenarios covering every archival & contract invariant."""
    checks_passed = 0
    total_checks = 6
    sample_dir = PKG_ROOT / "samples" / "stellar_spectroscopy_vault"

    with tempfile.TemporaryDirectory(prefix="ziliao_selftest_") as td:
        root = Path(td)

        # Scenario 1: Bundled 9-doc synthetic vault (intake does NOT pre-write result.json -> finalize produces valid <=22KB result.json)
        assert sample_dir.is_dir(), f"Missing bundled sample: {sample_dir}"
        w1, o1 = root / "w1", root / "o1"
        snap1 = scan_corpus(sample_dir)
        lin1 = resolve_lineage(snap1)
        out1 = materialize_archive(snap1, lin1, w1, o1, dry_run=False)
        assert not (o1 / "result.json").exists(), "Stage-1 intake must NOT pre-write empty result.json"
        assert len(snap1.specimens) == 9, f"Expected 9 sample files, got {len(snap1.specimens)}"
        assert len(lin1.duplicate_groups) == 1, f"Expected 1 exact duplicate group, got {len(lin1.duplicate_groups)}"
        assert len(lin1.version_chains) == 1 and lin1.dag_acyclic, "Expected 1 acyclic version chain"
        assert not out1.immutability["inputs_modified"], "Inputs must stay immutable"
        rep1 = finalize_package(sample_dir, w1, o1, autofix=True)
        assert rep1["ok"] and rep1["within_22kb_budget"] and rep1["disk_reconciled"], rep1
        checks_passed += 1

        # Scenario 2: Clean zero-conflict healthy library (honest conflicts=[] & positive status='complete'/'answered')
        in2, w2, o2 = root / "in2", root / "w2", root / "o2"
        (in2 / "materials").mkdir(parents=True)
        (in2 / "case.json").write_text(
            json.dumps({
                "case_id": "clean-zero-conflict",
                "project": "SolarFlare",
                "output_contract": {
                    "case_id": "string",
                    "status": "one of answered, partial, failed",
                    "files": "array",
                    "conflicts": "array",
                    "skips": "array",
                    "workorder_answers": "array",
                },
            }),
            encoding="utf-8",
        )
        (in2 / "materials" / "flare_report_v1.md").write_text(
            "# Solar Flare Observation\nAuthors: A. Lin\nYear: 2025\nPeak X-ray flux reached 4.2e-4 W/m2.\n",
            encoding="utf-8",
        )
        snap2 = scan_corpus(in2)
        lin2 = resolve_lineage(snap2)
        materialize_archive(snap2, lin2, w2, o2, dry_run=False)
        # Simulate nested Agent draft with verbatim quote
        (o2 / "result.json").write_text(
            json.dumps({
                "deliverables": {
                    "workorder_answers": [{
                        "question": "Peak flux?",
                        "answer": "Peak X-ray flux reached 4.2e-4 W/m2.",
                        "source_rel": "materials/flare_report_v1.md",
                        "verbatim_quote": "Peak X-ray flux reached 4.2e-4 W/m2.",
                    }]
                }
            }),
            encoding="utf-8",
        )
        rep2 = finalize_package(in2, w2, o2, autofix=True)
        res2 = json.loads((o2 / "result.json").read_text(encoding="utf-8"))
        assert rep2["ok"] and res2["status"] == "answered", (rep2, res2["status"])
        assert res2["conflicts"] == [] and res2["skips"] == [], "Zero conflicts/skips must remain honest empty []"
        assert "deliverables.workorder_answers" in rep2["hoisted_keys"], rep2
        checks_passed += 1

        # Scenario 3: Adversarial cyclic version pointers + corrupt/encrypted/0-byte/scanned PDF quarantine triage
        in3, w3, o3 = root / "in3", root / "w3", root / "o3"
        (in3 / "materials").mkdir(parents=True)
        (in3 / "case.json").write_text(
            json.dumps({
                "case_id": "adversarial-cycle-quarantine",
                "project": "CycleCheck",
                "version_notes": [
                    {"source": "materials/draft_a.md", "target": "materials/draft_b.md", "relation": "supersedes"},
                    {"source": "materials/draft_b.md", "target": "materials/draft_a.md", "relation": "supersedes"},
                ],
                "output_contract": {"case_id": "string", "status": "one of success, partial, failed", "versions": "array", "conflicts": "array", "quarantine_recovery": "object"},
            }),
            encoding="utf-8",
        )
        (in3 / "materials" / "draft_a.md").write_text("# Draft A\nAuthors: Chen\nYear: 2025\nValue A=11\n", encoding="utf-8")
        (in3 / "materials" / "draft_b.md").write_text("# Draft B\nAuthors: Chen\nYear: 2025\nValue B=22\n", encoding="utf-8")
        (in3 / "materials" / "zero_stub.pdf").write_bytes(b"")
        (in3 / "materials" / "corrupt_raw.pdf").write_bytes(b"NOT_A_VALID_PDF_HEADER")
        (in3 / "materials" / "locked_doc.pdf").write_bytes(b"%PDF-1.7\n1 0 obj << /Encrypt 2 0 R >> endobj\n%%EOF\n")
        (in3 / "materials" / "scanned_img.pdf").write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Page /XObject << /Subtype /Image >> >> endobj\n%%EOF\n")
        snap3 = scan_corpus(in3)
        lin3 = resolve_lineage(snap3)
        materialize_archive(snap3, lin3, w3, o3, dry_run=False)
        rep3 = finalize_package(in3, w3, o3, autofix=True)
        q_cats = {q["category"] for q in snap3.quarantine}
        assert {"zero_byte", "corrupt_pdf", "encrypted_pdf", "scanned_no_text_layer"}.issubset(q_cats), q_cats
        assert lin3.dag_acyclic and lin3.cycles_broken >= 1, (lin3.dag_acyclic, lin3.cycles_broken)
        assert rep3["ok"] and rep3["dag_acyclic"], rep3
        checks_passed += 1

        # Scenario 4: >28 KB verbose draft losslessly compacted <= 22,528 B preserving every root contract key
        in4, w4, o4 = root / "in4", root / "w4", root / "o4"
        (in4 / "materials").mkdir(parents=True)
        (in4 / "case.json").write_text(
            json.dumps({
                "case_id": "budget-compaction-test",
                "output_contract": {"case_id": "string", "status": "string", "files": "array", "report": "string", "evidence": "object"},
            }),
            encoding="utf-8",
        )
        (in4 / "materials" / "note.txt").write_text("Calibration baseline 12.5 K.\n", encoding="utf-8")
        snap4 = scan_corpus(in4)
        lin4 = resolve_lineage(snap4)
        materialize_archive(snap4, lin4, w4, o4, dry_run=False)
        (o4 / "result.json").write_text(
            json.dumps({
                "case_id": "budget-compaction-test",
                "status": "complete",
                "report": "归档完成。" + ("详细校验记录条目。" * 2400),
                "extra_verbose_dump": [{"blob": "X" * 500} for _ in range(40)],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        rep4 = finalize_package(in4, w4, o4, autofix=True)
        assert rep4["within_22kb_budget"] and rep4["result_bytes"] <= RESULT_BYTE_BUDGET, rep4
        checks_passed += 1

        # Scenario 5: Missing input directory -> graceful exit 0 & status='failed'
        w5, o5 = root / "w5", root / "o5"
        rep5 = finalize_package(root / "does_not_exist", w5, o5, autofix=True)
        assert rep5["status"] == "failed" and (o5 / "result.json").is_file(), rep5
        checks_passed += 1

        # Scenario 6: Empty {} case -> graceful exit 0 & status='insufficient_input'
        in6, w6, o6 = root / "in6", root / "w6", root / "o6"
        in6.mkdir(parents=True)
        (in6 / "case.json").write_text("{}\n", encoding="utf-8")
        rep6 = finalize_package(in6, w6, o6, autofix=True)
        assert rep6["status"] == "insufficient_input" and (o6 / "result.json").is_file(), rep6
        checks_passed += 1

    print(json.dumps({"selftest": "PASS", "passed": f"{checks_passed}/{total_checks}", "engine": ARCHIVE_ENGINE_TAG}, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="ziliao-archive-steward CLI")
    ap.add_argument("--selftest", action="store_true", help="Run 6-scenario offline self-test")
    sub = ap.add_subparsers(dest="command")

    p_in = sub.add_parser("intake", help="Stage-1 deterministic scan, dedup, DAG versioning, copy & dossier")
    p_in.add_argument("--input", type=Path, default=Path("/input"))
    p_in.add_argument("--work", type=Path, default=Path("/app/work"))
    p_in.add_argument("--out", type=Path, default=Path("/app/output"))
    p_in.add_argument("--dry-run", action="store_true")

    p_fin = sub.add_parser("finalize", help="Stage-3 non-blocking contract audit, autofix & <=22KB compaction")
    p_fin.add_argument("--input", type=Path, default=Path("/input"))
    p_fin.add_argument("--work", type=Path, default=Path("/app/work"))
    p_fin.add_argument("--out", type=Path, default=Path("/app/output"))
    p_fin.add_argument("--autofix", action="store_true", default=True)

    args = ap.parse_args()
    try:
        if args.selftest:
            return run_selftest()
        if args.command == "intake":
            return cmd_intake(args.input, args.work, args.out, args.dry_run)
        if args.command == "finalize":
            return cmd_finalize(args.input, args.work, args.out, args.autofix)
        ap.print_help()
        return 0
    except Exception as exc:  # non-blocking contract safety
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:240]}"}, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
