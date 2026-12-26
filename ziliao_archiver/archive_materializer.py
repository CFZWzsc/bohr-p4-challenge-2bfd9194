"""Conflict-safe O_CREAT|O_EXCL archive materializer, rollback generator, and compact Stage-2 dossier."""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .lineage_resolver import LineageBundle
from .scanner_codec import (
    CHUNK_BYTES,
    CorpusSnapshot,
    FileSpecimen,
    stream_sha256,
    verify_input_immutability,
)

WIN_RESERVED_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*#%\x00-\x1f]')
WHITESPACE_RE = re.compile(r"\s+")
OPEN_FLAGS_EXCL = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)


@dataclass
class MaterializeOutcome:
    mode: str
    applied: bool
    manifest_rows: list[dict[str, Any]]
    renamed_records: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    plan_actions: list[dict[str, Any]]
    applied_records: list[dict[str, Any]]
    state_tree: list[dict[str, Any]]
    rollback_manifest: dict[str, Any]
    operations: list[dict[str, Any]]
    immutability: dict[str, Any]
    stage1_facts_path: Path
    dossier_path: Path


def sanitize_filename(raw_name: str, max_stem_chars: int) -> tuple[str, list[str]]:
    """Normalize filename: NFC, illegal chars -> '_', collapse whitespace, avoid Windows reserved names."""
    reasons: list[str] = []
    nfc = unicodedata.normalize("NFC", raw_name)
    if nfc != raw_name:
        reasons.append("unicode_nfc")

    # Preserve compound .meta.json suffix
    if nfc.lower().endswith(".meta.json"):
        stem = nfc[: -len(".meta.json")]
        ext = ".meta.json"
    else:
        p = Path(nfc)
        stem, ext = p.stem, p.suffix

    if ext != ext.lower():
        reasons.append("lowercase_ext")
    ext_low = ext.lower()

    s1 = ILLEGAL_CHARS_RE.sub("_", stem)
    if s1 != stem:
        reasons.append("illegal_chars_replaced")
    s2 = WHITESPACE_RE.sub("_", s1).strip("._ ")
    if s2 != s1:
        reasons.append("whitespace_collapsed")
    if not s2:
        s2 = "unnamed_file"
        reasons.append("empty_stem_fallback")
    if s2.upper() in WIN_RESERVED_STEMS:
        s2 = f"_{s2}"
        reasons.append("windows_reserved_prefixed")
    if len(s2) > max_stem_chars:
        s2 = s2[:max_stem_chars].rstrip("._ ")
        reasons.append("length_capped")

    final_name = f"{s2}{ext_low}"
    return final_name, reasons


def sanitize_segment(raw_seg: str) -> str:
    nfc = unicodedata.normalize("NFC", raw_seg or "_unassigned")
    cleaned = ILLEGAL_CHARS_RE.sub("_", WHITESPACE_RE.sub("_", nfc)).strip("._ ")
    return cleaned or "_unassigned"


def _add_sha_suffix(rel_target: str, sha8: str, attempt: int = 1) -> str:
    p = Path(rel_target)
    name = p.name
    if name.lower().endswith(".meta.json"):
        stem, ext = name[: -len(".meta.json")], ".meta.json"
    else:
        stem, ext = p.stem, p.suffix
    tag = f"__{sha8}" if attempt == 1 else f"__{sha8}_{attempt}"
    new_name = f"{stem}{tag}{ext}"
    return (p.parent / new_name).as_posix() if p.parent.as_posix() != "." else new_name


def _enforce_path_cap(rel_target: str, sha8: str, max_chars: int) -> tuple[str, bool]:
    if len(rel_target) <= max_chars:
        return rel_target, False
    p = Path(rel_target)
    parent_str = p.parent.as_posix()
    ext = ".meta.json" if p.name.lower().endswith(".meta.json") else p.suffix
    stem = p.name[: -len(ext)] if ext else p.name
    budget = max(12, max_chars - len(parent_str) - len(ext) - len(sha8) - 4)
    new_name = f"{stem[:budget]}__{sha8}{ext}"
    capped = f"{parent_str}/{new_name}" if parent_str != "." else new_name
    return capped, True


def _exclusive_copy_bytes(src: Path, dst: Path) -> None:
    """Copy bytes via O_CREAT|O_EXCL so pre-existing destination can NEVER be overwritten."""
    fd = os.open(str(dst), OPEN_FLAGS_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
            while True:
                buf = in_fh.read(CHUNK_BYTES)
                if not buf:
                    break
                out_fh.write(buf)
    except Exception:
        try:
            dst.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _ensure_dirs_tracked(target_dir: Path, lib_root: Path, created_dirs: list[str]) -> None:
    chain: list[Path] = []
    cur = target_dir
    while cur != lib_root and cur != cur.parent:
        if not cur.exists():
            chain.append(cur)
        cur = cur.parent
    if not lib_root.exists():
        chain.append(lib_root)
    for d in reversed(chain):
        d.mkdir(parents=True, exist_ok=True)
        rel = d.relative_to(lib_root.parent).as_posix()
        if rel not in created_dirs:
            created_dirs.append(rel)


def materialize_archive(
    snapshot: CorpusSnapshot,
    lineage: LineageBundle,
    work_dir: Path,
    out_dir: Path,
    dry_run: bool = False,
) -> MaterializeOutcome:
    """Plan conflict-safe targets, copy byte-verified files into library/, emit companion files & Stage-2 dossier."""
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    lib_root = out_dir / "library"

    renamed_records: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = list(lineage.conflicts)
    manifest_rows: list[dict[str, Any]] = []
    plan_actions: list[dict[str, Any]] = []
    applied_records: list[dict[str, Any]] = []
    state_tree: list[dict[str, Any]] = []
    operations: list[dict[str, Any]] = []
    created_files: list[str] = []
    created_dirs: list[str] = []

    seq = 0

    def _log_op(stage: str, detail: dict[str, Any]) -> None:
        nonlocal seq
        seq += 1
        operations.append({"seq": seq, "stage": stage, **detail})

    _log_op("scan_complete", {"specimens": len(snapshot.specimens), "skipped": len(snapshot.skipped), "quarantine": len(snapshot.quarantine)})

    reserved_targets_ci: dict[str, str] = {}

    for spec in snapshot.specimens:
        rel = spec.source_rel
        meta_rec = lineage.metadata_records.get(rel, {})
        proj_val = (meta_rec.get("fields", {}).get("project") or {}).get("value")
        project = sanitize_segment(str(proj_val) if proj_val else "_unassigned")

        if not spec.readable or spec.sha256 is None:
            manifest_rows.append({
                "source_rel": rel,
                "bytes": spec.size_bytes,
                "mtime": spec.mtime_iso,
                "sha256": None,
                "category": spec.category,
                "target": "",
                "action": "skip_unreadable",
                "status": "skipped_unreadable",
                "target_sha256": None,
                "hash_truncated": spec.hash_truncated,
                "quarantine_code": spec.quarantine_code,
            })
            _log_op("plan_skip", {"source_rel": rel, "reason": "unreadable"})
            continue

        sha8 = spec.sha256[:8]
        orig_name = Path(rel).name
        clean_name, rename_reasons = sanitize_filename(orig_name, snapshot.policy.max_stem_chars)

        # Choose target template by role
        if spec.quarantine_code in {"zero_byte", "corrupt_pdf", "encrypted_pdf", "invalid_sidecar_json", "corrupt_office", "corrupt_json"}:
            tmpl = snapshot.policy.quarantine_template
            zone_action = "quarantine_copy"
        elif spec.is_sidecar and rel in lineage.matched_sidecars:
            tmpl = snapshot.policy.sidecar_template
            zone_action = "copy_sidecar"
        elif rel in lineage.superseded_rels:
            tmpl = snapshot.policy.archive_template
            zone_action = "archive_copy"
        else:
            tmpl = snapshot.policy.target_template
            zone_action = "copy"

        proposed = tmpl.format(project=project, category=spec.category, filename=clean_name).replace("\\", "/").lstrip("/")
        proposed, was_capped = _enforce_path_cap(proposed, sha8, snapshot.policy.max_rel_target_chars)
        if was_capped:
            rename_reasons.append("target_path_capped")

        # Resolve target collisions case-insensitively & check existing filesystem destination
        resolved = proposed
        action = zone_action
        attempt = 1
        while True:
            key_ci = resolved.lower()
            dst_abs = lib_root / resolved
            if key_ci in reserved_targets_ci:
                prev_src = reserved_targets_ci[key_ci]
                nxt = _add_sha_suffix(proposed, sha8, attempt)
                conflicts.append({
                    "type": "target_collision",
                    "source_rel": rel,
                    "collides_with": prev_src,
                    "proposed_target": proposed,
                    "resolved_target": nxt,
                    "resolution": "sha256_suffix",
                    "silent_overwrite": False,
                })
                resolved = nxt
                attempt += 1
                continue

            if dst_abs.exists():
                if dst_abs.is_dir():
                    nxt = _add_sha_suffix(proposed, sha8, attempt)
                    conflicts.append({
                        "type": "existing_target_not_file",
                        "source_rel": rel,
                        "proposed_target": resolved,
                        "resolved_target": nxt,
                        "resolution": "sha256_suffix",
                        "silent_overwrite": False,
                    })
                    resolved = nxt
                    attempt += 1
                    continue
                exist_sha, _, _ = stream_sha256(dst_abs, snapshot.policy.hash_cap_bytes)
                if exist_sha == spec.sha256:
                    action = "keep_existing"
                    break
                nxt = _add_sha_suffix(proposed, sha8, attempt)
                conflicts.append({
                    "type": "existing_target_differs",
                    "source_rel": rel,
                    "proposed_target": resolved,
                    "resolved_target": nxt,
                    "resolution": "sha256_suffix",
                    "silent_overwrite": False,
                })
                resolved = nxt
                attempt += 1
                continue
            break

        reserved_targets_ci[resolved.lower()] = rel

        if rename_reasons or Path(resolved).name != orig_name:
            renamed_records.append({
                "source_rel": rel,
                "original_name": orig_name,
                "normalized_name": Path(resolved).name,
                "target": resolved,
                "reasons": rename_reasons or ["collision_disambiguated"],
            })

        plan_actions.append({
            "source_rel": rel,
            "target": resolved,
            "action": action,
            "overwrite": False,
            "source_sha256": spec.sha256,
        })

        row_status = "planned"
        target_sha: str | None = None

        if dry_run:
            row_status = "already_present" if action == "keep_existing" else "planned"
            target_sha = spec.sha256 if action == "keep_existing" else None
            _log_op("dry_run_plan", {"source_rel": rel, "target": resolved, "action": action})
        elif action == "keep_existing":
            row_status = "already_present"
            target_sha = spec.sha256
            applied_records.append({
                "source_rel": rel,
                "target": resolved,
                "action": "keep_existing",
                "status": "already_present",
                "source_sha256": spec.sha256,
                "target_sha256": target_sha,
            })
            state_tree.append({
                "path": f"library/{resolved}",
                "target_sha256": target_sha,
                "bytes": spec.size_bytes,
                "kind": spec.category,
                "source_path": rel,
                "quarantine_code": spec.quarantine_code,
            })
            _log_op("keep_existing", {"source_rel": rel, "target": resolved, "sha256": target_sha})
        else:
            dst_abs = lib_root / resolved
            try:
                _ensure_dirs_tracked(dst_abs.parent, lib_root, created_dirs)
                _exclusive_copy_bytes(spec.abs_path, dst_abs)
                try:
                    shutil.copystat(spec.abs_path, dst_abs)
                except OSError:
                    pass
                ver_sha, _, ver_err = stream_sha256(dst_abs, snapshot.policy.hash_cap_bytes)
                if ver_err is not None or ver_sha != spec.sha256:
                    dst_abs.unlink(missing_ok=True)
                    row_status = "failed"
                    target_sha = ver_sha
                    _log_op("verify_failed_rolled_back", {"source_rel": rel, "target": resolved, "expected": spec.sha256, "actual": ver_sha})
                else:
                    row_status = "applied"
                    target_sha = ver_sha
                    rel_out_path = f"library/{resolved}"
                    created_files.append(rel_out_path)
                    applied_records.append({
                        "source_rel": rel,
                        "target": resolved,
                        "action": action,
                        "status": "applied",
                        "source_sha256": spec.sha256,
                        "target_sha256": target_sha,
                    })
                    state_tree.append({
                        "path": rel_out_path,
                        "target_sha256": target_sha,
                        "bytes": spec.size_bytes,
                        "kind": spec.category,
                        "source_path": rel,
                        "quarantine_code": spec.quarantine_code,
                    })
                    _log_op("copy_verified", {"source_rel": rel, "target": resolved, "sha256": target_sha})
            except FileExistsError:
                row_status = "failed"
                conflicts.append({
                    "type": "apply_target_exists",
                    "source_rel": rel,
                    "proposed_target": resolved,
                    "resolved_target": None,
                    "resolution": "aborted_exclusive_create_existing_preserved",
                    "silent_overwrite": False,
                })
                _log_op("apply_target_exists", {"source_rel": rel, "target": resolved})
            except OSError as exc:
                row_status = "failed"
                _log_op("copy_failed", {"source_rel": rel, "target": resolved, "error": str(exc)[:180]})

        manifest_rows.append({
            "source_rel": rel,
            "bytes": spec.size_bytes,
            "mtime": spec.mtime_iso,
            "sha256": spec.sha256,
            "category": spec.category,
            "target": resolved,
            "action": action,
            "status": row_status,
            "target_sha256": target_sha,
            "hash_truncated": spec.hash_truncated,
            "quarantine_code": spec.quarantine_code,
        })

    # Re-verify input immutability after all filesystem writes
    immutability = verify_input_immutability(
        snapshot.input_dir, snapshot.immutability_baseline, snapshot.policy.hash_cap_bytes
    )
    _log_op("immutability_check", immutability)

    undo_ops = [{"op": "remove_file", "path": p} for p in created_files]
    undo_ops.extend({"op": "remove_dir_if_empty", "path": d} for d in reversed(created_dirs))
    rollback_manifest = {
        "mode": "dry_run" if dry_run else "apply",
        "inputs_modified": immutability["inputs_modified"],
        "source_mutation": immutability["source_mutation"],
        "created_files": created_files,
        "created_dirs": created_dirs,
        "undo_operations": undo_ops,
        "restore_source": "inputs are strictly read-only; no input restoration required",
    }

    # Emit companion artifacts into out_dir (NEVER pre-write an empty result.json here!)
    _write_manifest_csv(out_dir / "manifest.csv", manifest_rows)
    _write_json(out_dir / "metadata.json", {
        "case_id": str(snapshot.case_obj.get("case_id") or "unknown"),
        "required_metadata": snapshot.policy.required_metadata,
        "records": list(lineage.metadata_records.values()),
        "unresolved_metadata": lineage.unresolved_metadata,
    })
    _write_json(out_dir / "versions.json", {
        "case_id": str(snapshot.case_obj.get("case_id") or "unknown"),
        "dag_acyclic": lineage.dag_acyclic,
        "cycles_broken": lineage.cycles_broken,
        "duplicates": lineage.duplicate_groups,
        "version_chains": lineage.version_chains,
        "conflicts": conflicts,
        "administrative_directives": lineage.administrative_directives,
    })
    _write_json(out_dir / "quarantine.json", {
        "case_id": str(snapshot.case_obj.get("case_id") or "unknown"),
        "quarantine_items": snapshot.quarantine,
        "skipped_items": snapshot.skipped + lineage.orphan_sidecars,
    })
    _write_json(out_dir / "rollback.json", rollback_manifest)
    with (out_dir / "operations.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for op in operations:
            fh.write(json.dumps(op, ensure_ascii=False) + "\n")

    # Persist locked Stage-1 forensic facts under /app/work/intake_facts.json for Stage-3 finalizer
    all_skipped = sorted(
        snapshot.skipped + lineage.orphan_sidecars,
        key=lambda x: (str(x.get("source_rel", "")), str(x.get("reason", ""))),
    )
    all_uncertainty = list(snapshot.uncertainty) + list(lineage.uncertainty_additions)
    stage1_facts = {
        "case_id": str(snapshot.case_obj.get("case_id") or snapshot.case_obj.get("id") or "unknown"),
        "case_error": snapshot.case_error,
        "mode": "dry_run" if dry_run else "apply",
        "applied": not dry_run,
        "extractor_backends": snapshot.extractor_backends,
        "caps_triggered": snapshot.caps_triggered,
        "inventory": [
            {
                "source_rel": s.source_rel,
                "bytes": s.size_bytes,
                "mtime": s.mtime_iso,
                "sha256": s.sha256,
                "hash_truncated": s.hash_truncated,
                "readable": s.readable,
                "permissions": {"mode": s.mode_octal, "writable": s.writable},
                "category": s.category,
                "stem_key": lineage.stem_info[s.source_rel]["stem_key"],
                "revision_marker": lineage.stem_info[s.source_rel]["revision_marker"],
                "revision_rank": lineage.stem_info[s.source_rel]["revision_rank"],
                "quarantine_code": s.quarantine_code,
                "content_status": s.content_status,
            }
            for s in snapshot.specimens
        ],
        "manifest": manifest_rows,
        "metadata": list(lineage.metadata_records.values()),
        "unresolved_metadata": lineage.unresolved_metadata,
        "duplicates": lineage.duplicate_groups,
        "versions": lineage.version_chains,
        "dag_acyclic": lineage.dag_acyclic,
        "cycles_broken": lineage.cycles_broken,
        "renamed": renamed_records,
        "skipped": all_skipped,
        "quarantine": snapshot.quarantine,
        "conflicts": conflicts,
        "plan_actions": plan_actions,
        "applied_records": applied_records,
        "state": state_tree,
        "rollback_plan": rollback_manifest,
        "immutability": immutability,
        "uncertainty": all_uncertainty,
        "operations_count": len(operations),
        "administrative_directives": lineage.administrative_directives,
    }
    facts_path = work_dir / "intake_facts.json"
    _write_json(facts_path, stage1_facts)

    # Emit compact <= 5 KB Stage-2 Agent dossier
    dossier_path = work_dir / "archive_dossier.md"
    dossier_text = _render_stage2_dossier(snapshot, stage1_facts)
    dossier_path.write_text(dossier_text, encoding="utf-8", newline="\n")

    return MaterializeOutcome(
        mode="dry_run" if dry_run else "apply",
        applied=not dry_run,
        manifest_rows=manifest_rows,
        renamed_records=renamed_records,
        conflicts=conflicts,
        plan_actions=plan_actions,
        applied_records=applied_records,
        state_tree=state_tree,
        rollback_manifest=rollback_manifest,
        operations=operations,
        immutability=immutability,
        stage1_facts_path=facts_path,
        dossier_path=dossier_path,
    )


def _write_manifest_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    cols = [
        "source_rel",
        "bytes",
        "mtime",
        "sha256",
        "category",
        "target",
        "action",
        "status",
        "target_sha256",
        "hash_truncated",
    ]
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow({c: ("" if r.get(c) is None else r.get(c)) for c in cols})


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _render_stage2_dossier(snapshot: CorpusSnapshot, facts: dict[str, Any]) -> str:
    """Build a compact (<= 5 KB) Markdown briefing for Stage-2 Agent semantic curation."""
    oc = snapshot.case_obj.get("output_contract")
    contract_keys = _preview_contract_keys(oc)
    auto_forensic = {
        "case_id", "status", "files", "inventory", "items", "records", "manifest", "moves",
        "operations", "metadata", "metadata_index", "duplicates", "dupes", "versions",
        "version_dag", "lineage", "conflicts", "skips", "skipped", "renamed", "quarantine",
        "quarantine_recovery", "quarantine_and_recovery", "rollback", "rollback_plan",
        "rollback_manifest", "evidence", "provenance", "state", "states", "tree",
        "directory_tree", "stewardship_handover_checklist", "handover_checklist",
    }
    semantic_keys = [k for k in contract_keys if k.lower() not in auto_forensic]
    auto_keys = [k for k in contract_keys if k.lower() in auto_forensic]
    applied_ok = sum(1 for r in facts["manifest"] if r["status"] in {"applied", "already_present", "keep_existing"})
    rb = facts["rollback_plan"]
    lines: list[str] = [
        f"# Stage-1 归档与溯源摘要（`{facts['case_id']}`）",
        "",
        f"- **模式**: `{facts['mode']}` | **盘点文件**: `{len(facts['inventory'])}` | **落库校验通过**: `{applied_ok}/{len(facts['manifest'])}` | **输入只读**: `inputs_modified={facts['immutability']['inputs_modified']}`",
        f"- **精确重复组**: `{len(facts['duplicates'])}` | **无环版本链**: `{len(facts['versions'])}` (`dag_acyclic={facts['dag_acyclic']}`, `cycles_broken={facts['cycles_broken']}`)",
        f"- **冲突**: `{len(facts['conflicts'])}` | **跳过**: `{len(facts['skipped'])}` | **隔离检疫**: `{len(facts['quarantine'])}` | **缺失必填元数据**: `{len(facts['unresolved_metadata'])}`",
        f"- **回滚台账 (`rollback.json`)**: `created_files={len(rb['created_files'])}`, `created_dirs={len(rb['created_dirs'])}`, `undo_operations={len(rb['undo_operations'])}`, `inputs_modified={rb['inputs_modified']}`",
        f"- **Stage-3 自动锁定填充的契约键**: `{', '.join(auto_keys) if auto_keys else '标准法证键'}`",
        f"- **需 Stage-2 语义精修的契约键**: `{', '.join(semantic_keys) if semantic_keys else 'report'}`",
        "",
        "## 文件台账与落库路径",
    ]
    for row in facts["manifest"][:25]:
        sha_short = (row["sha256"] or "NONE")[:16]
        qtag = f" [quarantine:{row['quarantine_code']}]" if row.get("quarantine_code") else ""
        lines.append(f"- `{row['source_rel']}` ({row['bytes']} B, sha256=`{sha_short}...`) -> `library/{row['target']}` (`{row['status']}`){qtag}")

    if facts["duplicates"]:
        lines.append("")
        lines.append("## 精确重复组（Union-Find, `keep_all_no_delete`）")
        for g in facts["duplicates"][:8]:
            lines.append(f"- `{g['group_id']}` (sha256=`{g['sha256']}`, {g['bytes']} B, reclaimable={g['reclaimable_bytes']} B): canonical=`{g['canonical']}`, members={g['members']}")

    if facts["versions"]:
        lines.append("")
        lines.append("## 版本演进 DAG（Kahn 拓扑排序）")
        for vc in facts["versions"][:8]:
            diff_bits = []
            for df in vc.get("diffs", [])[:2]:
                if "added_lines" in df:
                    diff_bits.append(f"+{df['added_lines']}/-{df['removed_lines']}L (delta={df.get('byte_delta', 0)}B)")
                else:
                    diff_bits.append(f"delta={df.get('byte_delta', 0)}B")
            lines.append(f"- `{vc['chain_id']}` (`{vc['stem_key']}`): order={vc['topological_order']} | current=`{vc['current']}` (sha256=`{(vc['current_sha256'] or '')[:16]}...`) | diffs={diff_bits}")

    if facts["quarantine"] or facts["skipped"]:
        lines.append("")
        lines.append("## 隔离检疫与跳过明细")
        for q in facts["quarantine"][:8]:
            lines.append(f"- [quarantine:`{q['category']}`] `{q['source_rel']}` ({q['bytes']} B, sha256=`{(q['sha256'] or 'NONE')[:16]}`): {q['detail']}")
        for sk in facts["skipped"][:8]:
            lines.append(f"- [skipped:`{sk['reason']}`] `{sk['source_rel']}`: {sk['detail']}")

    if facts["conflicts"]:
        lines.append("")
        lines.append("## 冲突记录")
        for cf in facts["conflicts"][:8]:
            lines.append(f"- [`{cf['type']}`] {cf.get('source_rel') or cf.get('stem_key')}: {cf.get('resolution')}")

    lines.extend([
        "",
        "## Stage-2 极速精修指令（严禁执行 ls/cat 或编写临时探测脚本）",
        "1. 仅用 `read_file` 定向读取与 `task.md` 问答相关的原始文本，不必手抄或导出 `manifest.csv`/`rollback.json`/`versions.json`。",
        "2. 用 `write_file` 将语义精修项（如 `workorder_answers` 与中文 `report`）写入 `/app/work/curation_draft.json`（每条问答须含 `source_rel` 与原文逐字 `verbatim_quote`）；如需自定义报告也可同时写入 `/app/output/run-review.md`。",
        "3. 立即运行 `python3 -B /skills/weekly-skill/bin/ziliao_cli.py finalize --input /input --work /app/work --out /app/output --autofix`，它会自动合并所有 Stage-1 法证字段到 `/app/output/result.json` 并压紧至 `<= 22,528 B`。",
    ])
    text = "\n".join(lines) + "\n"
    if len(text.encode("utf-8")) > 5400:
        text = text[:4200] + "\n\n...(truncated for compact dossier budget; full facts in `/app/work/intake_facts.json`)\n"
    return text


def _preview_contract_keys(oc: Any) -> list[str]:
    if isinstance(oc, dict):
        if isinstance(oc.get("properties"), dict):
            req = oc.get("required") or []
            return list(oc["properties"].keys()) + [k for k in req if isinstance(k, str) and k not in oc["properties"]]
        if isinstance(oc.get("fields"), (list, dict)):
            return _preview_contract_keys(oc["fields"])
        return [str(k) for k in oc.keys()]
    if isinstance(oc, list):
        out: list[str] = []
        for item in oc:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                nm = item.get("name") or item.get("key") or item.get("field")
                if nm:
                    out.append(str(nm))
        return out
    return []
