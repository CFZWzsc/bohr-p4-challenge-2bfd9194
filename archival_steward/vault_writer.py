"""Exclusive O_EXCL archive writer, quarantine router, path caps, spot-check auditor, and ledger emitter."""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .corpus_ledger import (
    IO_BLOCK_BYTES,
    CorpusInventory,
    CorpusLedgerBuilder,
    DefectCode,
    InventoryEntry,
    SnapshotDigest,
    VaultConfig,
    stream_sha256,
)
from .lineage_engine import LineageSummary

MAX_STEM_CHARS = 120
MAX_TARGET_PATH_CHARS = 240
FORBIDDEN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f#%]+')
WHITESPACE_RUN_RE = re.compile(r"\s+")
WIN_DEVICE_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})

DEFECT_RECOVERY_NOTES: dict[DefectCode, str] = {
    DefectCode.ZERO_BYTE: "Raw 0-byte artifact preserved in _quarantine/; never routed into data/; obtain clean re-export from source instrument.",
    DefectCode.MALFORMED_SIDECAR_JSON: "Malformed JSON sidecar preserved in _quarantine/; repair JSON syntax offline without fabricating missing fields.",
    DefectCode.CORRUPT_PDF: "Damaged PDF container preserved in _quarantine/; re-acquire intact %PDF source; all metadata kept null.",
    DefectCode.ENCRYPTED_PDF: "Encrypted PDF preserved in _quarantine/; supply authorized password offline prior to text indexing.",
    DefectCode.SCAN_NO_TEXT_LAYER: "Image-only scanned PDF preserved in _quarantine/; execute authorized OCR offline instead of guessing text.",
}


class _SafeTemplateMap(dict):
    """Template format_map fallback returning 'unspecified' for unknown placeholders."""

    def __missing__(self, key: str) -> str:
        return "unspecified"


class WriteStatus(str, Enum):
    APPLIED = "applied"
    ALREADY_PRESENT = "already_present"
    PLANNED_DRY_RUN = "planned"
    SKIPPED_UNREADABLE = "skipped_unreadable"
    FAILED = "failed"


@dataclass(slots=True)
class MaterializedRow:
    source_rel: str
    bytes_size: int
    mtime_iso: str
    sha256: str | None
    category: str
    target_rel: str | None
    action: str
    status: WriteStatus
    target_sha256: str | None
    hash_truncated: bool
    sha256_verified: bool
    defect: DefectCode
    quarantined: bool
    renamed_from: str | None = None
    error_detail: str | None = None

    def to_manifest_row(self) -> dict[str, Any]:
        return {
            "source_rel": self.source_rel,
            "bytes": self.bytes_size,
            "mtime": self.mtime_iso,
            "sha256": self.sha256,
            "category": self.category,
            "target": self.target_rel,
            "action": self.action,
            "status": self.status.value,
            "target_sha256": self.target_sha256,
            "hash_truncated": self.hash_truncated,
            "sha256_verified": self.sha256_verified,
            "anomaly": self.defect.value,
        }


@dataclass(slots=True)
class ArchiveExecutionLedger:
    out_dir: Path
    library_dir: Path
    mode: str = "apply"
    applied: bool = True
    rows: list[MaterializedRow] = field(default_factory=list)
    plan_actions: list[dict[str, Any]] = field(default_factory=list)
    quarantine_records: list[dict[str, Any]] = field(default_factory=list)
    renamed_records: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    operations: list[dict[str, Any]] = field(default_factory=list)
    created_files: list[str] = field(default_factory=list)
    created_dirs: list[str] = field(default_factory=list)
    spot_checks: list[dict[str, Any]] = field(default_factory=list)
    post_snapshot: SnapshotDigest | None = None
    inputs_modified: bool = False
    immutability_deltas: list[str] = field(default_factory=list)
    output_writable: bool = True
    fallback_note: str | None = None
    disk_expected: int = 0
    disk_verified: int = 0
    zero_byte_in_data: int = 0
    library_file_count: int = 0


class ArchiveMaterializer:
    """Materializes OAIS archive tree using O_EXCL copy-only placement and post-copy SHA-256 verification."""

    def __init__(self, inventory: CorpusInventory, lineage: LineageSummary, out_dir: Path) -> None:
        self.inventory = inventory
        self.lineage = lineage
        self.out_dir = out_dir
        self.library_dir = out_dir / "library"
        self._seq = 0

    def _tick(self) -> int:
        self._seq += 1
        return self._seq

    @staticmethod
    def normalize_segment(raw: str, is_filename: bool = False) -> tuple[str, list[str]]:
        reasons: list[str] = []
        nfc = unicodedata.normalize("NFC", raw)
        if nfc != raw:
            reasons.append("unicode_nfc")
        cleaned = FORBIDDEN_CHARS_RE.sub("_", nfc)
        if cleaned != nfc:
            reasons.append("illegal_char_replaced")
        collapsed = WHITESPACE_RUN_RE.sub("_", cleaned)
        if collapsed != cleaned:
            reasons.append("whitespace_collapsed")
        collapsed = re.sub(r"_{2,}", "_", collapsed).strip(" ._")
        if not collapsed:
            collapsed = "unnamed_item"
            reasons.append("empty_segment_fallback")

        if is_filename:
            low = collapsed.lower()
            if low.endswith(".meta.json"):
                stem_part = collapsed[:-10]
                ext_part = ".meta.json"
            else:
                p = Path(collapsed)
                stem_part = p.stem
                ext_part = p.suffix.lower()
                if p.suffix and p.suffix != ext_part:
                    reasons.append("extension_lowercased")

            if stem_part.lower() in WIN_DEVICE_NAMES:
                stem_part = f"_{stem_part}"
                reasons.append("windows_reserved_escaped")

            if len(stem_part) > MAX_STEM_CHARS:
                stem_part = stem_part[:MAX_STEM_CHARS].rstrip(" ._") or "truncated_item"
                reasons.append("length_capped")

            collapsed = f"{stem_part}{ext_part}"
        return collapsed, reasons

    @staticmethod
    def _with_sha_suffix(rel_target: str, sha256: str | None, attempt: int = 1) -> str:
        tag = (sha256 or "00000000")[:8]
        suffix_str = f"__{tag}" if attempt == 1 else f"__{tag}_{attempt}"
        p = Path(rel_target)
        nm = p.name
        if nm.lower().endswith(".meta.json"):
            new_nm = f"{nm[:-10]}{suffix_str}.meta.json"
        else:
            new_nm = f"{p.stem}{suffix_str}{p.suffix}"
        return (p.parent / new_nm).as_posix() if str(p.parent) != "." else new_nm

    def _apply_path_length_cap(self, rel_target: str, sha256: str | None) -> tuple[str, bool]:
        full_len = len(str(self.library_dir / rel_target))
        if full_len <= MAX_TARGET_PATH_CHARS and len(rel_target) <= 200:
            return rel_target, False
        p = Path(rel_target)
        parent_str = p.parent.as_posix() if str(p.parent) != "." else ""
        nm = p.name
        is_sc = nm.lower().endswith(".meta.json")
        ext = ".meta.json" if is_sc else p.suffix
        stem = nm[:-10] if is_sc else p.stem
        tag = (sha256 or "00000000")[:8]
        room = max(MAX_TARGET_PATH_CHARS - len(str(self.library_dir)) - len(parent_str) - len(ext) - len(tag) - 6, 12)
        trimmed = f"{stem[:room]}__{tag}{ext}"
        capped_rel = f"{parent_str}/{trimmed}" if parent_str else trimmed
        return capped_rel, True

    @staticmethod
    def _format_template(tmpl: str, ctx: dict[str, str], fallback: str) -> str:
        try:
            return tmpl.format_map(_SafeTemplateMap(ctx))
        except (ValueError, IndexError):
            return fallback

    def _plan_destination(self, entry: InventoryEntry, cfg: VaultConfig) -> tuple[str, str, list[str]]:
        safe_proj, _ = self.normalize_segment(cfg.project, is_filename=False)
        safe_cat, _ = self.normalize_segment(entry.category, is_filename=False)
        safe_name, name_reasons = self.normalize_segment(entry.filename, is_filename=True)

        yr_slot = entry.metadata.get("year")
        inst_slot = entry.metadata.get("instrument")
        auth_slot = entry.metadata.get("authors")
        yr_val = yr_slot.value if yr_slot else None
        inst_val = (inst_slot.value if inst_slot else None) or cfg.instrument
        auth_val = auth_slot.value if auth_slot else None
        first_auth = auth_val[0] if isinstance(auth_val, list) and auth_val else (auth_val if isinstance(auth_val, str) else None)

        ctx = {
            "project": safe_proj,
            "category": safe_cat,
            "filename": safe_name,
            "year": self.normalize_segment(str(yr_val))[0] if yr_val is not None else "unspecified",
            "instrument": self.normalize_segment(str(inst_val))[0] if inst_val else "unspecified",
            "type": safe_cat,
            "datatype": safe_cat,
            "author": self.normalize_segment(str(first_auth))[0] if first_auth else "unspecified",
        }

        if entry.needs_quarantine:
            q_ctx = {**ctx, "category": "_quarantine", "type": "_quarantine", "datatype": "_quarantine"}
            rendered = self._format_template(cfg.quarantine_template, q_ctx, f"{safe_proj}/_quarantine/{safe_name}")
            parts = [s for s in rendered.replace("\\", "/").split("/") if s and s not in {".", ".."}]
            if any(s.lower() == "data" for s in parts):
                rendered = f"{safe_proj}/_quarantine/{safe_name}"
            action = "quarantine_copy"
        elif entry.is_sidecar:
            s_ctx = {**ctx, "category": "_metadata", "type": "_metadata", "datatype": "_metadata"}
            rendered = self._format_template(cfg.sidecar_template, s_ctx, f"{safe_proj}/_metadata/{safe_name}")
            action = "copy_sidecar"
        elif entry.source_rel in self.lineage.superseded_paths:
            rendered = self._format_template(cfg.archive_template, ctx, f"{safe_proj}/_archive/{safe_cat}/{safe_name}")
            action = "archive_copy"
        else:
            rendered = self._format_template(cfg.target_template, ctx, f"{safe_proj}/{safe_cat}/{safe_name}")
            action = "copy"

        clean_rel = "/".join(seg for seg in rendered.replace("\\", "/").split("/") if seg and seg not in {".", ".."})
        capped_rel, path_capped = self._apply_path_length_cap(clean_rel, entry.sha256)
        if path_capped:
            name_reasons.append("path_length_capped")
        return capped_rel, action, name_reasons

    @staticmethod
    def _copy_exclusive(src: Path, dest: Path) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(dest), flags, 0o644)
        try:
            with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
                while True:
                    chunk = in_fh.read(IO_BLOCK_BYTES)
                    if not chunk:
                        break
                    out_fh.write(chunk)
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        try:
            shutil.copystat(src, dest)
        except OSError:
            pass

    def _load_prior_rollback(self) -> tuple[list[str], list[str]]:
        rb_file = self.out_dir / "rollback.json"
        files: list[str] = []
        dirs: list[str] = []
        if not rb_file.is_file():
            return files, dirs
        try:
            prev = json.loads(rb_file.read_text(encoding="utf-8-sig"))
            if isinstance(prev, dict):
                for cf in prev.get("created_files") or []:
                    if isinstance(cf, str) and (self.out_dir / cf).is_file():
                        files.append(cf)
                for cd in prev.get("created_dirs") or []:
                    if isinstance(cd, str) and (self.out_dir / cd).is_dir():
                        dirs.append(cd)
        except Exception:
            pass
        return files, dirs

    def execute(self, builder: CorpusLedgerBuilder) -> ArchiveExecutionLedger:
        cfg = self.inventory.config
        is_dry_run = cfg.mode == "dry_run"
        ledger = ArchiveExecutionLedger(
            out_dir=self.out_dir,
            library_dir=self.library_dir,
            mode=cfg.mode,
            applied=not is_dry_run,
        )

        if cfg.allow_move_requested:
            self.inventory.uncertainties.append({
                "kind": "policy_move_overridden_to_copy",
                "item": "policy.allow_move",
                "detail": "Read-only input invariant enforced: files copied exclusively without deleting source",
                "resolution": "Executed copy-only archival and left /input untouched",
            })

        prior_files, prior_dirs = self._load_prior_rollback()
        prior_files_set = set(prior_files)
        if not is_dry_run:
            try:
                self.library_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                ledger.output_writable = False
                ledger.applied = False
                ledger.fallback_note = f"Output directory not writable: {exc}"
                return ledger

        tracked_dirs: set[str] = set()
        for cf in prior_files:
            if cf not in ledger.created_files:
                ledger.created_files.append(cf)
        for cd in prior_dirs:
            if cd not in ledger.created_dirs:
                ledger.created_dirs.append(cd)
                tracked_dirs.add(cd.removeprefix("library/"))

        used_targets_ci: dict[str, str] = {}
        ledger.operations.append({"seq": self._tick(), "op": "scan_complete", "files": len(self.inventory.entries), "mode": cfg.mode})

        for ent in self.inventory.entries:
            if not ent.readable or ent.sha256 is None:
                row = MaterializedRow(
                    source_rel=ent.source_rel, bytes_size=ent.bytes_size, mtime_iso=ent.mtime_iso,
                    sha256=None, category=ent.category, target_rel=None, action="skip",
                    status=WriteStatus.SKIPPED_UNREADABLE, target_sha256=None, hash_truncated=False,
                    sha256_verified=False, defect=ent.defect, quarantined=False, error_detail=ent.defect_detail,
                )
                ledger.rows.append(row)
                ledger.operations.append({"seq": self._tick(), "op": "skip_unreadable", "source_rel": ent.source_rel, "reason": ent.defect_detail})
                continue

            proposed_rel, action, rename_reasons = self._plan_destination(ent, cfg)
            if rename_reasons:
                ledger.renamed_records.append({
                    "source_rel": ent.source_rel,
                    "original_name": ent.filename,
                    "normalized_name": Path(proposed_rel).name,
                    "reasons": rename_reasons,
                })
                if "length_capped" in rename_reasons or "path_length_capped" in rename_reasons:
                    self.inventory.uncertainties.append({
                        "kind": "length_capped",
                        "item": ent.source_rel,
                        "detail": f"Target name/path truncated to OS-safe bounds ({', '.join(rename_reasons)})",
                        "resolution": "Original source filename untouched; mapped path logged in renamed",
                    })

            target_rel = proposed_rel
            collision_kind: str | None = None
            collided_with: str | None = None

            # Disambiguate against both in-batch targets (case-insensitive) and existing on-disk conflicts
            already_identical_on_disk = False
            attempt = 0
            while True:
                if target_rel.lower() in used_targets_ci:
                    collision_kind = collision_kind or "target_collision"
                    collided_with = collided_with or used_targets_ci[target_rel.lower()]
                    attempt += 1
                    target_rel = self._with_sha_suffix(proposed_rel, ent.sha256, attempt)
                    continue
                if not is_dry_run:
                    cand_dest = self.library_dir / target_rel
                    if cand_dest.exists():
                        if cand_dest.is_dir():
                            collision_kind = collision_kind or "existing_target_not_file"
                            attempt += 1
                            target_rel = self._with_sha_suffix(proposed_rel, ent.sha256, attempt)
                            continue
                        exist_sha, _, _, _ = stream_sha256(cand_dest, max_bytes=cfg.hash_cap_bytes)
                        if exist_sha == ent.sha256:
                            already_identical_on_disk = True
                            break
                        collision_kind = collision_kind or "existing_target_differs"
                        attempt += 1
                        target_rel = self._with_sha_suffix(proposed_rel, ent.sha256, attempt)
                        continue
                break

            if collision_kind is not None:
                c_rec: dict[str, Any] = {
                    "type": collision_kind,
                    "source_rel": ent.source_rel,
                    "proposed_target": proposed_rel,
                    "resolved_target": target_rel,
                    "resolution": "sha256_suffix",
                    "silent_overwrite": False,
                }
                if collided_with:
                    c_rec["collided_with"] = collided_with
                ledger.conflicts.append(c_rec)

            ledger.plan_actions.append({
                "source_rel": ent.source_rel,
                "target": target_rel,
                "action": action,
                "overwrite": False,
            })

            if is_dry_run:
                used_targets_ci[target_rel.lower()] = ent.source_rel
                row = MaterializedRow(
                    source_rel=ent.source_rel, bytes_size=ent.bytes_size, mtime_iso=ent.mtime_iso,
                    sha256=ent.sha256, category=ent.category, target_rel=target_rel, action=action,
                    status=WriteStatus.PLANNED_DRY_RUN, target_sha256=None, hash_truncated=ent.hash_truncated,
                    sha256_verified=False, defect=ent.defect, quarantined=ent.needs_quarantine,
                    renamed_from=ent.filename if rename_reasons else None,
                )
                ledger.rows.append(row)
                ledger.operations.append({"seq": self._tick(), "op": "plan_only", "source_rel": ent.source_rel, "target": f"library/{target_rel}"})
                self._append_quarantine_record(ledger, ent, row)
                continue

            if already_identical_on_disk:
                used_targets_ci[target_rel.lower()] = ent.source_rel
                full_target_key = f"library/{target_rel}"
                created_in_this_run = full_target_key in prior_files_set
                eff_status = WriteStatus.APPLIED if created_in_this_run else WriteStatus.ALREADY_PRESENT
                eff_op = action if created_in_this_run else "keep_existing"
                row = MaterializedRow(
                    source_rel=ent.source_rel, bytes_size=ent.bytes_size, mtime_iso=ent.mtime_iso,
                    sha256=ent.sha256, category=ent.category, target_rel=target_rel, action=action,
                    status=eff_status, target_sha256=ent.sha256,
                    hash_truncated=ent.hash_truncated, sha256_verified=True, defect=ent.defect,
                    quarantined=ent.needs_quarantine, renamed_from=ent.filename if rename_reasons else None,
                )
                ledger.rows.append(row)
                op_rec: dict[str, Any] = {
                    "seq": self._tick(), "op": eff_op, "source_rel": ent.source_rel,
                    "target": full_target_key, "sha256": ent.sha256,
                }
                if created_in_this_run:
                    op_rec["verified"] = True
                ledger.operations.append(op_rec)
                self._append_quarantine_record(ledger, ent, row)
                continue

            dest_path = self.library_dir / target_rel
            parent_rel = Path(target_rel).parent.as_posix()
            if not dest_path.parent.exists():
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                if parent_rel not in tracked_dirs and parent_rel != ".":
                    tracked_dirs.add(parent_rel)
                    ledger.created_dirs.append(f"library/{parent_rel}")

            try:
                self._copy_exclusive(ent.abs_path, dest_path)
                disk_sha, _, _, verr = stream_sha256(dest_path, max_bytes=cfg.hash_cap_bytes)
                if verr is not None or disk_sha != ent.sha256:
                    dest_path.unlink(missing_ok=True)
                    row = MaterializedRow(
                        source_rel=ent.source_rel, bytes_size=ent.bytes_size, mtime_iso=ent.mtime_iso,
                        sha256=ent.sha256, category=ent.category, target_rel=target_rel, action=action,
                        status=WriteStatus.FAILED, target_sha256=disk_sha, hash_truncated=ent.hash_truncated,
                        sha256_verified=False, defect=ent.defect, quarantined=ent.needs_quarantine,
                        error_detail=verr or "post-copy SHA-256 mismatch (newly created target deleted)",
                    )
                    ledger.rows.append(row)
                    ledger.operations.append({"seq": self._tick(), "op": "copy_failed_verify", "source_rel": ent.source_rel, "target": f"library/{target_rel}"})
                    continue

                used_targets_ci[target_rel.lower()] = ent.source_rel
                ledger.created_files.append(f"library/{target_rel}")
                row = MaterializedRow(
                    source_rel=ent.source_rel, bytes_size=ent.bytes_size, mtime_iso=ent.mtime_iso,
                    sha256=ent.sha256, category=ent.category, target_rel=target_rel, action=action,
                    status=WriteStatus.APPLIED, target_sha256=disk_sha, hash_truncated=ent.hash_truncated,
                    sha256_verified=True, defect=ent.defect, quarantined=ent.needs_quarantine,
                    renamed_from=ent.filename if rename_reasons else None,
                )
                ledger.rows.append(row)
                ledger.operations.append({
                    "seq": self._tick(), "op": action, "source_rel": ent.source_rel,
                    "target": f"library/{target_rel}", "sha256": disk_sha, "verified": True,
                })
                self._append_quarantine_record(ledger, ent, row)
            except FileExistsError:
                ledger.conflicts.append({
                    "type": "apply_target_exists",
                    "source_rel": ent.source_rel,
                    "proposed_target": target_rel,
                    "resolved_target": None,
                    "resolution": "preserved_existing_target_o_excl",
                    "silent_overwrite": False,
                })
                row = MaterializedRow(
                    source_rel=ent.source_rel, bytes_size=ent.bytes_size, mtime_iso=ent.mtime_iso,
                    sha256=ent.sha256, category=ent.category, target_rel=target_rel, action=action,
                    status=WriteStatus.FAILED, target_sha256=None, hash_truncated=ent.hash_truncated,
                    sha256_verified=False, defect=ent.defect, quarantined=ent.needs_quarantine,
                    error_detail="concurrent O_EXCL FileExistsError",
                )
                ledger.rows.append(row)
                ledger.operations.append({"seq": self._tick(), "op": "apply_target_exists", "source_rel": ent.source_rel})
            except OSError as exc:
                row = MaterializedRow(
                    source_rel=ent.source_rel, bytes_size=ent.bytes_size, mtime_iso=ent.mtime_iso,
                    sha256=ent.sha256, category=ent.category, target_rel=target_rel, action=action,
                    status=WriteStatus.FAILED, target_sha256=None, hash_truncated=ent.hash_truncated,
                    sha256_verified=False, defect=ent.defect, quarantined=ent.needs_quarantine,
                    error_detail=str(exc)[:300],
                )
                ledger.rows.append(row)
                ledger.operations.append({"seq": self._tick(), "op": "copy_failed", "source_rel": ent.source_rel, "detail": str(exc)[:200]})

        if not is_dry_run:
            self._audit_disk_library(ledger, cfg)
        post_snap = builder.snapshot_input_tree(hash_cap=cfg.hash_cap_bytes, excluded=cfg.excluded_dirs)
        unchanged, deltas = self.inventory.pre_snapshot.verify_unchanged(post_snap)
        ledger.post_snapshot = post_snap
        ledger.inputs_modified = not unchanged
        ledger.immutability_deltas = deltas
        ledger.operations.append({
            "seq": self._tick(), "op": "selfcheck",
            "verified": ledger.disk_verified, "expected": ledger.disk_expected,
            "inputs_modified": ledger.inputs_modified,
        })
        self._emit_companion_files(ledger)
        return ledger

    @staticmethod
    def _append_quarantine_record(ledger: ArchiveExecutionLedger, ent: InventoryEntry, row: MaterializedRow) -> None:
        if not ent.needs_quarantine:
            return
        ledger.quarantine_records.append({
            "source_rel": ent.source_rel,
            "anomaly_code": ent.defect.value,
            "detail": ent.defect_detail,
            "bytes": ent.bytes_size,
            "sha256": ent.sha256,
            "quarantine_path": f"library/{row.target_rel}" if row.target_rel else None,
            "target_sha256": row.target_sha256,
            "sha256_verified": row.sha256_verified,
            "metadata_fabricated": False,
            "recovery_guidance": DEFECT_RECOVERY_NOTES.get(ent.defect, "Inspect offline before promotion."),
        })

    def _audit_disk_library(self, ledger: ArchiveExecutionLedger, cfg: VaultConfig) -> None:
        expected = 0
        verified = 0
        zero_in_data = 0
        materialized_rows: list[MaterializedRow] = []

        for row in ledger.rows:
            if row.status not in {WriteStatus.APPLIED, WriteStatus.ALREADY_PRESENT} or not row.target_rel:
                continue
            expected += 1
            materialized_rows.append(row)
            dest = self.library_dir / row.target_rel
            if dest.is_file():
                d_sha, _, d_sz, _ = stream_sha256(dest, max_bytes=cfg.hash_cap_bytes)
                if d_sha == row.sha256:
                    verified += 1
                    row.target_sha256 = d_sha
                    row.sha256_verified = True
                else:
                    row.sha256_verified = False
                parent_segs = [p.lower() for p in Path(row.target_rel).parts[:-1]]
                if d_sz == 0 and "data" in parent_segs:
                    zero_in_data += 1

        actual_lib_files = sum(1 for p in self.library_dir.rglob("*") if p.is_file()) if self.library_dir.is_dir() else 0
        ledger.disk_expected = expected
        ledger.disk_verified = verified
        ledger.zero_byte_in_data = zero_in_data
        ledger.library_file_count = actual_lib_files

        # Select >=3 independent spot-check samples prioritizing CJK/whitespace/special-char filenames
        chosen: list[MaterializedRow] = []
        chosen_rels: set[str] = set()
        special_rows = [
            r for r in materialized_rows
            if any(ord(ch) > 127 or ch in " #()" for ch in r.source_rel)
        ]
        for pool in (special_rows, materialized_rows):
            for r in pool:
                if r.source_rel in chosen_rels:
                    continue
                chosen.append(r)
                chosen_rels.add(r.source_rel)
                if len(chosen) >= min(5, max(3, len(special_rows))):
                    break
            if len(chosen) >= 3:
                break

        src_by_rel = {e.source_rel: e.abs_path for e in self.inventory.entries}
        for r in chosen:
            src_p = src_by_rel.get(r.source_rel)
            tgt_p = self.library_dir / (r.target_rel or "")
            s_sha = stream_sha256(src_p, max_bytes=cfg.hash_cap_bytes)[0] if (src_p and src_p.is_file()) else None
            t_sha = stream_sha256(tgt_p, max_bytes=cfg.hash_cap_bytes)[0] if tgt_p.is_file() else None
            ledger.spot_checks.append({
                "source_rel": r.source_rel,
                "target": f"library/{r.target_rel}",
                "non_ascii_or_special": any(ord(ch) > 127 or ch in " #()" for ch in r.source_rel),
                "source_sha256": s_sha,
                "target_sha256": t_sha,
                "match": bool(s_sha and s_sha == t_sha == r.sha256),
            })

    def _emit_companion_files(self, ledger: ArchiveExecutionLedger) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        # 1. manifest.csv (10 canonical columns)
        with (self.out_dir / "manifest.csv").open("w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow([
                "source_rel", "bytes", "mtime", "sha256", "category",
                "target", "action", "status", "target_sha256", "hash_truncated",
            ])
            for r in ledger.rows:
                w.writerow([
                    r.source_rel, r.bytes_size, r.mtime_iso, r.sha256 or "",
                    r.category, r.target_rel or "", r.action, r.status.value,
                    r.target_sha256 or "", str(r.hash_truncated).lower(),
                ])

        # 2. quarantine.json
        (self.out_dir / "quarantine.json").write_text(
            json.dumps({
                "quarantine_count": len(ledger.quarantine_records),
                "zero_byte_in_data": ledger.zero_byte_in_data,
                "policy": "preserve_raw_bytes_no_fabrication",
                "items": ledger.quarantine_records,
            }, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # 3. metadata.json
        unresolved = [
            {"source_rel": e.source_rel, "fields": e.unresolved_fields, "anomaly": e.defect.value}
            for e in self.inventory.entries
            if e.unresolved_fields
        ]
        (self.out_dir / "metadata.json").write_text(
            json.dumps({
                "schema": "oais-dublin-core-v2",
                "files": [
                    {
                        "source_rel": e.source_rel,
                        "category": e.category,
                        "anomaly": e.defect.value,
                        "fields": {k: v.to_dict() for k, v in e.metadata.items()},
                        "dublin_core": e.dublin_core,
                        "unknown_fields": e.unresolved_fields,
                        "low_confidence_fields": e.low_confidence_fields,
                    }
                    for e in self.inventory.entries
                ],
                "unresolved_metadata": unresolved,
                "citation_key_index": self.inventory.citations,
                "coverage": self.inventory.coverage,
            }, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # 4. versions.json
        (self.out_dir / "versions.json").write_text(
            json.dumps({
                "dag_acyclic": self.lineage.dag_acyclic,
                "cycles_broken": self.lineage.cycles_broken,
                "zero_byte_excluded_count": self.inventory.zero_byte_count,
                "duplicates": self.lineage.duplicates,
                "symmetric_relations": self.lineage.symmetric_relations,
                "doi_duplicates": self.lineage.doi_duplicates,
                "near_duplicates": self.lineage.near_duplicates,
                "versions": self.lineage.version_chains,
                "aliases_resolved": self.lineage.resolved_aliases,
                "conflicts": self.lineage.conflicts + ledger.conflicts,
            }, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # 5. operations.jsonl (zero wall-clock, monotonic sequence)
        with (self.out_dir / "operations.jsonl").open("w", encoding="utf-8") as fh:
            for op in ledger.operations:
                fh.write(json.dumps(op, ensure_ascii=False, separators=(",", ":")) + "\n")

        # 6. rollback.json (created_files contains ONLY status=applied files)
        undo_ops = [{"op": "remove_file", "path": p} for p in reversed(ledger.created_files)]
        undo_ops.extend({"op": "remove_dir_if_empty", "path": d} for d in sorted(ledger.created_dirs, reverse=True))
        (self.out_dir / "rollback.json").write_text(
            json.dumps({
                "mode": ledger.mode,
                "inputs_modified": ledger.inputs_modified,
                "pre_input_digest": self.inventory.pre_snapshot.root_sha256,
                "post_input_digest": ledger.post_snapshot.root_sha256 if ledger.post_snapshot else None,
                "created_files": ledger.created_files,
                "created_dirs": sorted(ledger.created_dirs),
                "undo_operations": undo_ops,
                "restore_source": "inputs are read-only; no restore needed",
                "note": "Delete created_files then empty created_dirs; never modify or remove /input.",
            }, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def apply_verified_curation_to_ledgers(out_dir: Path, curation: dict[str, Any]) -> list[str]:
    """Attach verified Turn-3A curation rationale to companion JSON ledgers without mutating deterministic facts."""
    updated: list[str] = []
    if not curation or not out_dir.is_dir():
        return updated

    tax = curation.get("curation_taxonomy")
    if isinstance(tax, dict) and tax:
        mp = out_dir / "metadata.json"
        if mp.is_file():
            try:
                obj = json.loads(mp.read_text(encoding="utf-8-sig"))
                if isinstance(obj, dict):
                    obj["curation_taxonomy"] = tax
                    mp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    updated.append("metadata.json")
            except Exception:
                pass

    rat_list = curation.get("lineage_rationale")
    if isinstance(rat_list, list) and rat_list:
        vp = out_dir / "versions.json"
        if vp.is_file():
            try:
                obj = json.loads(vp.read_text(encoding="utf-8-sig"))
                if isinstance(obj, dict):
                    by_chain = {str(r.get("chain_id") or ""): r for r in rat_list if isinstance(r, dict) and r.get("chain_id")}
                    by_cur = {str(r.get("current") or ""): r for r in rat_list if isinstance(r, dict) and r.get("current")}
                    for ch in obj.get("versions") or []:
                        if not isinstance(ch, dict):
                            continue
                        hit = by_chain.get(str(ch.get("chain_id") or "")) or by_cur.get(str(ch.get("current") or ""))
                        if hit and hit.get("rationale"):
                            ch["curation_rationale"] = str(hit["rationale"])
                    obj["lineage_rationale"] = rat_list
                    vp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    updated.append("versions.json")
            except Exception:
                pass

    notes_list = curation.get("conflict_and_quarantine_notes")
    if isinstance(notes_list, list) and notes_list:
        qp = out_dir / "quarantine.json"
        if qp.is_file():
            try:
                obj = json.loads(qp.read_text(encoding="utf-8-sig"))
                if isinstance(obj, dict):
                    obj["governance_notes"] = notes_list
                    qp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    updated.append("quarantine.json")
            except Exception:
                pass

    return updated
