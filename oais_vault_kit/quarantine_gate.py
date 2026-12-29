"""Anomaly quarantine gate, exclusive O_EXCL archival materializer, and disk SHA-256 auditor."""
from __future__ import annotations

import csv
import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .sip_scanner import (
    CHUNK_BYTES,
    AnomalyKind,
    FileAuditRecord,
    InputImmutabilitySnapshot,
    ScanBundle,
    SipCorpusScanner,
    VaultPolicy,
)
from .version_dag import LineageReport

ILLEGAL_CHAR_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f#]+')
MULTI_SPACE_RE = re.compile(r"\s+")
WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

RECOVERY_GUIDANCE_MAP: dict[AnomalyKind, str] = {
    AnomalyKind.ZERO_BYTE: "Preserved raw 0-byte artifact in _quarantine/; request intact re-export from source instrument and never merge into data/.",
    AnomalyKind.MALFORMED_SIDECAR_JSON: "Preserved broken JSON sidecar in _quarantine/; repair JSON syntax offline without fabricating missing metadata fields.",
    AnomalyKind.CORRUPT_PDF: "Preserved broken PDF container in _quarantine/; re-obtain valid %PDF source document; metadata kept null.",
    AnomalyKind.ENCRYPTED_PDF: "Preserved encrypted PDF in _quarantine/; supply authorized decryption password offline before text indexing.",
    AnomalyKind.SCAN_NO_TEXT_LAYER: "Preserved image-only scanned PDF in _quarantine/; run authorized OCR pipeline externally instead of guessing text.",
}


class _SafeTemplateMap(dict):
    """Safe format_map dict returning 'unspecified' for any unknown template placeholder."""

    def __missing__(self, key: str) -> str:
        return "unspecified"


class PlacementOutcome(str, Enum):
    APPLIED = "applied"
    ALREADY_PRESENT = "already_present"
    SKIPPED_UNREADABLE = "skipped_unreadable"
    FAILED_VERIFY = "failed"


@dataclass(slots=True)
class MaterializedItem:
    source_rel: str
    bytes_size: int
    mtime_iso: str
    sha256: str | None
    category: str
    target_rel: str | None
    action: str
    status: PlacementOutcome
    target_sha256: str | None
    hash_truncated: bool
    sha256_verified: bool
    anomaly: AnomalyKind
    quarantined: bool
    renamed_from: str | None = None
    error_detail: str | None = None

    def as_manifest_dict(self) -> dict[str, Any]:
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
            "anomaly": self.anomaly.value,
        }


@dataclass(slots=True)
class MaterializationLedger:
    out_dir: Path
    library_dir: Path
    items: list[MaterializedItem] = field(default_factory=list)
    quarantine_items: list[dict[str, Any]] = field(default_factory=list)
    renamed_items: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    operations: list[dict[str, Any]] = field(default_factory=list)
    created_files: list[str] = field(default_factory=list)
    created_dirs: list[str] = field(default_factory=list)
    post_snapshot: InputImmutabilitySnapshot | None = None
    inputs_modified: bool = False
    immutability_diffs: list[str] = field(default_factory=list)
    output_writable: bool = True
    fallback_note: str | None = None
    disk_verified_count: int = 0
    disk_expected_count: int = 0
    zero_byte_in_data_count: int = 0


class QuarantineMaterializer:
    """Routes normal, superseded, sidecar, and quarantined files into library/ with O_EXCL safety."""

    def __init__(self, bundle: ScanBundle, lineage: LineageReport, out_dir: Path) -> None:
        self.bundle = bundle
        self.lineage = lineage
        self.out_dir = out_dir
        self.library_dir = out_dir / "library"
        self._op_seq = 0

    def _next_seq(self) -> int:
        self._op_seq += 1
        return self._op_seq

    @staticmethod
    def sanitize_segment(text: str, is_filename: bool = False) -> tuple[str, bool]:
        nfc = unicodedata.normalize("NFC", text)
        cleaned = ILLEGAL_CHAR_RE.sub("_", nfc)
        cleaned = MULTI_SPACE_RE.sub("_", cleaned)
        cleaned = re.sub(r"_{2,}", "_", cleaned).strip(" ._")
        if not cleaned:
            cleaned = "unnamed_item"
        if is_filename:
            stem = cleaned[:-10] if cleaned.lower().endswith(".meta.json") else Path(cleaned).stem
            if stem.lower() in WINDOWS_RESERVED:
                cleaned = f"file_{cleaned}"
        return cleaned, (cleaned != text)

    @staticmethod
    def _append_sha8(rel_target: str, sha256: str | None) -> str:
        tag = (sha256 or "00000000")[:8]
        p = Path(rel_target)
        name = p.name
        if name.lower().endswith(".meta.json"):
            new_name = f"{name[:-10]}__{tag}.meta.json"
        else:
            new_name = f"{p.stem}__{tag}{p.suffix}"
        return (p.parent / new_name).as_posix() if str(p.parent) != "." else new_name

    def _render_template(self, tmpl: str, ctx: dict[str, str], fallback: str) -> str:
        try:
            return tmpl.format_map(_SafeTemplateMap(ctx))
        except (ValueError, IndexError):
            return fallback

    def _plan_target_rel(self, rec: FileAuditRecord, policy: VaultPolicy) -> tuple[str, str, bool]:
        safe_proj, _ = self.sanitize_segment(policy.project, is_filename=False)
        safe_cat, _ = self.sanitize_segment(rec.category, is_filename=False)
        safe_name, was_renamed = self.sanitize_segment(rec.filename, is_filename=True)

        year_val = rec.metadata.get("year").value if rec.metadata.get("year") else None
        inst_val = (rec.metadata.get("instrument").value if rec.metadata.get("instrument") else None) or policy.instrument
        auth_raw = rec.metadata.get("authors").value if rec.metadata.get("authors") else None
        first_author = auth_raw[0] if isinstance(auth_raw, list) and auth_raw else (auth_raw if isinstance(auth_raw, str) else None)

        safe_year = self.sanitize_segment(str(year_val), is_filename=False)[0] if year_val is not None else "unspecified"
        safe_inst = self.sanitize_segment(str(inst_val), is_filename=False)[0] if inst_val else "unspecified"
        safe_author = self.sanitize_segment(str(first_author), is_filename=False)[0] if first_author else "unspecified"

        base_ctx: dict[str, str] = {
            "project": safe_proj,
            "category": safe_cat,
            "filename": safe_name,
            "year": safe_year,
            "instrument": safe_inst,
            "type": safe_cat,
            "datatype": safe_cat,
            "author": safe_author,
        }

        if rec.is_quarantined:
            q_ctx = {**base_ctx, "category": "_quarantine", "type": "_quarantine", "datatype": "_quarantine"}
            action = "quarantine_copy"
            rendered = self._render_template(policy.quarantine_template, q_ctx, f"{safe_proj}/_quarantine/{safe_name}")
            # Enforce strict invariant: quarantined/empty artifacts must NEVER land under any data/ folder
            parts = [seg for seg in rendered.replace("\\", "/").split("/") if seg and seg != ".."]
            if "data" in [s.lower() for s in parts]:
                rendered = f"{safe_proj}/_quarantine/{safe_name}"
        elif rec.is_sidecar:
            s_ctx = {**base_ctx, "category": "_metadata", "type": "_metadata", "datatype": "_metadata"}
            rendered = self._render_template(policy.sidecar_template, s_ctx, f"{safe_proj}/_metadata/{safe_name}")
            action = "copy_sidecar"
        elif rec.source_rel in self.lineage.superseded_rels:
            rendered = self._render_template(policy.archive_template, base_ctx, f"{safe_proj}/_archive/{safe_cat}/{safe_name}")
            action = "archive_copy"
        else:
            rendered = self._render_template(policy.target_template, base_ctx, f"{safe_proj}/{safe_cat}/{safe_name}")
            action = "copy"

        clean_rel = "/".join(seg for seg in rendered.replace("\\", "/").split("/") if seg and seg not in {".", ".."})
        return clean_rel, action, was_renamed

    @staticmethod
    def _exclusive_copy(src: Path, dest: Path) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(dest), flags, 0o644)
        try:
            with os.fdopen(fd, "wb") as dst_fh, src.open("rb") as src_fh:
                while True:
                    chunk = src_fh.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    dst_fh.write(chunk)
        except Exception:
            dest.unlink(missing_ok=True)
            raise

    def materialize(self, scanner: SipCorpusScanner) -> MaterializationLedger:
        ledger = MaterializationLedger(out_dir=self.out_dir, library_dir=self.library_dir)
        policy = self.bundle.policy

        if policy.mode == "move":
            self.bundle.uncertainties.append(
                {
                    "kind": "policy_move_overridden_to_copy",
                    "item": "policy.mode",
                    "detail": "Read-only input invariant enforced: files copied exclusively instead of moved",
                }
            )

        # Preserve previously recorded created_files/created_dirs across idempotent verify re-runs
        prev_created_files: list[str] = []
        prev_created_dirs: list[str] = []
        existing_rb = self.out_dir / "rollback.json"
        if existing_rb.is_file():
            try:
                old_rb = json.loads(existing_rb.read_text(encoding="utf-8-sig"))
                if isinstance(old_rb, dict):
                    for cf in old_rb.get("created_files") or []:
                        if isinstance(cf, str) and (self.out_dir / cf).is_file():
                            prev_created_files.append(cf)
                    for cd in old_rb.get("created_dirs") or []:
                        if isinstance(cd, str) and (self.out_dir / cd).is_dir():
                            prev_created_dirs.append(cd)
            except Exception:
                pass

        try:
            self.library_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            ledger.output_writable = False
            ledger.fallback_note = f"Output directory unwritable: {exc}"
            return ledger

        used_targets_lower: dict[str, str] = {}
        tracked_dirs: set[str] = set()
        for cf in prev_created_files:
            if cf not in ledger.created_files:
                ledger.created_files.append(cf)
        for cd in prev_created_dirs:
            if cd not in ledger.created_dirs:
                ledger.created_dirs.append(cd)
                tracked_dirs.add(cd.removeprefix("library/"))

        for rec in self.bundle.records:
            if not rec.readable or rec.sha256 is None:
                item = MaterializedItem(
                    source_rel=rec.source_rel,
                    bytes_size=rec.bytes_size,
                    mtime_iso=rec.mtime_iso,
                    sha256=None,
                    category=rec.category,
                    target_rel=None,
                    action="skip",
                    status=PlacementOutcome.SKIPPED_UNREADABLE,
                    target_sha256=None,
                    hash_truncated=False,
                    sha256_verified=False,
                    anomaly=rec.anomaly,
                    quarantined=False,
                    error_detail=rec.anomaly_detail,
                )
                ledger.items.append(item)
                ledger.operations.append(
                    {"seq": self._next_seq(), "op": "skip", "source_rel": rec.source_rel, "reason": rec.anomaly_detail}
                )
                continue

            planned_rel, action, was_renamed = self._plan_target_rel(rec, policy)
            if was_renamed:
                ledger.renamed_items.append(
                    {
                        "source_rel": rec.source_rel,
                        "original_name": rec.filename,
                        "normalized_name": Path(planned_rel).name,
                        "reason": "nfc_and_os_safe_sanitization",
                    }
                )

            target_rel = planned_rel
            if target_rel.lower() in used_targets_lower:
                prev_src = used_targets_lower[target_rel.lower()]
                disambig = self._append_sha8(target_rel, rec.sha256)
                ledger.conflicts.append(
                    {
                        "type": "target_collision",
                        "source_rel": rec.source_rel,
                        "collided_with": prev_src,
                        "original_target": target_rel,
                        "resolved_target": disambig,
                        "resolution": "append_sha8_suffix",
                        "silent_overwrite": False,
                    }
                )
                target_rel = disambig

            dest_path = self.library_dir / target_rel
            if dest_path.exists():
                if dest_path.is_dir():
                    disambig = self._append_sha8(target_rel, rec.sha256)
                    ledger.conflicts.append(
                        {
                            "type": "target_is_directory",
                            "source_rel": rec.source_rel,
                            "original_target": target_rel,
                            "resolved_target": disambig,
                            "resolution": "append_sha8_suffix",
                            "silent_overwrite": False,
                        }
                    )
                    target_rel = disambig
                    dest_path = self.library_dir / target_rel
                else:
                    existing_sha, _, _, _ = scanner.hash_file_streaming(dest_path, cap_bytes=policy.hash_cap_bytes)
                    if existing_sha == rec.sha256:
                        used_targets_lower[target_rel.lower()] = rec.source_rel
                        item = MaterializedItem(
                            source_rel=rec.source_rel,
                            bytes_size=rec.bytes_size,
                            mtime_iso=rec.mtime_iso,
                            sha256=rec.sha256,
                            category=rec.category,
                            target_rel=target_rel,
                            action=action,
                            status=PlacementOutcome.ALREADY_PRESENT,
                            target_sha256=existing_sha,
                            hash_truncated=rec.hash_truncated,
                            sha256_verified=True,
                            anomaly=rec.anomaly,
                            quarantined=rec.is_quarantined,
                            renamed_from=rec.filename if was_renamed else None,
                        )
                        ledger.items.append(item)
                        ledger.operations.append(
                            {
                                "seq": self._next_seq(),
                                "op": "keep_existing",
                                "source_rel": rec.source_rel,
                                "target": f"library/{target_rel}",
                                "sha256": existing_sha,
                            }
                        )
                        self._record_quarantine_if_needed(ledger, rec, item)
                        continue
                    disambig = self._append_sha8(target_rel, rec.sha256)
                    ledger.conflicts.append(
                        {
                            "type": "existing_target_hash_mismatch",
                            "source_rel": rec.source_rel,
                            "original_target": target_rel,
                            "resolved_target": disambig,
                            "resolution": "append_sha8_suffix",
                            "silent_overwrite": False,
                        }
                    )
                    target_rel = disambig
                    dest_path = self.library_dir / target_rel

            # Ensure parent directory exists and record newly created directories
            parent_rel = Path(target_rel).parent.as_posix()
            if not dest_path.parent.exists():
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                if parent_rel not in tracked_dirs:
                    tracked_dirs.add(parent_rel)
                    ledger.created_dirs.append(f"library/{parent_rel}")

            try:
                self._exclusive_copy(rec.abs_path, dest_path)
                disk_sha, _, _, verr = scanner.hash_file_streaming(dest_path, cap_bytes=policy.hash_cap_bytes)
                if verr is not None or disk_sha != rec.sha256:
                    dest_path.unlink(missing_ok=True)
                    item = MaterializedItem(
                        source_rel=rec.source_rel,
                        bytes_size=rec.bytes_size,
                        mtime_iso=rec.mtime_iso,
                        sha256=rec.sha256,
                        category=rec.category,
                        target_rel=target_rel,
                        action=action,
                        status=PlacementOutcome.FAILED_VERIFY,
                        target_sha256=disk_sha,
                        hash_truncated=rec.hash_truncated,
                        sha256_verified=False,
                        anomaly=rec.anomaly,
                        quarantined=rec.is_quarantined,
                        error_detail=verr or "post-copy SHA-256 mismatch",
                    )
                    ledger.items.append(item)
                    ledger.operations.append(
                        {"seq": self._next_seq(), "op": "copy_failed_verify", "source_rel": rec.source_rel, "target": f"library/{target_rel}"}
                    )
                    continue

                used_targets_lower[target_rel.lower()] = rec.source_rel
                ledger.created_files.append(f"library/{target_rel}")
                item = MaterializedItem(
                    source_rel=rec.source_rel,
                    bytes_size=rec.bytes_size,
                    mtime_iso=rec.mtime_iso,
                    sha256=rec.sha256,
                    category=rec.category,
                    target_rel=target_rel,
                    action=action,
                    status=PlacementOutcome.APPLIED,
                    target_sha256=disk_sha,
                    hash_truncated=rec.hash_truncated,
                    sha256_verified=True,
                    anomaly=rec.anomaly,
                    quarantined=rec.is_quarantined,
                    renamed_from=rec.filename if was_renamed else None,
                )
                ledger.items.append(item)
                ledger.operations.append(
                    {
                        "seq": self._next_seq(),
                        "op": action,
                        "source_rel": rec.source_rel,
                        "target": f"library/{target_rel}",
                        "sha256": disk_sha,
                        "verified": True,
                    }
                )
                self._record_quarantine_if_needed(ledger, rec, item)
            except OSError as exc:
                item = MaterializedItem(
                    source_rel=rec.source_rel,
                    bytes_size=rec.bytes_size,
                    mtime_iso=rec.mtime_iso,
                    sha256=rec.sha256,
                    category=rec.category,
                    target_rel=target_rel,
                    action=action,
                    status=PlacementOutcome.FAILED_VERIFY,
                    target_sha256=None,
                    hash_truncated=rec.hash_truncated,
                    sha256_verified=False,
                    anomaly=rec.anomaly,
                    quarantined=rec.is_quarantined,
                    error_detail=str(exc),
                )
                ledger.items.append(item)
                ledger.operations.append(
                    {"seq": self._next_seq(), "op": "copy_error", "source_rel": rec.source_rel, "detail": str(exc)}
                )

        # Independent on-disk re-audit across all materialized library/ files
        self._audit_materialized_disk(ledger, scanner, policy)
        post_snap = scanner.capture_immutability_snapshot(cap_bytes=policy.hash_cap_bytes)
        same, diffs = self.bundle.pre_snapshot.compare_with(post_snap)
        ledger.post_snapshot = post_snap
        ledger.inputs_modified = not same
        ledger.immutability_diffs = diffs
        self._write_companion_artifacts(ledger)
        return ledger

    @staticmethod
    def _record_quarantine_if_needed(ledger: MaterializationLedger, rec: FileAuditRecord, item: MaterializedItem) -> None:
        if not rec.is_quarantined:
            return
        ledger.quarantine_items.append(
            {
                "source_rel": rec.source_rel,
                "anomaly_code": rec.anomaly.value,
                "detail": rec.anomaly_detail,
                "bytes": rec.bytes_size,
                "sha256": rec.sha256,
                "quarantine_path": f"library/{item.target_rel}" if item.target_rel else None,
                "target_sha256": item.target_sha256,
                "sha256_verified": item.sha256_verified,
                "metadata_fabricated": False,
                "recovery_guidance": RECOVERY_GUIDANCE_MAP.get(rec.anomaly, "Inspect offline before promotion."),
            }
        )

    def _audit_materialized_disk(
        self,
        ledger: MaterializationLedger,
        scanner: SipCorpusScanner,
        policy: VaultPolicy,
    ) -> None:
        expected = 0
        verified = 0
        zero_in_data = 0
        for item in ledger.items:
            if item.status not in {PlacementOutcome.APPLIED, PlacementOutcome.ALREADY_PRESENT} or not item.target_rel:
                continue
            expected += 1
            fp = self.library_dir / item.target_rel
            if fp.is_file():
                d_sha, _, d_sz, _ = scanner.hash_file_streaming(fp, cap_bytes=policy.hash_cap_bytes)
                if d_sha == item.sha256:
                    verified += 1
                    item.target_sha256 = d_sha
                    item.sha256_verified = True
                else:
                    item.sha256_verified = False
                parts_low = [p.lower() for p in Path(item.target_rel).parts[:-1]]
                if d_sz == 0 and "data" in parts_low:
                    zero_in_data += 1
        ledger.disk_expected_count = expected
        ledger.disk_verified_count = verified
        ledger.zero_byte_in_data_count = zero_in_data

    def _write_companion_artifacts(self, ledger: MaterializationLedger) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        # 1. manifest.csv (10 canonical columns)
        manifest_csv = self.out_dir / "manifest.csv"
        cols = [
            "source_rel", "bytes", "mtime", "sha256", "category",
            "target", "action", "status", "target_sha256", "hash_truncated",
        ]
        with manifest_csv.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(cols)
            for it in ledger.items:
                writer.writerow(
                    [
                        it.source_rel,
                        it.bytes_size,
                        it.mtime_iso,
                        it.sha256 or "",
                        it.category,
                        it.target_rel or "",
                        it.action,
                        it.status.value,
                        it.target_sha256 or "",
                        str(it.hash_truncated).lower(),
                    ]
                )

        # 2. quarantine.json
        q_payload = {
            "quarantine_count": len(ledger.quarantine_items),
            "zero_byte_in_data": ledger.zero_byte_in_data_count,
            "items": ledger.quarantine_items,
            "policy": "preserve_raw_bytes_no_fabrication",
        }
        (self.out_dir / "quarantine.json").write_text(
            json.dumps(q_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        # 3. metadata.json (Dublin Core + provenance tiers)
        unresolved = [
            {"source_rel": r.source_rel, "missing_fields": r.unresolved_fields, "anomaly": r.anomaly.value}
            for r in self.bundle.records
            if r.unresolved_fields
        ]
        meta_payload = {
            "schema": "oais-dublin-core-v1",
            "files": [
                {
                    "source_rel": r.source_rel,
                    "category": r.category,
                    "anomaly": r.anomaly.value,
                    "fields": {k: v.as_dict() for k, v in r.metadata.items()},
                    "dublin_core": r.dc_metadata,
                    "unknown_fields": r.unresolved_fields,
                }
                for r in self.bundle.records
            ],
            "unresolved_metadata": unresolved,
            "citation_key_index": self.bundle.citation_index,
        }
        (self.out_dir / "metadata.json").write_text(
            json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        # 4. versions.json
        ver_payload = {
            "dag_acyclic": self.lineage.dag_acyclic,
            "cycles_broken": self.lineage.cycles_broken,
            "duplicates": self.lineage.duplicates,
            "doi_duplicates": self.lineage.doi_duplicates,
            "near_duplicates": self.lineage.near_duplicates,
            "version_chains": self.lineage.version_chains,
            "aliases_resolved": self.lineage.aliases_resolved,
            "conflicts": self.lineage.conflicts + ledger.conflicts,
        }
        (self.out_dir / "versions.json").write_text(
            json.dumps(ver_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        # 5. operations.jsonl (deterministic sequence, zero wall-clock)
        with (self.out_dir / "operations.jsonl").open("w", encoding="utf-8") as fh:
            for op in ledger.operations:
                fh.write(json.dumps(op, ensure_ascii=False, separators=(",", ":")) + "\n")

        # 6. rollback.json
        undo_ops = [{"action": "unlink", "path": p} for p in reversed(ledger.created_files)]
        undo_ops.extend({"action": "rmdir_if_empty", "path": d} for d in sorted(ledger.created_dirs, reverse=True))
        rb_payload = {
            "inputs_modified": ledger.inputs_modified,
            "pre_input_digest": self.bundle.pre_snapshot.tree_digest,
            "post_input_digest": ledger.post_snapshot.tree_digest if ledger.post_snapshot else None,
            "created_files": ledger.created_files,
            "created_dirs": sorted(ledger.created_dirs),
            "undo_operations": undo_ops,
        }
        (self.out_dir / "rollback.json").write_text(
            json.dumps(rb_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
