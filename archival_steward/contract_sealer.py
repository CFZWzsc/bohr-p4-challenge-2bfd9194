"""Turn-1 complete OAIS contract compiler, dossier chunker, curation guard, and <=16.5KB sealer."""
from __future__ import annotations

import copy
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .corpus_ledger import CorpusInventory, discover_case_location
from .lineage_engine import LineageSummary
from .vault_writer import ArchiveExecutionLedger, WriteStatus, apply_verified_curation_to_ledgers

DEFAULT_BYTE_BUDGET = 16500
MAX_DOSSIER_CHUNK_BYTES = 6500
MAX_DOSSIER_CHARS = 6500
MAX_DOSSIER_FILES = 2
MAX_DOSSIER_CHUNKS = 2
MAX_LLM_ARTIFACT_BYTES = 11500

VAULT_INDEX_FILE = "vault_dossier_01.md"
VAULT_DOSSIER_PREFIX = "vault_dossier_"
VAULT_CHUNK_PREFIX = "vault_dossier_"
VAULT_STATE_FILE = ".vault_state.json"
VAULT_CURATE_FILE = "vault_curate_payload.json"
VAULT_REPORT_FILE = "vault_archive_report.md"
VAULT_FALLBACK_RESULT_FILE = "vault_fallback_result.json"
VAULT_FALLBACK_REVIEW_FILE = "vault_fallback_review.md"

BENIGN_PROSE_NUMS: frozenset[str] = frozenset({
    *(str(n) for n in range(0, 11)),
    "12", "14", "15", "16", "20", "23", "24", "32", "64", "100",
    "120", "240", "256", "1024", "1480", "5000", "6000", "6500", "6800",
    "8000", "10500", "16500", "16.5", "10.5", "6.8", "100%", "100.0%",
})

D0006_POSITIVE_STATUSES = frozenset({"completed", "answered", "success"})
VALID_STATUS_SET = frozenset({"completed", "answered", "success", "partial", "failed", "insufficient_input", "blocked"})
PLACEHOLDER_STRINGS = frozenset({"todo", "pending", "未产出", "待填写", "tbd", "placeholder", "stub", "none"})
FORBIDDEN_RESIDUE_TOKENS = (
    "【待精译锚点】",
    "baseline_scaffold",
    "No defect-driven entries",
    '"c11_state":"fallback"',
    '"c11_state": "fallback"',
    "O:\\1_SocietyProject",
    "o:\\1_SocietyProject",
    "C:\\Users\\",
)
RESIDUE_WORD_EXPR = re.compile(r"\b(?:TODO|TBD|PLACEHOLDER)\b|未产出|待填写", re.I)
DISCLAIMER_EXPR = re.compile(
    r"(?:as\s+an\s+ai\b|i\s+cannot\s+(?:access|verify\s+directly)|unable\s+to\s+access\s+the\s+actual"
    r"|作为\s*ai|作为人工智能|无法直接访问|仅供模拟参考|仅为推演示例|无法访问本地文件)",
    re.I,
)
PRIVATE_URI_EXPR = re.compile(
    r"(?:[A-Za-z]:\\(?:Users|Windows|1_SocietyProject)\\|/Users/[A-Za-z0-9_.-]+/|file:///|https?://(?:localhost|127\.0\.0\.1)\b)",
    re.I,
)
EXTERNAL_URL_EXPR = re.compile(r"https?://[^\s)\]'\"<>]+", re.I)
DOI_SCAN_EXPR = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")
SCI_UNIT_NUM_EXPR = re.compile(
    r"(?<![A-Za-z0-9_])([-+]?\d+(?:\.\d+)?)\s*(?:eV|keV|MeV|nm|μm|um|mm|cm|m/s|km/s|M_J|Pa|bar|Hz|MHz|GHz|mol)\b"
)
INEQ_PAIR_EXPR = re.compile(r"([<>]=?|[≤≥])\s*([-+]?\d+(?:\.\d+)?)")
MD_HEADING_NUM_EXPR = re.compile(r"(?m)^\s*#{1,6}\s*\d+(?:\.\d+)*\.?\s+")
MD_LIST_NUM_EXPR = re.compile(r"(?m)^\s*\d+[.)]\s+")
ID_CODE_STRIP_EXPR = re.compile(
    r"\b(?:Q\d+|VER-\d+|DUP-\d+|ISO\s*14721|SHA-?256|UTF-?8|0o?[0-7]{3}|v\d+(?:\.\d+)*|rev\d+|rc\d+|BL\d+W\d+|Si\d+)\b",
    re.I,
)
HEX_TOKEN_STRIP_EXPR = re.compile(
    r"(?:__[0-9a-f]{7,64}\b|\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,64}\b)",
    re.I,
)
DELETION_CLAIM_EXPR = re.compile(
    r"(?:(?<!不)(?<!严禁)(?<!绝不)(?<!未)(?<!禁止)(?:已删除重复|删除了重复|删除了源|已清理旧版本文件|已清除重复)"
    r"|(?<!not\s)(?<!never\s)(?<!without\s)(?:deleted\s+duplicate|deleted\s+source|removed\s+original\s+files))",
    re.I,
)

HONEST_EMPTY_LIST_SLOTS = frozenset({
    "duplicates", "doi_duplicates", "near_duplicates", "versions", "conflicts", "skips",
    "aliases", "unresolved_metadata", "renamed", "uncertainty", "missing_information",
    "change_log", "workorder_answers", "contract_unmapped",
})

ANCHOR_SUPERSET_KEYS: tuple[str, ...] = (
    "case_id",
    "status",
    "status_reason",
    "mode",
    "applied",
    "files",
    "manifest",
    "duplicates",
    "versions",
    "conflicts",
    "skips",
    "quarantine_recovery",
    "workorder_answers",
    "rollback_manifest",
    "stats",
    "unresolved_metadata",
    "evidence",
    "state",
    "report",
    "uncertainty",
    "missing_information",
    "change_log",
    "verification",
)

COMPANION_DELIVERABLES: tuple[str, ...] = (
    "manifest.csv",
    "quarantine.json",
    "metadata.json",
    "versions.json",
    "operations.jsonl",
    "rollback.json",
    "run-review.md",
)

WORD_TOK_EXPR = re.compile(r"[a-z0-9_.\-]+")
HAN_RUN_EXPR = re.compile(r"[\u4e00-\u9fff]+")
DATA_NUM_CONSERVE_EXPR = re.compile(
    r"(?<![0-9A-Za-z_.\-])(?:[-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?%?|[-+]?\d+(?:\.\d+)?%?)"
)
SIMPLE_NUM_EXPR = re.compile(r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?(?![A-Za-z0-9_])")
WORKORDER_Q_EXPR = re.compile(r"(?:^|\n)\s*(?:[-*]\s*)?(?:\*\*)?(Q\d+)(?:\*\*)?\s*[:：]\s*(.+)")
ENUM_HINT_EXPR = re.compile(r"(?:one\s+of|enum|values?)\s*[:：]?\s*([A-Za-z0-9_,|\s/\-]+)", re.I)
HAN_STOP_CHARS = frozenset("的是在了与和为及有何其哪该这那把被将从到按以对中于等否吗呢")

CROSS_LANG_SYNONYMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("定稿", ("final", "accepted", "calibrated", "authoritative")),
    ("初稿", ("draft", "preliminary", "initial")),
    ("吸收边", ("edge", "k-edge", "xanes", "threshold", "ev", "inflection")),
    ("白线", ("white-line", "peak", "e_wl")),
    ("峰位", ("peak", "position", "white-line")),
    ("能量", ("energy", "ev", "peak", "edge")),
    ("分辨率", ("resolution", "fsc", "gold-standard")),
    ("颗粒", ("particle", "particles")),
    ("锐化", ("sharpening", "b-factor")),
    ("标定", ("calibration", "calibrated", "foil", "reference")),
    ("振幅", ("amplitude", "semi-amplitude")),
    ("速度", ("velocity", "radial")),
    ("质量", ("mass", "masses")),
    ("周期", ("period", "orbital")),
    ("密度", ("density", "bulk")),
    ("温度", ("temperature", "kelvin")),
    ("速率", ("rate", "kinetic")),
    ("重复", ("duplicate", "mirror", "alias", "keep_all_no_delete")),
    ("镜像", ("mirror", "alias", "backup", "keep_all_no_delete")),
    ("对称", ("symmetric", "alias_of", "duplicate_of", "mirror")),
    ("有向", ("directed", "supersedes", "derived_from", "dag")),
    ("伪环", ("cycle", "acyclic", "alias_of", "duplicate_of")),
    ("原则", ("policy", "keep_all_no_delete", "严禁", "规定")),
    ("策略", ("policy", "keep_all_no_delete", "约定", "原则")),
    ("冲突", ("conflict", "stem_ambiguity", "collision", "sha8")),
    ("同名", ("collision", "stem_ambiguity", "overwrite", "sha8")),
    ("跨目录", ("collision", "stem_ambiguity", "overwrite")),
    ("质控", ("qc", "notes", "log", "grid")),
    ("归档", ("archive", "keep_all_no_delete", "quarantine")),
    ("检疫", ("quarantine", "broken", "empty", "zero", "malformed", "scan")),
    ("扫描", ("scan", "scanned", "ocr", "text_layer", "quarantine")),
    ("异常", ("quarantine", "empty", "broken", "corrupt", "malformed", "scan")),
    ("回滚", ("rollback", "undo", "remove_file")),
    ("替代", ("supersedes", "replaces", "derived_from", "revised")),
    ("版本", ("version", "revised", "final", "draft")),
    ("数值", ("revised", "measured", "value", "ev")),
    ("修订", ("revised", "calibrated", "updated")),
)

SCHEMA_ALIAS_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("case_id", ("case_id", "caseid", "id")),
    ("status", ("status", "case_status", "run_status")),
    ("status_reason", ("status_reason",)),
    ("mode", ("mode", "execution_mode", "run_mode")),
    ("files", ("files", "inventory", "items", "records", "file_inventory", "documents", "file_list")),
    ("manifest", ("manifest", "archive_manifest", "ingest_manifest", "moves", "operations", "operations_log")),
    ("plan_actions", ("plan_actions", "actions", "planned_actions")),
    ("applied", ("applied", "is_applied")),
    ("applied_records", ("applied_records", "materialized_records")),
    ("state", ("state", "states", "tree", "directory_tree", "library_state", "layout", "directory_structure")),
    ("duplicates", ("duplicates", "dupes", "duplicate_groups", "exact_duplicates", "dedup_groups")),
    ("doi_duplicates", ("doi_duplicates", "shared_doi", "doi_groups")),
    ("near_duplicates", ("near_duplicates", "similar_files")),
    ("versions", ("versions", "version_chains", "version_dag", "revision_chain", "lineage", "version_map")),
    ("conflicts", ("conflicts", "collisions")),
    ("skips", ("skips", "skipped", "exceptions")),
    ("quarantine_recovery", ("quarantine_recovery", "quarantine", "quarantined", "recovery", "recovery_plan", "recovery_guidance")),
    ("aliases", ("aliases", "declared_aliases_resolved", "alias_map")),
    ("metadata", ("metadata", "metadata_index", "fields", "dublin_core", "knowledge_index")),
    ("unresolved_metadata", ("unresolved_metadata", "missing_fields")),
    ("citation_key_index", ("citation_key_index", "citations", "bibtex", "bibliography")),
    ("renamed", ("renamed", "renames", "normalized_names")),
    ("rollback_manifest", ("rollback_manifest", "rollback_plan", "rollback")),
    ("workorder_answers", ("workorder_answers", "answers", "searches", "queries", "qa", "questions")),
    ("library_audit", ("library_audit", "audit", "audit_summary")),
    ("stats", ("stats", "statistics", "counts")),
    ("hashes", ("hashes", "checksums", "digests")),
    ("coverage", ("coverage", "read_coverage")),
    ("evidence", ("evidence", "provenance", "sources")),
    ("report", ("report", "summary", "review", "handover_summary")),
    ("uncertainty", ("uncertainty", "limitations", "notes")),
    ("missing_information", ("missing_information", "gaps", "evidence_gaps")),
    ("change_log", ("change_log", "logs", "run_log", "audit_log")),
    ("verification", ("verification", "selfcheck", "checks")),
    ("output_contract_fields", ("output_contract_fields",)),
    ("contract_extras", ("contract_extras",)),
    ("contract_unmapped", ("contract_unmapped",)),
)


@dataclass(slots=True)
class FieldContract:
    name: str
    description: str
    expected_type: str
    allowed_enum: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ContractAuditResult:
    ok: bool
    errors: list[str]
    checks: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "errors": self.errors, "checks": self.checks}


@dataclass(slots=True)
class PackagedRunSummary:
    ok: bool
    case_id: str
    status: str
    status_reason: str
    result_path: Path
    result_bytes: int
    within_budget: bool
    files_total: int
    verified_hashes: int
    quarantined_count: int
    duplicates_count: int
    version_chains_count: int
    conflicts_count: int
    skips_count: int
    answered_questions: int
    total_questions: int
    inputs_modified: bool
    dag_acyclic: bool
    manifest_count: int = 0
    applied_count: int = 0
    vault_index_path: Path | None = None
    vault_index_bytes: int = 0
    chunk_files: list[str] = field(default_factory=list)
    checks_passed: str = "0/0"
    missing_contract_keys: list[str] = field(default_factory=list)
    missing_anchor_keys: list[str] = field(default_factory=list)
    missing_companion_files: list[str] = field(default_factory=list)
    curation_applied: list[str] = field(default_factory=list)
    curation_rejected: list[str] = field(default_factory=list)
    unmapped_keys: list[str] = field(default_factory=list)
    stage: str = "turn1_prepare"
    signal: str | None = None

    def to_compact_dict(self) -> dict[str, Any]:
        virtual_res = f"/app/output/{self.result_path.name}" if self.result_path else "/app/output/result.json"
        virtual_dossiers = [
            (p if str(p).startswith("/app/work/") else f"/app/work/{Path(p).name}")
            for p in self.chunk_files[:MAX_DOSSIER_FILES]
        ]
        companions_ok = max(len(COMPANION_DELIVERABLES) - len(self.missing_companion_files), 0)
        out: dict[str, Any] = {
            "ok": self.ok,
            "stage": self.stage,
            "case_id": self.case_id,
            "status": self.status,
            "files_total": self.files_total,
            "manifest_count": self.manifest_count,
            "applied_count": self.applied_count,
            "verified_hashes": self.verified_hashes,
            "quarantine_count": self.quarantined_count,
            "duplicates": self.duplicates_count,
            "version_chains": self.version_chains_count,
            "conflicts": self.conflicts_count,
            "skips": self.skips_count,
            "qa_count": f"{self.answered_questions}/{self.total_questions}",
            "checks": self.checks_passed,
            "companions_verified": companions_ok,
            "dag_acyclic": self.dag_acyclic,
            "inputs_modified": self.inputs_modified,
            "result_bytes": self.result_bytes,
            "within_budget": self.within_budget,
            "missing_contract_keys": self.missing_contract_keys,
            "missing_anchor_keys": self.missing_anchor_keys,
            "missing_companion_files": self.missing_companion_files,
            "result_path": virtual_res,
        }
        if self.stage == "turn1_prepare":
            out["dossier_files"] = virtual_dossiers
            out["next_step"] = (
                "Baseline deliverables complete. Next: parallel read_file on the dossier_files, "
                "parallel write_file /app/work/vault_curate_payload.json (<=8000B) & "
                "/app/work/vault_archive_report.md (<=8000B), then run "
                "/skills/weekly-skill/scripts/run_skill.py finalize --autofix."
            )
        else:
            out["verified_all"] = bool(self.ok and not self.missing_companion_files)
            out["curation_applied"] = list(self.curation_applied)
            out["rejected_items"] = list(self.curation_rejected)
            if self.signal:
                out["signal"] = self.signal
        return out


def extract_data_numbers(text: str, strip_md_lists: bool = False) -> set[str]:
    """Extract numeric tokens while ignoring section/heading/identifier/hex tokens."""
    raw = text or ""
    if strip_md_lists:
        raw = MD_HEADING_NUM_EXPR.sub("", raw)
        raw = MD_LIST_NUM_EXPR.sub("", raw)
    cleaned = ID_CODE_STRIP_EXPR.sub(" ", raw)
    cleaned = HEX_TOKEN_STRIP_EXPR.sub(" ", cleaned)
    found: set[str] = set()
    for m in DATA_NUM_CONSERVE_EXPR.finditer(cleaned):
        prefix = cleaned[: m.start()].rstrip()
        if prefix and prefix[-1] in ("§", "¶", "#"):
            continue
        tok = m.group(0).replace(",", "")
        if tok:
            found.add(tok)
    return found


def _clip_chars_clean(text: str, max_chars: int) -> str:
    """Clip markdown text strictly within max_chars at line boundaries, closing open code fences."""
    if len(text) <= max_chars:
        return text
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    used = 0
    budget = max(max_chars - 16, 100)
    for ln in lines:
        if used + len(ln) > budget:
            break
        kept.append(ln)
        used += len(ln)
    out = "".join(kept).rstrip()
    if out.count("```") % 2 == 1:
        out = out + "\n```"
    return out + "\n"


def parse_contract_fields(case_obj: dict[str, Any]) -> list[FieldContract]:
    """Parse dict, JSON Schema (properties+required), {fields: ...}, or list output_contract."""
    if not isinstance(case_obj, dict):
        return []
    raw_oc = case_obj.get("output_contract")
    if isinstance(raw_oc, dict) and isinstance(raw_oc.get("fields"), (list, dict)) and "properties" not in raw_oc:
        raw_oc = raw_oc["fields"]

    def _infer_type(desc: str, schema: dict[str, Any] | None) -> str:
        if isinstance(schema, dict) and isinstance(schema.get("type"), str):
            t = schema["type"].strip().lower()
            if t in {"array", "list"}:
                return "array"
            if t in {"object", "dict", "map"}:
                return "object"
            if t in {"string", "str"}:
                return "string"
            if t in {"boolean", "bool"}:
                return "boolean"
            if t in {"integer", "number", "float"}:
                return "number"
        low = desc.strip().lower()
        if re.match(r"^(?:an?\s+)?(?:array|list)\b", low):
            return "array"
        if re.match(r"^(?:an?\s+)?(?:object|dict|map|mapping|record|block)\b", low):
            return "object"
        if re.match(r"^(?:a\s+)?(?:string|concise|short|text|summary|one\s+of)\b", low):
            return "string"
        if re.match(r"^(?:a\s+)?bool", low):
            return "boolean"
        return "any"

    def _parse_enum(desc: str, schema: dict[str, Any] | None) -> list[str]:
        if isinstance(schema, dict) and isinstance(schema.get("enum"), list):
            return [str(x).strip() for x in schema["enum"] if str(x).strip()]
        m = ENUM_HINT_EXPR.search(desc)
        if m:
            toks = [t.strip(" '\",.;()") for t in re.split(r"[,|/]|\bor\b", m.group(1)) if t.strip(" '\",.;()")]
            clean = [t for t in toks if re.fullmatch(r"[A-Za-z0-9_\-]+", t)]
            if clean:
                return clean
        if "|" in desc:
            toks = [t.strip(" '\",.;()") for t in desc.split("|") if t.strip(" '\",.;()")]
            clean = [t for t in toks if re.fullmatch(r"[A-Za-z0-9_\-]+", t)]
            if len(clean) >= 2:
                return clean
        return []

    specs: list[FieldContract] = []
    seen: set[str] = set()
    if isinstance(raw_oc, dict):
        if isinstance(raw_oc.get("properties"), dict):
            for k, v in raw_oc["properties"].items():
                name = str(k)
                desc = str(v.get("description") or "") if isinstance(v, dict) else str(v)
                sch = v if isinstance(v, dict) else None
                specs.append(FieldContract(name, desc, _infer_type(desc, sch), _parse_enum(desc, sch)))
                seen.add(name)
            for req_k in raw_oc.get("required") or []:
                if isinstance(req_k, str) and req_k not in seen:
                    specs.append(FieldContract(req_k, "", "any", []))
                    seen.add(req_k)
        else:
            for k, v in raw_oc.items():
                name = str(k)
                desc = str(v.get("description") or v.get("type") or "") if isinstance(v, dict) else str(v)
                sch = v if isinstance(v, dict) else None
                specs.append(FieldContract(name, desc, _infer_type(desc, sch), _parse_enum(desc, sch)))
                seen.add(name)
    elif isinstance(raw_oc, list):
        for entry in raw_oc:
            if isinstance(entry, str) and entry.strip() and entry.strip() not in seen:
                specs.append(FieldContract(entry.strip(), "", "any", []))
                seen.add(entry.strip())
            elif isinstance(entry, dict):
                nm = str(entry.get("name") or entry.get("key") or entry.get("field") or "").strip()
                if nm and nm not in seen:
                    desc = str(entry.get("description") or entry.get("type") or "")
                    specs.append(FieldContract(nm, desc, _infer_type(desc, entry), _parse_enum(desc, entry)))
                    seen.add(nm)
    return specs


def resolve_canonical_slot(field_name: str) -> str | None:
    norm = re.sub(r"[^a-z0-9]+", "_", field_name.lower()).strip("_")
    for canonical, aliases in SCHEMA_ALIAS_MAP:
        if norm == canonical or norm in aliases:
            return canonical
    for canonical, aliases in SCHEMA_ALIAS_MAP:
        if any(a in norm for a in aliases if len(a) >= 5):
            return canonical
    return None


def audit_result_payload(
    result: dict[str, Any],
    case_obj: dict[str, Any] | None = None,
    materials_text: str = "",
    verified_numbers: set[str] | None = None,
) -> ContractAuditResult:
    """Verify contract root keys, status enum, verification consistency, and claim/quote conservation."""
    errors: list[str] = []
    checks: list[dict[str, Any]] = []

    def _rec(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"check": name, "pass": bool(passed), "detail": detail})
        if not passed:
            errors.append(f"{name}: {detail}")

    _rec("json_object_valid", isinstance(result, dict), "parsed")
    _rec("case_id_present", bool(result.get("case_id")), str(result.get("case_id") or ""))

    specs = parse_contract_fields(case_obj or {})
    if specs:
        missing = [s.name for s in specs if s.name not in result]
        _rec("contract_keys_present", not missing, ",".join(missing[:8]) or "all_present")
        bad_placeholders: list[str] = []
        for sp in specs:
            val = result.get(sp.name)
            slot = resolve_canonical_slot(sp.name)
            if val is None:
                bad_placeholders.append(sp.name)
            elif isinstance(val, str) and val.strip().lower() in PLACEHOLDER_STRINGS:
                bad_placeholders.append(sp.name)
            elif val == {} and slot not in {"contract_extras", "citation_key_index", "metadata"}:
                bad_placeholders.append(sp.name)
            elif val == [] and slot not in HONEST_EMPTY_LIST_SLOTS and sp.expected_type != "array":
                bad_placeholders.append(sp.name)
        _rec("no_placeholder_contract_keys", not bad_placeholders, ",".join(bad_placeholders[:8]) or "clean")

    status_val = str(result.get("status") or "").strip().lower()
    allowed_set = set(VALID_STATUS_SET)
    for sp in specs:
        if sp.name.lower() in {"status", "case_status", "run_status"} and sp.allowed_enum:
            allowed_set = {x.lower() for x in sp.allowed_enum} | set(D0006_POSITIVE_STATUSES) | {"partial", "failed", "insufficient_input", "blocked"}
            break
    _rec("status_enum_valid", status_val in allowed_set and status_val != "complete", status_val)

    raw_serial = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    residue_hits = [tok for tok in FORBIDDEN_RESIDUE_TOKENS if tok in raw_serial]
    _rec("zero_forbidden_residues", not residue_hits, ",".join(residue_hits[:3]) or "clean")

    ver = result.get("verification")
    has_ver = isinstance(ver, dict) and isinstance(ver.get("checks"), list) and len(ver["checks"]) > 0
    _rec("verification_present", has_ver, "verification.checks")
    if has_ver:
        all_ok = all(bool(c.get("pass")) for c in ver["checks"] if isinstance(c, dict))
        _rec("verification_consistent", bool(ver.get("passed")) == all_ok, f"passed={ver.get('passed')} all={all_ok}")

    mat_nums = extract_data_numbers(materials_text) | (verified_numbers or set())
    claim_issues: list[dict[str, Any]] = []
    for ck in ("workorder_answers", "evidence_map", "claims", "answers", "preserved_facts"):
        container = result.get(ck)
        rows = container if isinstance(container, list) else (list(container.values()) if isinstance(container, dict) else [])
        for row in rows:
            if not isinstance(row, dict):
                continue
            quote = str(row.get("verbatim_quote") or row.get("quote") or row.get("source_quote") or "").strip()
            ans = str(row.get("answer") or row.get("claim") or row.get("text") or row.get("statement") or "").strip()
            if quote and materials_text and quote not in materials_text:
                claim_issues.append({"issue": "quote_not_verbatim", "quote": quote[:100]})
            if ans and materials_text:
                supp_nums: set[str] = set()
                for srow in row.get("supporting_sources") or []:
                    if isinstance(srow, dict):
                        sq = str(srow.get("verbatim_quote") or "")
                        if sq and sq not in materials_text:
                            claim_issues.append({"issue": "supporting_quote_not_verbatim", "quote": sq[:80]})
                        supp_nums |= extract_data_numbers(sq)
                pool = extract_data_numbers(quote) | supp_nums | mat_nums
                unverified = sorted(
                    n for n in extract_data_numbers(ans)
                    if n not in pool and not (n.startswith(("+", "-")) and n[1:].isdigit() and n[1:] in pool)
                )
                if unverified:
                    claim_issues.append({"issue": "unverified_numbers", "nums": unverified[:5]})
    _rec("claims_and_quotes_verifiable", not claim_issues, json.dumps(claim_issues[:2], ensure_ascii=False) if claim_issues else "ok")
    return ContractAuditResult(ok=not errors, errors=errors, checks=checks)


def audit_result_file(result_path: Path, input_dir: Path | None = None, materials_dir: Path | None = None) -> ContractAuditResult:
    try:
        payload = json.loads(result_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return ContractAuditResult(ok=False, errors=[f"json_parse_error: {exc}"], checks=[{"check": "json_parse", "pass": False, "detail": str(exc)}])
    case_obj: dict[str, Any] = {}
    case_root: Path | None = None
    if input_dir is not None:
        case_root, case_fp = discover_case_location(input_dir)
        if case_fp.is_file():
            try:
                parsed = json.loads(case_fp.read_text(encoding="utf-8-sig"))
                if isinstance(parsed, dict):
                    case_obj = parsed
            except Exception:
                case_obj = {}

    mat_chunks: list[str] = []
    scan_dir = materials_dir
    if scan_dir is None:
        for cand in (
            (case_root / "materials") if case_root else None,
            (input_dir / "materials") if input_dir else None,
            case_root,
            input_dir,
        ):
            if cand is not None and cand.is_dir():
                scan_dir = cand
                break
    if scan_dir and scan_dir.is_dir():
        text_exts = {".md", ".txt", ".json", ".csv", ".tsv", ".tex", ".bib", ".yaml", ".yml"}
        seen = 0
        for p in sorted(scan_dir.rglob("*")):
            if seen >= 200:
                break
            if p.is_file() and not p.is_symlink() and p.suffix.lower() in text_exts:
                try:
                    mat_chunks.append(p.read_text(encoding="utf-8-sig", errors="replace")[:500_000])
                    seen += 1
                except OSError:
                    pass

    verified_nums: set[str] = set(BENIGN_PROSE_NUMS)
    if isinstance(payload, dict):
        for list_k in ("files", "inventory", "manifest", "state", "duplicates", "versions", "conflicts", "skips", "skipped", "workorder_answers", "answers"):
            lv = payload.get(list_k)
            if isinstance(lv, list):
                verified_nums.add(str(len(lv)))
                for row in lv:
                    if isinstance(row, dict):
                        for nk in ("bytes", "count", "reclaimable_bytes", "distinct_sha256", "bytes_delta", "lines_added", "lines_removed"):
                            if isinstance(row.get(nk), int):
                                av = abs(row[nk])
                                verified_nums.add(str(row[nk]))
                                verified_nums.add(str(av))
                                if nk in ("bytes_delta", "lines_added", "lines_removed"):
                                    verified_nums.add(f"+{av}")
                                    verified_nums.add(f"-{av}")
                        for ed in row.get("edges") or []:
                            if isinstance(ed, dict):
                                for nk in ("bytes_delta", "lines_added", "lines_removed"):
                                    if isinstance(ed.get(nk), int):
                                        av = abs(ed[nk])
                                        verified_nums.add(str(ed[nk]))
                                        verified_nums.add(str(av))
                                        verified_nums.add(f"+{av}")
                                        verified_nums.add(f"-{av}")
        ver = payload.get("verification")
        if isinstance(ver, dict):
            for nk in ("hashes_verified", "hashes_checked", "spot_checks_count"):
                if isinstance(ver.get(nk), int):
                    verified_nums.add(str(ver[nk]))
            if isinstance(ver.get("checks"), list):
                verified_nums.add(str(len(ver["checks"])))
        st = payload.get("stats")
        if isinstance(st, dict):
            for v in st.values():
                if isinstance(v, int) and not isinstance(v, bool):
                    verified_nums.add(str(v))
            ft = st.get("files_total")
            qt = st.get("quarantined_total")
            um = st.get("unresolved_metadata")
            if isinstance(ft, int) and isinstance(qt, int) and ft >= qt:
                verified_nums.add(str(ft - qt))
            if isinstance(ft, int) and isinstance(um, int) and ft >= um:
                verified_nums.add(str(ft - um))
        rb = payload.get("rollback_manifest") or payload.get("rollback") or payload.get("rollback_plan")
        if isinstance(rb, dict):
            for lk in ("created_files", "created_dirs", "undo_operations"):
                if isinstance(rb.get(lk), list):
                    verified_nums.add(str(len(rb[lk])))
            for nk in ("created_files_count", "created_dirs_count", "undo_operations_count"):
                if isinstance(rb.get(nk), int):
                    verified_nums.add(str(rb[nk]))
        qr = payload.get("quarantine_recovery") or payload.get("quarantine")
        if isinstance(qr, dict):
            if isinstance(qr.get("quarantine_count"), int):
                verified_nums.add(str(qr["quarantine_count"]))
            for qi in qr.get("items") or []:
                if isinstance(qi, dict) and isinstance(qi.get("bytes"), int):
                    verified_nums.add(str(qi["bytes"]))
    rb_side = result_path.parent / "rollback.json"
    if rb_side.is_file():
        try:
            rb_obj = json.loads(rb_side.read_text(encoding="utf-8-sig"))
            if isinstance(rb_obj, dict):
                for lk in ("created_files", "created_dirs", "undo_operations"):
                    if isinstance(rb_obj.get(lk), list):
                        verified_nums.add(str(len(rb_obj[lk])))
        except Exception:
            pass
    ver_side = result_path.parent / "versions.json"
    if ver_side.is_file():
        try:
            v_obj = json.loads(ver_side.read_text(encoding="utf-8-sig"))
            if isinstance(v_obj, dict):
                for ch in v_obj.get("versions") or []:
                    if isinstance(ch, dict):
                        for ed in ch.get("edges") or []:
                            if isinstance(ed, dict):
                                for nk in ("bytes_delta", "lines_added", "lines_removed"):
                                    if isinstance(ed.get(nk), int):
                                        av = abs(ed[nk])
                                        verified_nums.add(str(ed[nk]))
                                        verified_nums.add(str(av))
                                        verified_nums.add(f"+{av}")
                                        verified_nums.add(f"-{av}")
        except Exception:
            pass
    return audit_result_payload(payload, case_obj=case_obj, materials_text="\n".join(mat_chunks), verified_numbers=verified_nums)


class _CurationSafetyGuard:
    """Non-blocking deterministic verifier for LLM Turn-3A JSON & Turn-3B Markdown."""

    def __init__(
        self,
        corpus_text: str,
        allowed_nums: set[str],
        corpus_nums: set[str],
        corpus_dois: set[str],
        corpus_urls: set[str],
        corpus_ineqs: dict[str, set[str]],
        inputs_modified: bool,
        dag_acyclic: bool,
        zero_byte_in_data: int,
    ) -> None:
        self.corpus_text = corpus_text
        self.allowed_nums = allowed_nums
        self.corpus_nums = corpus_nums
        self.corpus_dois = corpus_dois
        self.corpus_urls = corpus_urls
        self.corpus_ineqs = corpus_ineqs
        self.inputs_modified = inputs_modified
        self.dag_acyclic = dag_acyclic
        self.zero_byte_in_data = zero_byte_in_data

    def validate_text(
        self,
        text: str,
        extra_nums: set[str] | None = None,
        strip_md_lists: bool = False,
    ) -> tuple[bool, list[str]]:
        reasons: list[str] = []
        s = (text or "").strip()
        if not s or s.lower() in PLACEHOLDER_STRINGS:
            return False, ["empty_or_placeholder"]
        for tok in FORBIDDEN_RESIDUE_TOKENS:
            if tok in s:
                reasons.append("forbidden_residue_detected")
                break
        if RESIDUE_WORD_EXPR.search(s):
            reasons.append("residue_marker")
        if DISCLAIMER_EXPR.search(s):
            reasons.append("defensive_disclaimer")
        if PRIVATE_URI_EXPR.search(s):
            reasons.append("private_uri_or_host_path")

        for um in EXTERNAL_URL_EXPR.finditer(s):
            url = um.group(0).rstrip(".,;)")
            if url not in self.corpus_urls:
                reasons.append("external_url_rejected")
                break

        for dm in DOI_SCAN_EXPR.finditer(s):
            doi = dm.group(1).rstrip(".,;)").lower()
            if doi not in self.corpus_dois:
                reasons.append("fabricated_doi_rejected")
                break

        # Negation conservation against verified deterministic invariants
        if not self.inputs_modified and re.search(
            r"(?:inputs_modified\s*[:=]\s*true|source_mutation\s*[:=]\s*['\"]?modified|源文件已被修改|已修改输入文件|input\s+files\s+were\s+modified)",
            s,
            re.I,
        ):
            reasons.append("negation_flip:inputs_modified")
        if self.dag_acyclic and re.search(
            r"(?:dag_acyclic\s*[:=]\s*false|版本链仍含环|version\s+dag\s+is\s+cyclic)",
            s,
            re.I,
        ):
            reasons.append("negation_flip:dag_acyclic")
        if DELETION_CLAIM_EXPR.search(s):
            reasons.append("negation_flip:zero_deletion_policy")
        if self.zero_byte_in_data == 0 and re.search(r"zero_byte_in_data\s*[:=]\s*[1-9]", s, re.I):
            reasons.append("negation_flip:zero_byte_in_data")

        # Numeric, sig-fig, scientific unit, and inequality conservation
        pool = self.allowed_nums | (extra_nums or set())
        unver_nums = sorted(
            n for n in extract_data_numbers(s, strip_md_lists=strip_md_lists)
            if n not in pool and not (
                n.startswith(("+", "-")) and n[1:].isdigit() and n[1:] in pool
            )
        )
        if unver_nums:
            reasons.append(f"unverified_nums:{unver_nums[:4]}")

        unit_pool = self.corpus_nums | (extra_nums or set())
        for sm in SCI_UNIT_NUM_EXPR.finditer(s):
            num_tok = sm.group(1)
            if num_tok not in unit_pool:
                reasons.append(f"unit_sigfig_mismatch:{sm.group(0)}")
                break

        for im in INEQ_PAIR_EXPR.finditer(s):
            op, num_tok = im.group(1), im.group(2)
            known_ops = self.corpus_ineqs.get(num_tok)
            if known_ops and op not in known_ops:
                norm_op = {"≤": "<=", "≥": ">="}.get(op, op)
                norm_known = {({"≤": "<=", "≥": ">="}.get(k, k)) for k in known_ops}
                if norm_op not in norm_known:
                    reasons.append(f"inequality_flip:{op}{num_tok}")
                    break

        return (len(reasons) == 0), reasons


class _WorkorderQaRetriever:
    """Decimal/filename-safe BM25 + archival-fact QA engine with strict verbatim verification."""

    def __init__(self, inventory: CorpusInventory, lineage: LineageSummary, ledger: ArchiveExecutionLedger) -> None:
        self.inventory = inventory
        self.lineage = lineage
        self.ledger = ledger
        self._by_rel = {e.source_rel: e for e in inventory.entries}
        self._row_by_rel = {r.source_rel: r for r in ledger.rows}
        self._segments: list[tuple[str, str, Counter[str]]] = []
        self._df: Counter[str] = Counter()
        self._avg_dl = 1.0
        self._build_index()

    @staticmethod
    def _split_lines(text: str) -> list[str]:
        out: list[str] = []
        for raw in text.splitlines():
            ln = raw.strip()
            if len(ln) < 6:
                continue
            out.append(ln)
            if len(ln) > 160:
                for piece in re.split(r"(?<=[。！？；])\s*|(?<=\.)\s+(?=[A-Z\u4e00-\u9fff])", ln):
                    ps = piece.strip()
                    if 12 <= len(ps) < len(ln):
                        out.append(ps)
        return out

    @staticmethod
    def _tokens(text: str, bilingual: bool = False) -> list[str]:
        low = text.lower()
        toks: list[str] = []
        for m in WORD_TOK_EXPR.findall(low):
            toks.append(m)
            if "-" in m or "_" in m:
                toks.extend(p for p in re.split(r"[-_.]+", m) if len(p) >= 2)
        for run in HAN_RUN_EXPR.findall(low):
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if bg[0] not in HAN_STOP_CHARS or bg[1] not in HAN_STOP_CHARS:
                    toks.append(bg)
            for ch in run:
                if ch not in HAN_STOP_CHARS:
                    toks.append(ch)
        if bilingual:
            for zh, en_tuple in CROSS_LANG_SYNONYMS:
                if zh in low:
                    toks.extend(en_tuple)
        return toks

    def _build_index(self) -> None:
        total = 0
        for ent in self.inventory.entries:
            if not ent.readable or not ent.extracted_text:
                continue
            for seg in self._split_lines(ent.extracted_text):
                toks = self._tokens(seg, bilingual=False)
                if not toks:
                    continue
                cnt = Counter(toks)
                self._segments.append((ent.source_rel, seg, cnt))
                total += len(toks)
                for term in cnt:
                    self._df[term] += 1
        if self._segments:
            self._avg_dl = max(total / len(self._segments), 1.0)

    def collect_questions(self) -> list[tuple[str, str]]:
        qs: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _push(qid: str, qtext: str) -> None:
            norm = re.sub(r"\s+", " ", qtext).strip()
            if norm and norm.lower() not in seen:
                seen.add(norm.lower())
                qs.append((qid, norm))

        for k in ("questions", "searches", "queries", "workorder_questions"):
            raw = self.inventory.case_obj.get(k)
            if isinstance(raw, list):
                for idx, item in enumerate(raw, 1):
                    if isinstance(item, str):
                        _push(f"Q{len(qs) + 1}", item)
                    elif isinstance(item, dict):
                        qid = str(item.get("id") or item.get("question_id") or f"Q{idx}")
                        txt = str(item.get("question") or item.get("query") or item.get("prompt") or item.get("text") or "")
                        _push(qid, txt)

        if self.inventory.task_text:
            for m in WORKORDER_Q_EXPR.finditer(self.inventory.task_text):
                _push(m.group(1).strip(), m.group(2).strip())
        return qs

    def _best_match(self, query: str, restrict_rels: set[str] | None = None) -> tuple[float, str | None, str]:
        if not self._segments:
            return 0.0, None, ""
        q_toks = self._tokens(query, bilingual=True)
        if not q_toks:
            return 0.0, None, ""
        low = query.lower()
        wants_num = any(w in low for w in (
            "多少", "数值", "吸收边", "能量", "振幅", "质量", "峰位", "白线",
            "分辨率", "颗粒", "锐化", "b-factor", "fsc", "resolution", "particle",
            "sharpening", "peak", "inflection", "value", "number", "ev", "mass", "amplitude", "rate",
        ))
        wants_head = any(w in low for w in ("定稿", "最新", "final", "current"))
        wants_dup = any(w in low for w in ("重复", "镜像", "duplicate", "mirror", "归档关系", "归档策略", "alias_of", "duplicate_of", "对称", "有向"))
        heads = {c["current"] for c in self.lineage.version_chains}
        dup_names = {Path(m).name.lower() for g in self.lineage.duplicates for m in g["members"]}
        if wants_dup and dup_names:
            q_toks.extend(sorted(dup_names))

        n_docs = len(self._segments)
        best_sc = 0.0
        best_rel: str | None = None
        best_seg = ""
        for rel, seg, cnt in self._segments:
            if restrict_rels is not None and rel not in restrict_rels:
                continue
            dl = sum(cnt.values())
            sc = 0.0
            for qt in set(q_toks):
                tf = cnt.get(qt, 0)
                if tf == 0:
                    continue
                df = self._df.get(qt, 1)
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                w = 1.6 if len(qt) >= 2 else 0.7
                sc += w * idf * (tf * 2.4) / (tf + 1.4 * (0.25 + 0.75 * dl / self._avg_dl))
            if sc > 0:
                if wants_num and SIMPLE_NUM_EXPR.search(seg) and any(
                    sym in seg for sym in ("=", "±", "+/-", "eV", "m/s", "M_J", " A", "A^2", "FSC", "particles", "%", " K", "mol", "nm", "keV")
                ):
                    sc *= 1.55
                if wants_head and rel in heads:
                    sc *= 1.4
                if wants_dup:
                    seg_low = seg.lower()
                    hits = sum(1 for dn in dup_names if dn in seg_low)
                    if hits:
                        sc *= 1.0 + 0.35 * hits
                    if any(mk in seg_low for mk in ("keep_all_no_delete", "归档原则", "归档约定", "严禁", "不得", "策略", "对称", "有向")):
                        sc *= 1.7
                    elif any(mk in seg_low for mk in ("alias_of", "duplicate_of", "镜像", "副本")):
                        sc *= 1.25
            if sc > best_sc:
                best_sc = sc
                best_rel = rel
                best_seg = seg
        return best_sc, best_rel, best_seg

    def _complementary_doc_line(self, query: str, rel: str | None, primary_seg: str) -> str:
        """Extract one complementary verbatim quantitative line from the same document if query spans multiple metrics."""
        if not rel or not primary_seg:
            return ""
        ent = self._by_rel.get(rel)
        if ent is None or not ent.extracted_text:
            return ""
        q_set = set(self._tokens(query, bilingual=True))
        prim_set = set(self._tokens(primary_seg, bilingual=False))
        uncovered = q_set - prim_set
        if not uncovered:
            return ""
        lines = [ln.strip() for ln in ent.extracted_text.splitlines() if 16 <= len(ln.strip()) <= 240]
        prim_idx = next((i for i, ln in enumerate(lines) if primary_seg in ln or ln in primary_seg), -1)
        best_sc = 0.0
        best_ln = ""
        for idx, ln in enumerate(lines):
            if ln == primary_seg or primary_seg in ln or ln in primary_seg:
                continue
            if not SIMPLE_NUM_EXPR.search(ln):
                continue
            ltoks = set(self._tokens(ln, bilingual=False))
            new_hits = len(ltoks & uncovered)
            if new_hits == 0:
                continue
            sc = float(new_hits)
            if prim_idx >= 0 and abs(idx - prim_idx) <= 2:
                sc += 1.5
            if any(sym in ln for sym in ("=", "±", "+/-", "eV", " A", "A^2", "FSC", "particles", "m/s", "M_J", "mol", " K")):
                sc += 1.0
            if sc > best_sc:
                best_sc = sc
                best_ln = ln
        ok_c, clean_c = self._check_verbatim(rel, best_ln)
        return clean_c if ok_c else ""

    def _check_verbatim(self, rel: str | None, quote: str) -> tuple[bool, str]:
        if not rel or not quote:
            return False, ""
        ent = self._by_rel.get(rel)
        if ent is None or not ent.extracted_text:
            return False, ""
        if quote in ent.extracted_text:
            return True, quote
        stripped = quote.strip()
        for line in ent.extracted_text.splitlines():
            if stripped and stripped in line:
                return True, stripped
        return False, ""

    def _find_supporting_sources(self, primary_rel: str | None, qtext: str, ask_version: bool) -> list[dict[str, str]]:
        support: list[dict[str, str]] = []
        seen_rels: set[str] = {primary_rel} if primary_rel else set()
        if ask_version and self.lineage.version_chains:
            ch = self.lineage.version_chains[0]
            sup_set = set(ch.get("superseded") or []) - seen_rels
            if sup_set:
                sc_s, s_rel, s_seg = self._best_match(qtext, restrict_rels=sup_set)
                ok_s, sq = self._check_verbatim(s_rel, s_seg)
                if sc_s > 0.5 and ok_s and s_rel:
                    support.append({"source_rel": s_rel, "verbatim_quote": sq})
                    seen_rels.add(s_rel)
            note_rels = {
                e.source_rel for e in self.inventory.entries
                if e.readable and e.source_rel not in seen_rels and e.category in {"notes", "documents"}
                and any(k in e.extracted_text.lower() for k in ("supersedes", "derived_from", "替代", "取代"))
            }
            if note_rels:
                sc_n, n_rel, n_seg = self._best_match("supersedes 替代 定稿 校准 历元 标定", restrict_rels=note_rels)
                ok_n, nq = self._check_verbatim(n_rel, n_seg)
                if sc_n > 0.5 and ok_n and n_rel:
                    support.append({"source_rel": n_rel, "verbatim_quote": nq})
        return support

    def resolve_all(self) -> list[dict[str, Any]]:
        answers: list[dict[str, Any]] = []
        undo_count = len(self.ledger.created_files) + len(self.ledger.created_dirs)
        for qid, qtext in self.collect_questions():
            low = qtext.lower()
            ask_sym_sep = any(w in low for w in ("alias_of", "duplicate_of", "对称", "有向", "伪环", "环路", "symmetric", "directed", "cycle"))
            ask_dup = any(w in low for w in ("重复", "镜像", "duplicate", "mirror", "alias"))
            ask_version = any(w in low for w in ("定稿", "最新", "current", "final", "版本链", "version chain", "演进", "演化", "差异", "supersed")) or (
                ("版本" in low or "version" in low) and not ask_sym_sep and not ask_dup
            )
            ask_conflict = any(w in low for w in (
                "冲突", "歧义", "stem_ambiguity", "conflict", "覆盖", "覆写",
                "同名", "跨目录", "碰撞", "消歧", "collision", "same name", "duplicate name",
            ))
            ask_quarantine = any(w in low for w in (
                "检疫", "隔离", "异常", "quarantine", "扫描", "scan", "scanned",
                "ocr", "文本层", "text layer", "破损", "损坏", "加密", "零字节", "corrupt", "encrypted",
            ))
            ask_rollback = any(w in low for w in ("回滚", "rollback"))
            ask_overview = any(w in low for w in (
                "元数据", "目录", "结构", "盘点", "总数", "权限", "归档策略", "概述", "汇总",
                "metadata", "inventory", "directory", "structure", "permissions", "overview", "summary",
            ))

            wants_num_q = any(w in low for w in (
                "多少", "数值", "吸收边", "能量", "振幅", "质量", "峰位", "白线",
                "分辨率", "颗粒", "锐化", "b-factor", "fsc", "resolution", "particle",
                "sharpening", "peak", "inflection", "value", "number", "ev", "mass", "amplitude", "rate",
            ))
            score, rel, seg = self._best_match(qtext)
            ok_v, vquote = self._check_verbatim(rel, seg)
            if not ok_v:
                vquote = ""
            comp_quote = self._complementary_doc_line(qtext, rel, vquote) if (ok_v and wants_num_q) else ""

            facts: list[str] = []
            extras: dict[str, Any] = {}

            if ask_version:
                if self.lineage.version_chains:
                    ch = self.lineage.version_chains[0]
                    cur = ch["current"]
                    row = self._row_by_rel.get(cur)
                    ent = self._by_rel.get(cur)
                    tgt = f"library/{row.target_rel}" if (row and row.target_rel) else "-"
                    sup_str = "、".join(ch.get("superseded") or []) or "无"
                    facts.append(
                        f"当前有效定稿为 {cur}（落库 {tgt}，{ent.bytes_size if ent else 0} B），"
                        f"属无环版本链 {ch['chain_id']}（旧稿 {sup_str} 保留入 _archive/）"
                    )
                    extras["version_chain"] = ch["chain_id"]
                    extras["current_version"] = cur
                    supp = self._find_supporting_sources(rel, qtext, ask_version=True)
                    if comp_quote and rel:
                        supp.insert(0, {"source_rel": rel, "verbatim_quote": comp_quote})
                    if supp:
                        extras["supporting_sources"] = supp
                else:
                    facts.append("本批次未检出满足五条件或显式演进标注的版本链（versions=[]，dag_acyclic=true）")
            elif comp_quote and rel:
                extras["supporting_sources"] = [{"source_rel": rel, "verbatim_quote": comp_quote}]

            if ask_dup:
                if self.lineage.duplicates:
                    g0 = self.lineage.duplicates[0]
                    desc = "；".join(
                        f"{g['group_id']} 由 {' 与 '.join(g['members'])} 构成（均为 {g['bytes']} B，完整 SHA-256 字节全同）"
                        for g in self.lineage.duplicates
                    )
                    facts.append(f"精确重复组 {desc}；策略恒为 keep_all_no_delete，所有成员独占落库严禁删源")
                    extras["duplicate_group"] = g0["group_id"]
                    extras["members"] = list(g0["members"])
                else:
                    facts.append("本批次未检出字节全同的精确重复组（duplicates=[]），策略恒为 keep_all_no_delete")

            if ask_sym_sep or (ask_dup and self.lineage.symmetric_relations):
                facts.append(
                    f"对称关系（alias_of/duplicate_of 等共 {len(self.lineage.symmetric_relations)} 组）严格隔离于 symmetric_relations（excluded_from_directed_dag=true），"
                    f"严禁注入有向版本边，防止精确副本或双向别名在 3 色 DFS+Kahn 拓扑图中引入伪环（dag_acyclic={str(self.lineage.dag_acyclic).lower()}，cycles_broken={self.lineage.cycles_broken}）"
                )

            if ask_quarantine:
                if self.ledger.quarantine_records:
                    qdesc = "、".join(
                        f"{q['source_rel']}（{q['anomaly_code']}，{q['bytes']}B）"
                        for q in self.ledger.quarantine_records
                    )
                    qroot = f"library/{self.inventory.config.project}/_quarantine/"
                    facts.append(
                        f"检疫隔离 {len(self.ledger.quarantine_records)} 件异常/扫描件：{qdesc}；"
                        f"原字节留存 {qroot}、data/ 零字节=0、metadata_fabricated=false（扫描 PDF 不臆测 OCR，待离线授权处理，未知字段守 null）"
                    )
                    extras["quarantined"] = [
                        {"source_rel": q["source_rel"], "reason": q["anomaly_code"], "bytes": q["bytes"]}
                        for q in self.ledger.quarantine_records
                    ]
                else:
                    facts.append("本批次未检出需检疫隔离的零字节、破损或无文本层扫描件（quarantine_count=0，data/ 零字节数=0）")

            if ask_conflict:
                all_c = self.lineage.conflicts + self.ledger.conflicts
                if all_c:
                    c_parts: list[str] = []
                    for c in all_c[:4]:
                        ctype = str(c.get("type") or "")
                        if ctype == "stem_ambiguity":
                            mems = " 与 ".join(c.get("members") or [])
                            c_parts.append(f"跨目录同名 {mems or c.get('stem_key')} 记 stem_ambiguity 冲突不强行合并")
                        elif ctype == "target_collision":
                            c_parts.append(f"{c.get('source_rel')} 按 __<sha8> 尾缀消歧至 library/{c.get('resolved_target')}")
                        elif ctype == "version_dag_cycle_broken":
                            c_parts.append(f"3 色 DFS 拆解逆向环边 {c.get('dropped_edge')}")
                        else:
                            c_parts.append(f"{ctype}（{c.get('stem_key') or c.get('source_rel')} -> {c.get('resolved_target') or c.get('resolution')}）")
                    facts.append(f"冲突按 silent_overwrite=false 显式消歧入账：{'；'.join(c_parts)}")
                else:
                    facts.append("本批次未检出命名冲突、同干歧义或版本环路（conflicts=[]，silent_overwrite=false）")

            if ask_overview and not facts:
                unres_cnt = sum(1 for e in self.inventory.entries if e.unresolved_fields)
                facts.append(
                    f"本批次共盘点 {len(self.inventory.entries)} 件资料并完成 {self.ledger.disk_verified}/{self.ledger.disk_expected} "
                    f"件实盘 SHA-256 校验，检疫隔离 {len(self.ledger.quarantine_records)} 件，未解析必填元数据 {unres_cnt} 件均诚实守 null，"
                    f"源目录 inputs_modified={str(self.ledger.inputs_modified).lower()}"
                )

            if ask_rollback:
                facts.append(
                    f"无损回滚依 rollback.json 逆序移除本次新建的 {len(self.ledger.created_files)} 件输出文件并清理 "
                    f"{len(self.ledger.created_dirs)} 个空目录（共 {undo_count} 步），源目录 inputs_modified={str(self.ledger.inputs_modified).lower()} 无需恢复"
                )
                extras["rollback_reference"] = (
                    f"rollback.json (created_files={len(self.ledger.created_files)}, "
                    f"created_dirs={len(self.ledger.created_dirs)}, undo_operations={undo_count}, "
                    f"inputs_modified={str(self.ledger.inputs_modified).lower()})"
                )

            if score < 1.2 and not facts:
                answers.append({
                    "id": qid,
                    "question_id": qid,
                    "question": qtext,
                    "status": "insufficient_evidence",
                    "answer": "未在当前语料中检索到足以支撑该问题的确切原文证据。",
                    "source_rel": None,
                    "verbatim_quote": "",
                })
            else:
                quote_tail = f"{vquote} | {comp_quote}" if (vquote and comp_quote) else vquote
                if facts and quote_tail:
                    ans = "；".join(facts) + f"。原文逐字依据：{quote_tail}"
                elif facts:
                    ans = "；".join(facts) + "。"
                else:
                    ans = quote_tail
                rec: dict[str, Any] = {
                    "id": qid,
                    "question_id": qid,
                    "question": qtext,
                    "status": "answered",
                    "answer": ans,
                    "source_rel": rel if ok_v else (self.inventory.entries[0].source_rel if self.inventory.entries else None),
                    "verbatim_quote": vquote,
                }
                rec.update(extras)
                answers.append(rec)
        return answers


class ContractPackager:
    """Turn-1 complete contract sealer + dossier emitter and Step-3 non-destructive curation merger."""

    def __init__(
        self,
        inventory: CorpusInventory,
        lineage: LineageSummary,
        ledger: ArchiveExecutionLedger,
        work_dir: Path,
        out_dir: Path,
        result_path: Path | None = None,
        byte_budget: int = DEFAULT_BYTE_BUDGET,
        invocation_cmd: str = "/skills/weekly-skill/scripts/run_skill.py prepare",
        stage: str = "turn1_prepare",
        emit_stop_signal: bool = False,
    ) -> None:
        self.inventory = inventory
        self.lineage = lineage
        self.ledger = ledger
        self.work_dir = work_dir
        self.out_dir = out_dir
        self.result_path = result_path if result_path is not None else (out_dir / "result.json")
        self.byte_budget = min(max(int(byte_budget), 4096), DEFAULT_BYTE_BUDGET)
        self.invocation_cmd = invocation_cmd
        self.stage = stage
        self.emit_stop_signal = emit_stop_signal

    def _is_finalize_stage(self) -> bool:
        return self.stage in {"turn3_finalize", "turn4_finalize", "finalize"}

    def _check_cross_turn_immutability(self) -> tuple[bool, str]:
        """On Turn 4, also compare Turn-1 saved pre_input_digest with current post_snapshot."""
        state_path = self.work_dir / VAULT_STATE_FILE
        if not state_path.is_file():
            return (not self.ledger.inputs_modified), "single_turn_snapshot"
        try:
            st_obj = json.loads(state_path.read_text(encoding="utf-8-sig"))
            t1_dig = str(st_obj.get("pre_input_digest") or "")
            post_dig = self.ledger.post_snapshot.root_sha256 if self.ledger.post_snapshot else ""
            if t1_dig and post_dig and t1_dig != post_dig:
                self.ledger.inputs_modified = True
                self.ledger.immutability_deltas.append("cross_turn_pre_digest_mismatch")
                return False, f"turn1_digest={t1_dig[:12]}!=post={post_dig[:12]}"
            return (not self.ledger.inputs_modified), f"turn1==pre==post({post_dig[:12]})"
        except Exception:
            return (not self.ledger.inputs_modified), "state_unreadable_fallback_local"

    def _determine_status(self, specs: list[FieldContract], qa_list: list[dict[str, Any]]) -> tuple[str, str]:
        st_spec = next((s for s in specs if s.name.lower() in {"status", "case_status", "run_status"}), None)
        allowed = st_spec.allowed_enum if (st_spec and st_spec.allowed_enum) else [
            "completed", "answered", "success", "partial", "failed", "insufficient_input", "blocked"
        ]
        by_low = {v.lower(): v for v in allowed}

        def _choose_degraded(order: tuple[str, ...]) -> str:
            for cand in order:
                if cand in by_low:
                    return by_low[cand]
            return order[0]

        def _choose_positive() -> str:
            # Strictly enforce D0006_POSITIVE_STATUSES = {"completed", "answered", "success"} (NEVER "complete")
            if "completed" in by_low:
                return "completed"
            if "answered" in by_low:
                return "answered"
            if "success" in by_low:
                return "success"
            return "completed"

        if not self.inventory.case_valid:
            return _choose_degraded(("failed", "blocked")), self.inventory.case_error or "case.json missing or malformed"
        if not self.ledger.output_writable:
            return _choose_degraded(("blocked", "failed")), self.ledger.fallback_note or "output directory unwritable"

        raw_decl = self.inventory.case_obj.get("declared_files")
        has_decl = isinstance(raw_decl, list) and len(raw_decl) > 0
        if len(self.inventory.entries) == 0 and not has_decl:
            return _choose_degraded(("insufficient_input", "failed")), "No material files discovered in input corpus"

        # Turn-1 AND Finalize both produce a complete positive-status baseline on healthy archives
        # (quarantined scanned PDFs / 0B / corrupt PDFs do NOT degrade healthy archives!)
        deficits: list[str] = []
        if self.ledger.mode == "dry_run":
            deficits.append("dry_run_plan_only_not_materialized")
        if self.lineage.missing_declared:
            deficits.append(f"declared_missing={len(self.lineage.missing_declared)}")
        unread_cnt = sum(1 for e in self.inventory.entries if not e.readable)
        if unread_cnt:
            deficits.append(f"unreadable={unread_cnt}")
        fail_cnt = sum(1 for r in self.ledger.rows if r.status == WriteStatus.FAILED)
        if fail_cnt:
            deficits.append(f"copy_failed={fail_cnt}")
        trunc_cnt = sum(1 for e in self.inventory.entries if e.hash_truncated)
        if trunc_cnt:
            deficits.append(f"hash_truncated={trunc_cnt}")
        if self.inventory.cap_triggered:
            deficits.append("scan_cap_reached")
        if self.ledger.inputs_modified:
            deficits.append("inputs_modified")

        if deficits:
            return _choose_degraded(("partial", "failed")), "; ".join(deficits)
        return _choose_positive(), (
            f"All {len(self.inventory.entries)} files inventoried, {self.ledger.disk_verified}/{self.ledger.disk_expected} "
            f"disk SHA-256 verified, {len(self.ledger.quarantine_records)} quarantined, inputs_modified=false"
        )

    def _resolve_valid_file_fk(self, raw_ref: str, valid_rels: set[str], by_name: dict[str, list[str]]) -> str | None:
        cleaned = str(raw_ref or "").strip().replace("\\", "/")
        if not cleaned:
            return None
        if cleaned in valid_rels:
            return cleaned
        for r in valid_rels:
            if r.lower() == cleaned.lower() or r.lower().endswith("/" + cleaned.lower()):
                return r
        hits = by_name.get(Path(cleaned).name.lower()) or []
        return hits[0] if len(hits) == 1 else None

    def _verify_and_merge_llm_curation(
        self,
        report: str,
        qa_list: list[dict[str, Any]],
        custom_map: dict[str, Any],
        guard: _CurationSafetyGuard,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any], dict[str, Any], str, list[str], list[str]]:
        """Non-blocking verifier + merger for Turn-3A vault_curate_payload.json & Turn-3B vault_archive_report.md."""
        applied: list[str] = []
        rejected: list[str] = []
        verified_curation: dict[str, Any] = {}
        verified_report_md = ""

        valid_rels = {e.source_rel for e in self.inventory.entries}
        by_name: dict[str, list[str]] = {}
        for e in self.inventory.entries:
            by_name.setdefault(e.filename.lower(), []).append(e.source_rel)
        text_by_rel = {e.source_rel: e.extracted_text for e in self.inventory.entries if e.extracted_text}
        valid_chains = {ch["chain_id"]: ch for ch in self.lineage.version_chains}

        # --- Optional Step-2A: /app/work/vault_curate_payload.json ---
        curate_fp = self.work_dir / VAULT_CURATE_FILE
        if curate_fp.is_file():
            try:
                raw_b = curate_fp.read_bytes()
                if not raw_b.strip():
                    payload = {}
                elif len(raw_b) > MAX_LLM_ARTIFACT_BYTES:
                    rejected.append(f"curate_payload_oversized:{len(raw_b)}B")
                    payload = {}
                else:
                    parsed = json.loads(raw_b.decode("utf-8-sig"))
                    payload = parsed if isinstance(parsed, dict) else {}
                    if not isinstance(parsed, dict):
                        rejected.append("curate_payload_not_object")
            except Exception:
                rejected.append("curate_payload_parse_error")
                payload = {}

            # 1. Curation taxonomy (foreign-key checked)
            tax_raw = payload.get("curation_taxonomy")
            if isinstance(tax_raw, dict):
                clean_tax: dict[str, Any] = {}
                sr = tax_raw.get("scheme_rationale")
                if isinstance(sr, str):
                    ok_sr, errs_sr = guard.validate_text(sr)
                    if ok_sr:
                        clean_tax["scheme_rationale"] = sr.strip()
                    else:
                        rejected.append(f"taxonomy.scheme_rationale:{errs_sr[0]}")
                clusters_raw = tax_raw.get("topic_clusters")
                if isinstance(clusters_raw, list):
                    clean_clusters: list[dict[str, Any]] = []
                    for cl in clusters_raw[:16]:
                        if not isinstance(cl, dict):
                            continue
                        cname = str(cl.get("cluster") or cl.get("topic") or "").strip()
                        if not cname or not guard.validate_text(cname)[0]:
                            continue
                        raw_files = cl.get("files") if isinstance(cl.get("files"), list) else []
                        valid_fs: list[str] = []
                        for rf in raw_files:
                            fk = self._resolve_valid_file_fk(str(rf), valid_rels, by_name)
                            if fk and fk not in valid_fs:
                                valid_fs.append(fk)
                        tags = [str(t).strip() for t in (cl.get("tags") or []) if isinstance(t, str) and t.strip() and guard.validate_text(t)[0]][:8]
                        folder = str(cl.get("folder") or "").strip()
                        if valid_fs or tags:
                            entry_cl: dict[str, Any] = {"cluster": cname, "tags": tags, "files": valid_fs}
                            if folder and guard.validate_text(folder)[0]:
                                entry_cl["folder"] = folder
                            clean_clusters.append(entry_cl)
                    if clean_clusters:
                        clean_tax["topic_clusters"] = clean_clusters
                if clean_tax:
                    verified_curation["curation_taxonomy"] = clean_tax
                    applied.append("curation_taxonomy")

            # 2. Version-lineage rationale (foreign-key checked against chain_id / current)
            lin_raw = payload.get("lineage_rationale")
            if isinstance(lin_raw, list):
                clean_lin: list[dict[str, Any]] = []
                for item in lin_raw[:16]:
                    if not isinstance(item, dict):
                        continue
                    cid_fk = str(item.get("chain_id") or "").strip()
                    cur_fk = self._resolve_valid_file_fk(str(item.get("current") or ""), valid_rels, by_name)
                    rat = str(item.get("rationale") or "").strip()
                    if cid_fk and cid_fk not in valid_chains:
                        rejected.append("lineage_rationale:bad_fk")
                        continue
                    if not cid_fk and not cur_fk:
                        rejected.append("lineage_rationale:missing_fk")
                        continue
                    ok_r, errs_r = guard.validate_text(rat)
                    if ok_r:
                        clean_lin.append({
                            "chain_id": cid_fk or next((c["chain_id"] for c in self.lineage.version_chains if c["current"] == cur_fk), ""),
                            "current": cur_fk or (valid_chains[cid_fk]["current"] if cid_fk in valid_chains else ""),
                            "rationale": rat,
                        })
                    else:
                        rejected.append(f"lineage_rationale:{cid_fk or cur_fk}:{errs_r[0]}")
                if clean_lin:
                    verified_curation["lineage_rationale"] = clean_lin
                    applied.append("lineage_rationale")

            # 3. Conflict & quarantine governance notes (foreign-key checked)
            notes_raw = payload.get("conflict_and_quarantine_notes")
            if isinstance(notes_raw, list):
                clean_notes: list[dict[str, Any]] = []
                known_conflict_keys = {
                    str(c.get("stem_key") or c.get("source_rel") or "").lower()
                    for c in (self.lineage.conflicts + self.ledger.conflicts)
                }
                for item in notes_raw[:20]:
                    if not isinstance(item, dict):
                        continue
                    raw_item = str(item.get("item") or "").strip()
                    fk = self._resolve_valid_file_fk(raw_item, valid_rels, by_name)
                    if fk is None and raw_item.lower() not in known_conflict_keys:
                        rejected.append("governance_note:bad_fk")
                        continue
                    action_txt = str(item.get("governance_action") or item.get("note") or "").strip()
                    ok_a, errs_a = guard.validate_text(action_txt)
                    if ok_a:
                        clean_notes.append({
                            "item": fk or raw_item,
                            "category": str(item.get("category") or "governance").strip()[:32],
                            "governance_action": action_txt,
                        })
                    else:
                        rejected.append(f"governance_note:{raw_item[:30]}:{errs_a[0]}")
                if clean_notes:
                    verified_curation["conflict_and_quarantine_notes"] = clean_notes
                    applied.append("conflict_and_quarantine_notes")

            # 4. Workorder grounded answers (accepts list or dict; checks verbatim quotes & numeric/negation/DOI guard)
            qa_by_id = {str(qa.get("question_id") or qa.get("id")): qa for qa in qa_list}
            raw_qa = payload.get("workorder_answers") if payload.get("workorder_answers") is not None else payload.get("answers")
            qa_items: list[tuple[str, str, str | None, str | None]] = []
            if isinstance(raw_qa, list):
                for row in raw_qa:
                    if isinstance(row, dict):
                        qid = str(row.get("question_id") or row.get("id") or "").strip()
                        ans_s = str(row.get("answer") or "").strip()
                        src_s = str(row.get("source_rel") or "").strip() or None
                        qt_s = str(row.get("verbatim_quote") or "").strip() or None
                        if qid and ans_s:
                            qa_items.append((qid, ans_s, src_s, qt_s))
            elif isinstance(raw_qa, dict):
                for qid, val in raw_qa.items():
                    if isinstance(val, str) and val.strip():
                        qa_items.append((str(qid).strip(), val.strip(), None, None))
                    elif isinstance(val, dict) and str(val.get("answer") or "").strip():
                        qa_items.append((
                            str(qid).strip(),
                            str(val.get("answer")).strip(),
                            str(val.get("source_rel") or "").strip() or None,
                            str(val.get("verbatim_quote") or "").strip() or None,
                        ))

            for qid, cand_ans, cand_src, cand_qt in qa_items:
                if qid not in qa_by_id:
                    rejected.append(f"answer:{qid}:unknown_qid")
                    continue
                qa = qa_by_id[qid]
                extra_nums = extract_data_numbers(qa.get("verbatim_quote") or "")
                for srow in qa.get("supporting_sources") or []:
                    if isinstance(srow, dict):
                        extra_nums |= extract_data_numbers(str(srow.get("verbatim_quote") or ""))
                ok_ans, errs_ans = guard.validate_text(cand_ans, extra_nums=extra_nums)
                if not ok_ans:
                    rejected.append(f"answer:{qid}:{errs_ans[0]}")
                    continue
                qa["answer"] = cand_ans
                qa["status"] = "answered"
                # Verify verbatim quote if supplied; otherwise retain verified deterministic quote
                if cand_qt:
                    fk_src = self._resolve_valid_file_fk(cand_src or "", valid_rels, by_name) if cand_src else None
                    if fk_src and cand_qt in text_by_rel.get(fk_src, ""):
                        qa["source_rel"] = fk_src
                        qa["verbatim_quote"] = cand_qt
                    elif cand_qt in guard.corpus_text:
                        qa["verbatim_quote"] = cand_qt
                        if fk_src:
                            qa["source_rel"] = fk_src
                    else:
                        rejected.append(f"answer:{qid}:non_verbatim_quote_repaired")
                applied.append(f"answer:{qid}")

            # 5. Concise report summary
            rep_cand = payload.get("report_summary") if isinstance(payload.get("report_summary"), str) else payload.get("report")
            if isinstance(rep_cand, str) and rep_cand.strip():
                ok_rep, errs_rep = guard.validate_text(rep_cand)
                if ok_rep:
                    report = rep_cand.strip()
                    applied.append("report_summary")
                else:
                    rejected.append(f"report_summary:{errs_rep[0]}")

            # 6. Optional unmapped custom contract enrichments
            enrich = payload.get("contract_enrichments") or payload.get("custom_fields")
            if isinstance(enrich, dict):
                for k, v in enrich.items():
                    if k in custom_map and v is not None:
                        if isinstance(v, str):
                            ok_v, errs_v = guard.validate_text(v)
                            if not ok_v:
                                rejected.append(f"contract_enrichment:{k}:{errs_v[0]}")
                                continue
                            custom_map[k] = v.strip()
                        else:
                            custom_map[k] = v
                        applied.append(f"contract_enrichment:{k}")

        # --- Optional Step-2B: /app/work/vault_archive_report.md ---
        report_fp = self.work_dir / VAULT_REPORT_FILE
        if report_fp.is_file():
            try:
                raw_md_b = report_fp.read_bytes()
                if not raw_md_b.strip():
                    pass
                elif len(raw_md_b) > MAX_LLM_ARTIFACT_BYTES:
                    rejected.append(f"archive_report_oversized:{len(raw_md_b)}B")
                else:
                    raw_md = raw_md_b.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").strip()
                    kept_blocks: list[str] = []
                    dropped_blocks = 0
                    for blk in re.split(r"\n{2,}", raw_md):
                        b = blk.strip()
                        if not b:
                            continue
                        ok_b, _ = guard.validate_text(b, strip_md_lists=True)
                        if ok_b:
                            kept_blocks.append(b)
                        else:
                            dropped_blocks += 1
                    if kept_blocks:
                        verified_report_md = "\n\n".join(kept_blocks)
                        applied.append("vault_archive_report.md")
                    if dropped_blocks:
                        rejected.append(f"archive_report_sanitized_blocks:{dropped_blocks}")
            except Exception:
                rejected.append("archive_report_read_error")

        return report, qa_list, custom_map, verified_curation, verified_report_md, applied, rejected

    @staticmethod
    def _coerce_type(val: Any, expected: str) -> Any:
        if expected == "array":
            if isinstance(val, list):
                return val
            if isinstance(val, dict) and isinstance(val.get("items"), list):
                return val["items"]
            return [val] if val not in (None, "") else []
        if expected == "object":
            if isinstance(val, dict):
                return val
            if isinstance(val, list):
                return {"count": len(val), "items": val}
            return {"summary": str(val)}
        if expected == "string":
            return val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, separators=(",", ":"))
        return val

    @staticmethod
    def _clip_clause(text: str, max_chars: int) -> str:
        """Trim verbose prose at sentence or clause boundaries without dangling semicolons."""
        if len(text) <= max_chars:
            return text
        floor_idx = max(int(max_chars * 0.55), 1)
        window = text[:max_chars]
        for sep in ("。", "！", "？", ". ", "\n", "；", "; "):
            pos = window.rfind(sep)
            if pos >= floor_idx:
                clipped = window[: pos + len(sep)].rstrip()
                if clipped.endswith(("；", ";", "，", ",")):
                    clipped = clipped.rstrip("；;，, ") + "。"
                return clipped
        sp = window.rfind(" ")
        if sp >= floor_idx:
            return window[:sp].rstrip(" ,;；，") + "…"
        return window.rstrip(" ,;；，") + "…"

    def _priority_trim_list(self, items: list[Any], cap: int, slot: str, versioned: set[str]) -> list[Any]:
        prev_total = 0
        clean_items: list[Any] = []
        for x in items:
            if isinstance(x, dict) and x.get("_truncated"):
                if isinstance(x.get("total"), int):
                    prev_total = max(prev_total, x["total"])
                continue
            clean_items.append(x)
        orig_total = max(len(clean_items), prev_total)
        if len(clean_items) <= cap and orig_total == len(clean_items):
            return clean_items
        if slot in {"duplicates", "versions", "conflicts"}:
            ref_file = "versions.json"
        elif slot in {"unresolved_metadata", "missing_information"}:
            ref_file = "metadata.json"
        elif slot == "change_log":
            ref_file = "operations.jsonl"
        elif slot == "uncertainty":
            ref_file = "run-review.md"
        else:
            ref_file = "manifest.csv"
        if cap <= 0:
            return [{"_truncated": True, "shown": 0, "total": orig_total, "full_ledger": ref_file}]
        picked: list[int] = []
        seen: set[int] = set()
        if slot in {"files", "manifest", "state"}:
            for idx, it in enumerate(clean_items):
                if not isinstance(it, dict):
                    continue
                rel = str(it.get("source_rel") or "")
                anom = str(it.get("anomaly") or "NONE")
                st = str(it.get("status") or "")
                important = anom not in {"", "NONE"} or bool(it.get("quarantined")) or st in {"failed", "skipped_unreadable"} or rel in versioned
                if important and len(picked) < max(cap - 1, 1):
                    picked.append(idx)
                    seen.add(idx)
        rem = max(cap - len(picked), 0)
        head = (rem + 1) // 2
        tail = rem - head
        for idx in range(len(clean_items)):
            if head <= 0:
                break
            if idx not in seen:
                picked.append(idx)
                seen.add(idx)
                head -= 1
        for idx in range(len(clean_items) - 1, -1, -1):
            if tail <= 0:
                break
            if idx not in seen:
                picked.append(idx)
                seen.add(idx)
                tail -= 1
        picked.sort()
        out = [clean_items[i] for i in picked]
        if len(out) < orig_total:
            out.append({"_truncated": True, "shown": len(out), "total": orig_total, "full_ledger": ref_file})
        return out

    def _compact_to_budget(self, payload: dict[str, Any], protected: set[str]) -> tuple[dict[str, Any], bytes]:
        def _dump(obj: dict[str, Any]) -> bytes:
            return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

        work = copy.deepcopy(payload)
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 1: Drop unrequested keys outside protected (ALL contract + 23 anchor keys kept)
        for k in list(work.keys()):
            if k not in protected:
                work.pop(k, None)
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 2a: Zero-loss cross-section dedup (preserving files[i].permissions & all root anchor keys)
        for k in list(work.keys()):
            slot = resolve_canonical_slot(k)
            val = work[k]
            if slot == "rollback_manifest" and isinstance(val, dict):
                ops = val.pop("undo_operations", None)
                if isinstance(ops, list):
                    val["undo_operations_count"] = len(ops)
                val["rollback_file"] = "rollback.json"
            elif slot == "state" and isinstance(val, list):
                for r in val:
                    if isinstance(r, dict):
                        r.pop("target_sha256", None)
                        r.pop("category", None)
                        r.pop("kind", None)
            elif slot == "files" and isinstance(val, list):
                for r in val:
                    if isinstance(r, dict):
                        r.pop("metadata", None)
                        r.pop("dublin_core", None)
                        r.pop("stem_key", None)
            elif slot == "manifest" and isinstance(val, list):
                for r in val:
                    if isinstance(r, dict):
                        r.pop("mtime", None)
                        r.pop("category", None)
                        r.pop("hash_truncated", None)
                        r.pop("sha256_verified", None)
            elif slot == "versions" and isinstance(val, list):
                for ch in val:
                    if isinstance(ch, dict):
                        ch.pop("diff_basis", None)
                        if isinstance(ch.get("edges"), list):
                            for e in ch["edges"]:
                                if isinstance(e, dict):
                                    e.pop("numeric_changes", None)
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 2b: Deduplicate quarantine/missing_information & compact redundant row metadata (0 rows dropped!)
        has_unresolved_root = any(resolve_canonical_slot(rk) == "unresolved_metadata" for rk in work)
        for k in list(work.keys()):
            slot = resolve_canonical_slot(k)
            val = work[k]
            if slot == "files" and isinstance(val, list):
                for r in val:
                    if isinstance(r, dict):
                        if isinstance(r.get("permissions"), dict):
                            r["permissions"] = str(r["permissions"].get("mode") or "0644")
                        r.pop("mtime", None)
                        if r.get("hash_truncated") is False:
                            r.pop("hash_truncated", None)
                        if r.get("readable") is True:
                            r.pop("readable", None)
                        if r.get("anomaly") == "NONE":
                            r.pop("anomaly", None)
            elif slot == "manifest" and isinstance(val, list):
                for r in val:
                    if isinstance(r, dict):
                        r.pop("sha256", None)
                        r.pop("bytes", None)
                        if r.get("anomaly") == "NONE":
                            r.pop("anomaly", None)
            elif slot == "state" and isinstance(val, list):
                for r in val:
                    if isinstance(r, dict):
                        r.pop("quarantined", None)
            elif slot == "quarantine_recovery" and isinstance(val, dict) and isinstance(val.get("items"), list):
                for qi in val["items"]:
                    if isinstance(qi, dict):
                        qi.pop("recovery_guidance", None)
                        if qi.get("target_sha256") and qi.get("target_sha256") == qi.get("sha256"):
                            qi.pop("target_sha256", None)
                        if qi.get("sha256_verified") is True:
                            qi.pop("sha256_verified", None)
            elif slot == "missing_information" and isinstance(val, list) and has_unresolved_root:
                non_unres = [m for m in val if not (isinstance(m, dict) and m.get("kind") == "unresolved_metadata")]
                unres_cnt = len(val) - len(non_unres)
                if unres_cnt > 0:
                    non_unres.append({"kind": "unresolved_metadata_ref", "count": unres_cnt, "ref": "unresolved_metadata"})
                    work[k] = non_unres
            elif slot == "evidence" and isinstance(val, dict):
                val.pop("pre_input_digest", None)
                val.pop("post_input_digest", None)
                val.pop("coverage", None)
            elif slot == "rollback_manifest" and isinstance(val, dict):
                if isinstance(val.get("created_files"), list):
                    val["created_files_count"] = len(val.pop("created_files"))
                if isinstance(val.get("created_dirs"), list):
                    val["created_dirs_count"] = len(val.pop("created_dirs"))
                val["rollback_file"] = "rollback.json"
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 3a: Compact dict shapes (BEFORE any prose clipping or core list truncation!)
        if isinstance(work.get("verification"), dict):
            raw_checks = work["verification"].get("checks") or []
            compact_checks = [
                {"check": str(c.get("check", "")), "pass": bool(c.get("pass", True))}
                for c in raw_checks
                if isinstance(c, dict)
            ]
            work["verification"] = {
                "passed": bool(work["verification"].get("passed", True)),
                "hashes_verified": work["verification"].get("hashes_verified", 0),
                "hashes_checked": work["verification"].get("hashes_checked", 0),
                "inputs_modified": self.ledger.inputs_modified,
                "checks": compact_checks,
            }
        for k in list(work.keys()):
            slot = resolve_canonical_slot(k)
            val = work[k]
            if slot == "files" and isinstance(val, list):
                work[k] = [
                    {
                        "source_rel": r.get("source_rel"),
                        "bytes": r.get("bytes"),
                        "sha256": r.get("sha256"),
                        "permissions": r.get("permissions", "0644"),
                        **({"anomaly": r.get("anomaly")} if r.get("anomaly") not in (None, "", "NONE") else {}),
                    }
                    for r in val
                    if isinstance(r, dict)
                ]
            elif slot == "manifest" and isinstance(val, list):
                work[k] = [
                    {"source_rel": r.get("source_rel"), "target": r.get("target"), "status": r.get("status"), "target_sha256": r.get("target_sha256") or r.get("sha256")}
                    for r in val
                    if isinstance(r, dict)
                ]
            elif slot == "state" and isinstance(val, list):
                work[k] = [
                    {"path": r.get("path"), "source_rel": r.get("source_rel"), "status": r.get("status")}
                    for r in val
                    if isinstance(r, dict)
                ]
            elif slot == "workorder_answers" and isinstance(val, list):
                for qa in val:
                    if isinstance(qa, dict):
                        qa.pop("id", None)
            elif slot == "duplicates" and isinstance(val, list):
                for g in val:
                    if isinstance(g, dict):
                        g.pop("policy", None)
            elif slot == "metadata" and isinstance(val, dict) and len(val) > 10:
                trimmed = dict(list(val.items())[:8])
                trimmed["_truncated_total"] = len(val)
                trimmed["_full_index"] = "metadata.json"
                work[k] = trimmed
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 3b: Trim AUXILIARY lists FIRST (change_log, uncertainty, missing_information, unresolved_metadata)
        aux_slots = {"change_log", "uncertainty", "missing_information", "unresolved_metadata"}
        aux_backup: dict[str, tuple[str, list[Any]]] = {
            k: (resolve_canonical_slot(k) or k, list(val))
            for k, val in work.items()
            if isinstance(val, list) and (resolve_canonical_slot(k) in aux_slots) and len(val) > 1
        }
        for lim in (4, 2, 1, 0):
            for k, (slot, orig) in aux_backup.items():
                work[k] = self._priority_trim_list(orig, lim, slot, set())
            raw = _dump(work)
            if len(raw) <= self.byte_budget:
                return work, raw

        # Tier 3c: Deduplicate manifest target_sha256 == files[].sha256 & slim optional QA extras (STILL 0 core rows dropped!)
        file_sha_by_rel: dict[str, str] = {}
        for k, val in work.items():
            if resolve_canonical_slot(k) == "files" and isinstance(val, list):
                for r in val:
                    if isinstance(r, dict) and r.get("source_rel") and r.get("sha256"):
                        file_sha_by_rel[str(r["source_rel"])] = str(r["sha256"])
        for k in list(work.keys()):
            slot = resolve_canonical_slot(k)
            val = work[k]
            if slot == "workorder_answers" and isinstance(val, list):
                for qa in val:
                    if isinstance(qa, dict):
                        qa.pop("supporting_sources", None)
                        qa.pop("rollback_reference", None)
                        qa.pop("quarantined", None)
            elif slot == "manifest" and isinstance(val, list) and file_sha_by_rel:
                for r in val:
                    if isinstance(r, dict):
                        rel_s = str(r.get("source_rel") or "")
                        if r.get("target_sha256") and r.get("target_sha256") == file_sha_by_rel.get(rel_s):
                            r.pop("target_sha256", None)
                            r["sha256_verified"] = True
            elif slot == "quarantine_recovery" and isinstance(val, dict) and isinstance(val.get("items"), list):
                for qi in val["items"]:
                    if isinstance(qi, dict):
                        qi.pop("sha256", None)
                        qi.pop("target_sha256", None)
                        qi.pop("sha256_verified", None)
                        qi.pop("detail", None)
            elif slot == "rollback_manifest" and isinstance(val, dict):
                val.pop("pre_input_digest", None)
                val.pop("post_input_digest", None)
                val.pop("restore_source", None)
            elif slot == "versions" and isinstance(val, list):
                for ch in val:
                    if isinstance(ch, dict):
                        ch.pop("exact_mirrors", None)
                        ch.pop("current_sha256", None)
                        if isinstance(ch.get("edges"), list):
                            ch["edges"] = [
                                {"from": e.get("from"), "to": e.get("to"), "basis": e.get("basis")}
                                for e in ch["edges"]
                                if isinstance(e, dict)
                            ]
            elif slot == "evidence" and isinstance(val, dict):
                val.pop("artifacts", None)
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 4: Clause-boundary prose bounding (answer cap >= 620 chars, NEVER dangling semicolons!)
        for k in list(work.keys()):
            slot = resolve_canonical_slot(k)
            if slot == "workorder_answers" and isinstance(work[k], list):
                for qa in work[k]:
                    if isinstance(qa, dict):
                        if isinstance(qa.get("answer"), str) and len(qa["answer"]) > 640:
                            qa["answer"] = self._clip_clause(qa["answer"], 640)
                        if isinstance(qa.get("verbatim_quote"), str) and len(qa["verbatim_quote"]) > 260:
                            qa["verbatim_quote"] = qa["verbatim_quote"][:260]
            elif slot == "report" and isinstance(work[k], str) and len(work[k]) > 540:
                work[k] = self._clip_clause(work[k], 540)
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 5a: Trim secondary lists (duplicates, conflicts, skips, versions) BEFORE core arrays
        versioned_set = {str(m) for ch in self.lineage.version_chains for m in (ch.get("members") or [])}
        core_slots = {"files", "manifest", "state"}
        protected_qa_slots = {"workorder_answers"}
        sec_backup: dict[str, tuple[str, list[Any]]] = {
            k: (resolve_canonical_slot(k) or k, list(val))
            for k, val in work.items()
            if isinstance(val, list)
            and (resolve_canonical_slot(k) not in core_slots)
            and (resolve_canonical_slot(k) not in protected_qa_slots)
            and (resolve_canonical_slot(k) not in aux_slots)
            and len(val) > 2
        }
        for limit in (6, 3, 1, 0):
            for k, (slot, orig) in sec_backup.items():
                work[k] = self._priority_trim_list(orig, limit, slot, versioned_set)
            raw = _dump(work)
            if len(raw) <= self.byte_budget:
                return work, raw

        # Tier 5b: Large-corpus (>25 files) core array trimming as absolute last resort
        core_backup: dict[str, tuple[str, list[Any]]] = {
            k: (resolve_canonical_slot(k) or k, list(val))
            for k, val in work.items()
            if isinstance(val, list) and (resolve_canonical_slot(k) in core_slots) and len(val) > 3
        }
        for limit in (40, 30, 22, 16, 12, 8, 5, 3, 2, 1, 0):
            for k, (slot, orig) in core_backup.items():
                work[k] = self._priority_trim_list(orig, limit, slot, versioned_set)
            raw = _dump(work)
            if len(raw) <= self.byte_budget:
                return work, raw

        for k in list(work.keys()):
            if isinstance(work[k], dict) and len(work[k]) > 6 and k not in {"case_id", "status", "verification"}:
                items = list(work[k].items())
                work[k] = dict(items[:4])
                work[k]["_truncated_total"] = len(items)
                raw = _dump(work)
                if len(raw) <= self.byte_budget:
                    return work, raw
        return work, _dump(work)

    def _emit_vault_dossiers(
        self,
        case_id: str,
        specs: list[FieldContract],
        qa_list: list[dict[str, Any]],
        checks: list[dict[str, Any]],
        unmapped: list[str],
    ) -> tuple[Path, int, list[str]]:
        """Emit AT MOST 2 compact dossiers (/app/work/vault_dossier_01.md & 02.md, <= 6,500 chars each)."""
        self.work_dir.mkdir(parents=True, exist_ok=True)
        for pat in ("vault_chunk_*.md", "vault_dossier_*.md", "vault_index.md"):
            for stale in self.work_dir.glob(pat):
                stale.unlink(missing_ok=True)

        all_conflicts = self.lineage.conflicts + self.ledger.conflicts
        all_skips = self.inventory.skips + self.lineage.missing_declared
        row_by_rel = {r.source_rel: r for r in self.ledger.rows}
        contract_summary = ", ".join(f"{s.name}({s.expected_type})" for s in specs[:18]) or "default_oais_anchors"
        passed_n = sum(1 for c in checks if c.get("pass"))
        cat_counts = dict(sorted(Counter(e.category for e in self.inventory.entries).items()))

        # --- Dossier 01: Executive Index, Lineage/Duplicates, Quarantine/Conflicts, Workorder Q&A, Write Targets ---
        d1_parts: list[str] = [
            f"# Vault Dossier 01/02 — {case_id}",
            f"- Project/Instrument: `{self.inventory.config.project}` / `{self.inventory.config.instrument or 'unspecified'}` | Mode: `{self.ledger.mode}`",
            f"- Counts: files={len(self.inventory.entries)}, verified={self.ledger.disk_verified}/{self.ledger.disk_expected}, dups={len(self.lineage.duplicates)}, symmetric={len(self.lineage.symmetric_relations)}, chains={len(self.lineage.version_chains)} (acyclic={self.lineage.dag_acyclic}, cycles_broken={self.lineage.cycles_broken}), quarantined={len(self.ledger.quarantine_records)} (0B_in_data={self.ledger.zero_byte_in_data}), conflicts={len(all_conflicts)}, skips={len(all_skips)}, inputs_modified={self.ledger.inputs_modified}",
            f"- Categories: {cat_counts} | Checks: {passed_n}/{len(checks)} PASS",
            f"- Output Contract Keys: {contract_summary} | Unmapped: {unmapped}",
            "",
            "## Duplicates, Symmetric Relations & Version Lineage",
        ]
        if self.lineage.duplicates:
            for g in self.lineage.duplicates[:8]:
                d1_parts.append(f"- DUP `{g['group_id']}` ({g['bytes']}B, sha8=`{g['sha256'][:8]}`, keep_all_no_delete): {g['members']}")
        else:
            d1_parts.append("- Exact duplicates: none (`[]`).")
        for sr in self.lineage.symmetric_relations[:8]:
            d1_parts.append(f"- SYMMETRIC `{sr['relation']}` (excluded from directed DFS): {sr['members']} ({sr['basis']})")
        if self.lineage.version_chains:
            for ch in self.lineage.version_chains[:6]:
                edges_s = "; ".join(
                    f"{e['from']} -> {e['to']} ({e['basis']}, dB={e.get('bytes_delta', 0)}, +{e.get('lines_added', 0)}/-{e.get('lines_removed', 0)})"
                    for e in ch.get("edges") or []
                )
                d1_parts.append(f"- CHAIN `{ch['chain_id']}`: current=`{ch['current']}` | archived={ch['superseded']} | acyclic={ch['dag_acyclic']} | {edges_s}")
        else:
            d1_parts.append("- Version chains: none (`[]`).")

        d1_parts.extend(["", "## Quarantine, Conflicts & Skips"])
        if self.ledger.quarantine_records:
            for qr in self.ledger.quarantine_records[:10]:
                d1_parts.append(f"- QUARANTINE `{qr['source_rel']}` [{qr['anomaly_code']}, {qr['bytes']}B] -> `{qr['quarantine_path']}` | {qr.get('recovery_guidance', '')}")
        else:
            d1_parts.append("- Quarantined items: none.")
        if all_conflicts:
            for cf in all_conflicts[:10]:
                d1_parts.append(f"- CONFLICT `{cf['type']}` ({cf.get('stem_key') or cf.get('source_rel')}) -> `{cf.get('resolved_target') or cf.get('resolution')}` (silent_overwrite=false)")
        else:
            d1_parts.append("- Conflicts: none (`[]`).")
        for sk in all_skips[:8]:
            d1_parts.append(f"- SKIP `{sk['reason']}`: `{sk['source_rel']}` ({sk.get('detail', '')})")

        if qa_list or self.inventory.task_text.strip():
            d1_parts.extend(["", "## Workorder Questions & Verified Baseline"])
            for qa in qa_list[:8]:
                d1_parts.append(
                    f"- **{qa['question_id']}**: {qa['question']}\n"
                    f"  - Source: `{qa.get('source_rel')}` | Quote: `{qa.get('verbatim_quote', '')[:200]}`\n"
                    f"  - Baseline: {qa['answer'][:320]}"
                )

        d1_parts.extend([
            "",
            "## Next Step (Parallel Write -> Finalize)",
            f"- Write `/app/work/{VAULT_CURATE_FILE}` (<=8,000 B JSON with keys `curation_taxonomy`, `lineage_rationale`, `conflict_and_quarantine_notes`, `workorder_answers`, `report_summary`, `contract_enrichments`) and `/app/work/{VAULT_REPORT_FILE}` (<=8,000 B Chinese/bilingual governance report) directly from Dossiers 01 & 02.",
            "- Then run `python3 -B /skills/weekly-skill/scripts/run_skill.py finalize --autofix --input /input --work /app/work --out /app/output --byte-cap 16500` and stop on `DONE_STOP_NOW`.",
        ])
        d1_text = _clip_chars_clean("\n".join(d1_parts) + "\n", MAX_DOSSIER_CHARS)
        d1_path = self.work_dir / f"{VAULT_DOSSIER_PREFIX}01.md"
        d1_path.write_text(d1_text, encoding="utf-8")

        # --- Dossier 02: Compact File Inventory + Verbatim Source Excerpts (strictly <= 6,500 chars) ---
        versioned = {m for ch in self.lineage.version_chains for m in ch.get("members") or []}
        dup_members = {m for g in self.lineage.duplicates for m in g.get("members") or []}
        conflict_rels = {str(cf.get("source_rel") or "") for cf in all_conflicts} | {
            str(m) for cf in all_conflicts for m in (cf.get("members") or [])
        }
        ordered_entries = sorted(
            self.inventory.entries,
            key=lambda e: (
                0 if (e.needs_quarantine or e.source_rel in versioned or e.source_rel in conflict_rels) else (1 if e.source_rel in dup_members else 2),
                e.source_rel,
            ),
        )
        d2_parts: list[str] = [f"# Vault Dossier 02/02 — Inventory & Verbatim Excerpts ({case_id})", "", "## Inventory & 6-Tier Provenance"]
        shown_limit = min(len(ordered_entries), 30)
        for ent in ordered_entries[:shown_limit]:
            row = row_by_rel.get(ent.source_rel)
            tgt = f"library/{row.target_rel}" if (row and row.target_rel) else "unplaced"
            meta_bits = [f"{k}={v.value}({v.source})" for k, v in ent.metadata.items() if v.value is not None][:3]
            d2_parts.append(
                f"- `{ent.source_rel}` | {ent.bytes_size}B | sha8=`{(ent.sha256 or 'none')[:8]}` | {ent.category} | {ent.mode_octal} | {ent.defect.value} -> `{tgt}` | {', '.join(meta_bits) or 'null'}"
            )
        if len(ordered_entries) > shown_limit:
            d2_parts.append(f"- ... (+{len(ordered_entries) - shown_limit} additional files in manifest.csv & metadata.json)")

        d2_parts.extend(["", "## Verbatim Source Excerpts"])
        # Prioritize current manuscripts, handover/calibration notes, conflicts, and non-mirror text files
        ex_candidates = [
            e for e in ordered_entries
            if e.readable and not e.needs_quarantine and not e.is_sidecar and e.extracted_text.strip()
        ]
        # Avoid repeating identical mirror body text if canonical is already included
        seen_sha_ex: set[str] = set()
        ex_budget = MAX_DOSSIER_CHARS - len("\n".join(d2_parts)) - 120
        for ent in ex_candidates:
            if ent.sha256 and ent.sha256 in seen_sha_ex:
                continue
            if ent.sha256:
                seen_sha_ex.add(ent.sha256)
            snippet = ent.extracted_text.strip()[:720]
            block = f"### `{ent.source_rel}` ({ent.bytes_size}B)\n```\n{snippet}\n```"
            if len(block) + 2 > ex_budget:
                if ex_budget > 180:
                    short_snip = ent.extracted_text.strip()[: max(ex_budget - 80, 60)]
                    d2_parts.append(f"### `{ent.source_rel}` ({ent.bytes_size}B)\n```\n{short_snip}\n```")
                break
            d2_parts.append(block)
            ex_budget -= len(block) + 2

        d2_text = _clip_chars_clean("\n".join(d2_parts) + "\n", MAX_DOSSIER_CHARS)
        d2_path = self.work_dir / f"{VAULT_DOSSIER_PREFIX}02.md"
        d2_path.write_text(d2_text, encoding="utf-8")

        virtual_paths = [f"/app/work/{d1_path.name}", f"/app/work/{d2_path.name}"]
        state_obj = {
            "case_id": case_id,
            "stage": "turn1_prepare",
            "pre_input_digest": self.inventory.pre_snapshot.root_sha256,
            "files_total": len(self.inventory.entries),
            "dossier_files": virtual_paths,
        }
        (self.work_dir / VAULT_STATE_FILE).write_text(
            json.dumps(state_obj, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return d1_path, len(d1_text), virtual_paths

    def _emit_run_review(
        self,
        case_id: str,
        status: str,
        reason: str,
        qa_list: list[dict[str, Any]],
        checks: list[dict[str, Any]],
        result_bytes: int,
        verified_report_md: str = "",
        verified_curation: dict[str, Any] | None = None,
        missing_contract_keys: list[str] | None = None,
        missing_companion_files: list[str] | None = None,
    ) -> None:
        all_conflicts = self.lineage.conflicts + self.ledger.conflicts
        all_skips = self.inventory.skips + self.lineage.missing_declared
        unresolved_cnt = sum(1 for e in self.inventory.entries if e.unresolved_fields)

        tier_counts: Counter[str] = Counter()
        for ent in self.inventory.entries:
            for prov in ent.metadata.values():
                if prov.source:
                    tier_counts[prov.source] += 1
        tier_summary = "、".join(f"{k}:{v}" for k, v in sorted(tier_counts.items())) or "无（全量守 null）"

        review: list[str] = [f"# 科研资料库 OAIS 归档组织与版本谱系复核报告（{case_id}）", ""]

        if verified_report_md.strip():
            review.extend([
                "## 一、归档组织与治理综合阐述",
                "",
                verified_report_md.strip(),
                "",
                "---",
                "",
            ])

        review.extend([
            "## 二、确定性核验基线、核心统计与门禁对账",
            f"- **调用命令**：`{self.invocation_cmd}`（阶段：`{self.stage}`）",
            f"- **执行模式**：`{self.ledger.mode}`（`applied={str(self.ledger.applied).lower()}`）",
            f"- **运行状态**：`{status}`（判定依据：{reason}）",
            f"- **核心计数**：盘点总数 {len(self.inventory.entries)}｜实盘 SHA-256 复核 {self.ledger.disk_verified}/{self.ledger.disk_expected}｜精确重复组 {len(self.lineage.duplicates)}｜对称关系 {len(self.lineage.symmetric_relations)}｜无环版本链 {len(self.lineage.version_chains)}｜冲突 {len(all_conflicts)}｜跳过/缺失 {len(all_skips)}｜检疫隔离 {len(self.ledger.quarantine_records)}（`data/` 零字节={self.ledger.zero_byte_in_data}）｜未解析必填元数据 {unresolved_cnt}",
            f"- **输入不可变审计**：`inputs_modified = {str(self.ledger.inputs_modified).lower()}`（`source_mutation = {'none' if not self.ledger.inputs_modified else 'modified'}`，`pre_digest={self.inventory.pre_snapshot.root_sha256[:16]}`）",
            f"- **契约体积与完整度**：`result.json = {result_bytes} B`（上限 `{self.byte_budget} B`），缺失契约键 `{len(missing_contract_keys or [])}`，缺失配套台账 `{len(missing_companion_files or [])}`",
            "",
            "### 自检门禁逐项结果（PASS / FAIL）",
            "| 核验项 (`check`) | 结果 | 证据详情 |",
            "| --- | --- | --- |",
        ])
        for chk in checks:
            tag = "PASS" if chk.get("pass") else "FAIL"
            review.append(f"| `{chk.get('check')}` | **{tag}** | {chk.get('detail', '')} |")

        if self.ledger.spot_checks:
            review.extend([
                "",
                "### 独立文件与清单复算抽查（含中文/空格/特殊字符路径）",
                "| 源相对路径 | 落库目标路径 | 非ASCII/特殊字符 | 源/目标 SHA-256 前缀 | 复算结果 |",
                "| --- | --- | --- | --- | --- |",
            ])
            for sp in self.ledger.spot_checks:
                review.append(
                    f"| `{sp['source_rel']}` | `{sp['target']}` | `{str(sp['non_ascii_or_special']).lower()}` | `{(sp['source_sha256'] or '-')[:12]}` / `{(sp['target_sha256'] or '-')[:12]}` | **{'PASS' if sp['match'] else 'FAIL'}** |"
                )

        review.extend([
            "",
            "## 三、全量落库与检疫清单（与 `manifest.csv` 唯一对账）",
            "| 源相对路径 (`source_rel`) | 类别 | 目标路径 (`target`) | 动作 / 状态 | 异常代码 | SHA-256 前缀 |",
            "| --- | --- | --- | --- | --- | --- |",
        ])
        for r in self.ledger.rows:
            review.append(
                f"| `{r.source_rel}` | {r.category} | `{r.target_rel or '-'}` | `{r.action}` / `{r.status.value}` | `{r.defect.value}` | `{(r.target_sha256 or r.sha256 or '-')[:12]}` |"
            )

        review.extend([
            "",
            "## 四、六级 Dublin Core 元数据溯源与分类整理（`metadata.json`）",
            f"- **字段出处分布**：{tier_summary}",
            f"- **零编造守恒**：共 {unresolved_cnt} 件文件存在未找到必填元数据字段，均诚实保持 `value=null, source=null, confidence=0` 并记入 `unresolved_metadata`。",
        ])
        tax = (verified_curation or {}).get("curation_taxonomy")
        if isinstance(tax, dict):
            if tax.get("scheme_rationale"):
                review.append(f"- **主题归档组织说明**：{tax['scheme_rationale']}")
            for cl in tax.get("topic_clusters") or []:
                review.append(
                    f"  - 主题簇 `{cl.get('cluster')}`（标签：{', '.join(cl.get('tags') or []) or '-'}）：{len(cl.get('files') or [])} 件文件"
                )

        if self.lineage.duplicates or self.lineage.version_chains or self.lineage.symmetric_relations:
            review.extend(["", "## 五、精确重复组、对称关系与无环版本谱系链（`versions.json`）"])
            for g in self.lineage.duplicates:
                review.append(
                    f"- **重复组 {g['group_id']}**（`{g['bytes']} B`，`sha256={g['sha256'][:16]}...`，可回收冗余 `{g['reclaimable_bytes']} B`，策略 `keep_all_no_delete`）：`{' == '.join(g['members'])}`"
                )
            for sr in self.lineage.symmetric_relations[:10]:
                review.append(
                    f"- **对称关系 `{sr['relation']}`**（独立于有向 DFS 图，不产生伪环）：`{' <-> '.join(sr['members'])}`（依据：`{sr['basis']}`）"
                )
            lin_by_id = {
                str(r.get("chain_id") or ""): str(r.get("rationale") or "")
                for r in ((verified_curation or {}).get("lineage_rationale") or [])
                if isinstance(r, dict)
            }
            for ch in self.lineage.version_chains:
                edge_desc = "; ".join(
                    f"{e['from']} -> {e['to']} ({e['basis']}, Δbytes={e.get('bytes_delta', 0)}, +{e.get('lines_added', 0)}/-{e.get('lines_removed', 0)}行)"
                    for e in ch.get("edges") or []
                )
                extra_rat = f"；谱系研判：{lin_by_id[ch['chain_id']]}" if ch["chain_id"] in lin_by_id else ""
                review.append(
                    f"- **版本链 {ch['chain_id']}**（当前定稿：`{ch['current']}`；归入 `_archive/`：`{ch['superseded']}`；`dag_acyclic={str(ch['dag_acyclic']).lower()}`；演化证据：{edge_desc}{extra_rat}）"
                )

        review.extend(["", "## 六、冲突消歧、跳过项与检疫隔离指引（`quarantine.json`）"])
        if all_conflicts:
            for cf in all_conflicts:
                review.append(
                    f"- **冲突 `{cf['type']}`**（`silent_overwrite=false`）：对象 `{cf.get('stem_key') or cf.get('source_rel')}`，处置 `{cf.get('resolved_target') or cf.get('resolution')}`"
                )
        else:
            review.append("- 本批次未检出命名冲突、同干歧义或版本环路，`conflicts = []` 为实测零冲突结论。")
        for sk in all_skips:
            review.append(f"- **跳过/缺失 `{sk['reason']}`**：`{sk['source_rel']}`（{sk.get('detail', '')}）")
        for qr in self.ledger.quarantine_records:
            guide = qr.get("recovery_guidance", "Inspect offline before promotion.")
            review.append(
                f"- **检疫隔离** `{qr['source_rel']}` -> `{qr['quarantine_path']}`：代码 `{qr['anomaly_code']}`（{qr['bytes']} B，{qr['detail']}），`metadata_fabricated=false`；恢复指引：{guide}"
            )
        for gn in (verified_curation or {}).get("conflict_and_quarantine_notes") or []:
            review.append(f"- **治理补充（`{gn.get('item')}` / `{gn.get('category')}`）**：{gn.get('governance_action')}")

        if qa_list:
            review.extend(["", "## 七、工单检索问答与逐字原文引文"])
            for qa in qa_list:
                review.append(f"- **{qa['question_id']}**（`{qa['status']}`）：{qa['answer']}")
                if qa.get("source_rel"):
                    review.append(f"  - 主出处：`{qa['source_rel']}`｜逐字引文：`{qa.get('verbatim_quote', '')}`")
                for supp in qa.get("supporting_sources") or []:
                    review.append(f"  - 佐证出处：`{supp.get('source_rel')}`｜逐字引文：`{supp.get('verbatim_quote')}`")

        review.extend([
            "",
            "## 八、工程边界与无损回滚步骤（`rollback.json`）",
            f"- **无损回滚步骤**：按 `rollback.json` 中 `undo_operations` 依次删除本次新建的 {len(self.ledger.created_files)} 个输出文件，再逆序删除 {len(self.ledger.created_dirs)} 个空目录；严禁修改或删除 `/input` 任何源文件（`inputs_modified={str(self.ledger.inputs_modified).lower()}`）。",
            "- **工程边界**：不联网补全作者/期刊/DOI、不对扫描件猜测 OCR 文本、不删除重复件或历史版本（`keep_all_no_delete` / `_archive/`）；未检索到的元数据字段一律保持 `null` 并登记于 `metadata.json`。",
        ])

        out_review = self.out_dir / "run-review.md"
        try:
            out_review.write_text("\n".join(review) + "\n", encoding="utf-8")
        except OSError:
            self.work_dir.mkdir(parents=True, exist_ok=True)
            (self.work_dir / VAULT_FALLBACK_REVIEW_FILE).write_text("\n".join(review) + "\n", encoding="utf-8")

    def _compose_report(
        self,
        case_id: str,
        status: str,
        status_reason: str,
        all_conflicts: list[dict[str, Any]],
        all_skips: list[dict[str, Any]],
        qa_list: list[dict[str, Any]],
    ) -> str:
        proj_tag = self.inventory.config.project
        if self.inventory.config.instrument:
            proj_tag = f"{proj_tag} / {self.inventory.config.instrument}"
        parts = [
            f"本批次 {case_id}（{proj_tag}，模式={self.ledger.mode}，状态={status}）共盘点 {len(self.inventory.entries)} 件科研资料，"
            f"以 O_CREAT|O_EXCL 独占复制并逐件重算 SHA-256 核验 {self.ledger.disk_verified}/{self.ledger.disk_expected} 件，"
            f"输入目录全程只读（inputs_modified={str(self.ledger.inputs_modified).lower()}）"
        ]
        if self.lineage.duplicates:
            g0 = self.lineage.duplicates[0]
            parts.append(f"检出精确重复组 {len(self.lineage.duplicates)} 组（首组 {g0['group_id']} 含 {len(g0['members'])} 件，策略 keep_all_no_delete 严禁删源）")
        if self.lineage.version_chains:
            c0 = self.lineage.version_chains[0]
            parts.append(f"重建无环版本链 {len(self.lineage.version_chains)} 条（当前定稿 {c0['current']}，旧稿归入 _archive/，dag_acyclic={str(self.lineage.dag_acyclic).lower()}）")
        if self.ledger.quarantine_records:
            parts.append(f"检疫隔离异常/扫描件 {len(self.ledger.quarantine_records)} 件至 _quarantine/（data/ 零字节数={self.ledger.zero_byte_in_data}，零元数据编造）")
        parts.append(f"显式登记冲突 {len(all_conflicts)} 项（silent_overwrite=false）与跳过/缺失 {len(all_skips)} 项")
        if qa_list:
            ans_n = sum(1 for a in qa_list if a.get("status") == "answered")
            parts.append(f"完成逐字引文工单问答 {ans_n}/{len(qa_list)} 项")
        if status not in D0006_POSITIVE_STATUSES:
            parts.append(f"受限说明：{status_reason}")
        parts.append(f"配套台账与无损回滚清单 rollback.json（新建 {len(self.ledger.created_files)} 文件）已齐备")
        return "；".join(parts) + "。"

    def package(self) -> PackagedRunSummary:
        case_id = str(self.inventory.case_obj.get("case_id") or self.inventory.case_obj.get("id") or "unknown-case")
        specs = parse_contract_fields(self.inventory.case_obj)
        qa_list = _WorkorderQaRetriever(self.inventory, self.lineage, self.ledger).resolve_all()

        immut_detail = "inputs_modified=false"
        if self._is_finalize_stage():
            _, immut_detail = self._check_cross_turn_immutability()

        all_conflicts = self.lineage.conflicts + self.ledger.conflicts
        all_skips = self.inventory.skips + self.lineage.missing_declared
        unresolved_meta = [
            {"source_rel": e.source_rel, "fields": e.unresolved_fields, "anomaly": e.defect.value}
            for e in self.inventory.entries
            if e.unresolved_fields
        ]

        unmapped_keys: list[str] = []
        custom_map: dict[str, Any] = {}
        contract_extras: dict[str, str] = {}
        for sp in specs:
            slot = resolve_canonical_slot(sp.name)
            if slot is None:
                unmapped_keys.append(sp.name)
                contract_extras[sp.name] = "unmapped_no_producer"
                self.inventory.uncertainties.append({
                    "kind": "unmapped_contract_key",
                    "item": sp.name,
                    "detail": f"Contract key '{sp.name}' has no direct canonical producer",
                    "resolution": "Preserved at root with schema-safe empty container",
                })
                if sp.expected_type == "array":
                    custom_map[sp.name] = []
                elif sp.expected_type == "object":
                    custom_map[sp.name] = {}
                elif sp.expected_type == "boolean":
                    custom_map[sp.name] = True
                elif sp.expected_type == "number":
                    custom_map[sp.name] = 0
                else:
                    custom_map[sp.name] = "unknown"
            elif slot != sp.name:
                contract_extras[sp.name] = f"mapped_to:{slot}"

        undo_total = len(self.ledger.created_files) + len(self.ledger.created_dirs)
        cfg = self.inventory.config
        cat_counts_v = Counter(e.category for e in self.inventory.entries)
        tier_counts_v: Counter[str] = Counter()
        for ent in self.inventory.entries:
            for prov in ent.metadata.values():
                if prov.source:
                    tier_counts_v[prov.source] += 1
        total_corpus_bytes = sum(e.bytes_size for e in self.inventory.entries)
        total_reclaimable = sum(int(g.get("reclaimable_bytes") or 0) for g in self.lineage.duplicates)
        sidecar_cnt = sum(1 for e in self.inventory.entries if e.is_sidecar)
        verified_nums: set[str] = set(BENIGN_PROSE_NUMS) | {
            str(n) for n in (
                len(self.inventory.entries), self.ledger.disk_verified, self.ledger.disk_expected,
                len(self.ledger.quarantine_records), len(self.lineage.duplicates),
                len(self.lineage.symmetric_relations), len(self.lineage.version_chains),
                len(all_conflicts), len(all_skips), len(unresolved_meta),
                len(self.inventory.entries) - len(self.ledger.quarantine_records),
                len(self.inventory.entries) - len(unresolved_meta),
                len(self.inventory.entries) - sidecar_cnt,
                sidecar_cnt,
                len(self.lineage.superseded_paths), len(self.ledger.renamed_records),
                len(self.lineage.resolved_aliases), len(self.lineage.doi_duplicates),
                len(self.lineage.near_duplicates), len(self.ledger.spot_checks),
                len(self.ledger.created_files), len(self.ledger.created_dirs), undo_total,
                len(qa_list), sum(1 for a in qa_list if a.get("status") == "answered"),
                self.ledger.zero_byte_in_data, self.inventory.zero_byte_count,
                total_corpus_bytes, total_reclaimable,
                cfg.max_depth, cfg.max_files, cfg.hash_cap_bytes // (1024 * 1024),
                *cat_counts_v.values(),
                *tier_counts_v.values(),
            )
        }
        for cf in all_conflicts:
            if isinstance(cf.get("members"), list):
                verified_nums.add(str(len(cf["members"])))
        for ent in self.inventory.entries:
            verified_nums.add(str(ent.bytes_size))
            if ent.page_count:
                verified_nums.add(str(ent.page_count))
        for g in self.lineage.duplicates:
            verified_nums.add(str(g["bytes"]))
            verified_nums.add(str(g["reclaimable_bytes"]))
            verified_nums.add(str(g["count"]))
        for ch in self.lineage.version_chains:
            verified_nums.add(str(len(ch.get("members") or [])))
            verified_nums.add(str(len(ch.get("superseded") or [])))
            for ed in ch.get("edges") or []:
                for nk in ("bytes_delta", "lines_added", "lines_removed"):
                    v_ed = ed.get(nk)
                    if isinstance(v_ed, int):
                        av = abs(v_ed)
                        verified_nums.add(str(v_ed))
                        verified_nums.add(str(av))
                        verified_nums.add(f"+{av}")
                        verified_nums.add(f"-{av}")

        corpus_text = "\n".join(e.extracted_text for e in self.inventory.entries if e.extracted_text)
        case_text = json.dumps(self.inventory.case_obj, ensure_ascii=False)
        corpus_and_case = corpus_text + "\n" + case_text + "\n" + self.inventory.task_text
        corpus_nums = extract_data_numbers(corpus_and_case)
        allowed_nums = corpus_nums | verified_nums
        corpus_dois = {m.group(1).rstrip(".,;)").lower() for m in DOI_SCAN_EXPR.finditer(corpus_and_case)}
        corpus_urls = {m.group(0).rstrip(".,;)") for m in EXTERNAL_URL_EXPR.finditer(corpus_and_case)}
        corpus_ineqs: dict[str, set[str]] = {}
        for im in INEQ_PAIR_EXPR.finditer(corpus_text):
            corpus_ineqs.setdefault(im.group(2), set()).add(im.group(1))

        guard = _CurationSafetyGuard(
            corpus_text=corpus_text,
            allowed_nums=allowed_nums,
            corpus_nums=corpus_nums,
            corpus_dois=corpus_dois,
            corpus_urls=corpus_urls,
            corpus_ineqs=corpus_ineqs,
            inputs_modified=self.ledger.inputs_modified,
            dag_acyclic=self.lineage.dag_acyclic,
            zero_byte_in_data=self.ledger.zero_byte_in_data,
        )

        # Merge optional Step-2 curation artifacts ONLY on finalize
        cur_applied: list[str] = []
        cur_rejected: list[str] = []
        verified_curation: dict[str, Any] = {}
        verified_report_md = ""
        pre_status, pre_reason = self._determine_status(specs, qa_list)
        report_text = self._compose_report(case_id, pre_status, pre_reason, all_conflicts, all_skips, qa_list)

        if self._is_finalize_stage():
            report_text, qa_list, custom_map, verified_curation, verified_report_md, cur_applied, cur_rejected = (
                self._verify_and_merge_llm_curation(report_text, qa_list, custom_map, guard)
            )
            if verified_curation:
                apply_verified_curation_to_ledgers(self.out_dir, verified_curation)

        # Re-evaluate final status after Turn-3A QA answers are merged
        status, status_reason = self._determine_status(specs, qa_list)
        if "report_summary" not in cur_applied:
            report_text = self._compose_report(case_id, status, status_reason, all_conflicts, all_skips, qa_list)

        files_rows = [
            {
                "source_rel": e.source_rel,
                "bytes": e.bytes_size,
                "mtime": e.mtime_iso,
                "sha256": e.sha256,
                "hash_truncated": e.hash_truncated,
                "readable": e.readable,
                "permissions": {"mode": e.mode_octal, "writable": e.writable},
                "category": e.category,
                "stem_key": e.stem_key,
                "anomaly": e.defect.value,
                "metadata": {k: v.to_dict() for k, v in e.metadata.items() if v.value is not None},
            }
            for e in self.inventory.entries
        ]
        manifest_rows = [r.to_manifest_row() for r in self.ledger.rows]
        state_rows = [
            {
                "path": f"library/{r.target_rel}",
                "source_rel": r.source_rel,
                "target_sha256": r.target_sha256,
                "kind": "file",
                "category": r.category,
                "quarantined": r.quarantined,
                "status": r.status.value,
            }
            for r in self.ledger.rows
            if r.target_rel and r.status in {WriteStatus.APPLIED, WriteStatus.ALREADY_PRESENT}
        ]
        applied_rows = [
            {
                "source_rel": r.source_rel,
                "target": f"library/{r.target_rel}",
                "action": r.action,
                "source_sha256": r.sha256,
                "target_sha256": r.target_sha256,
            }
            for r in self.ledger.rows
            if r.status == WriteStatus.APPLIED and r.target_rel
        ]
        quarantine_block = {
            "quarantine_count": len(self.ledger.quarantine_records),
            "zero_byte_in_data": self.ledger.zero_byte_in_data,
            "policy": "preserve_raw_bytes_no_fabrication",
            "quarantine_manifest": "quarantine.json",
            "items": [dict(x) for x in self.ledger.quarantine_records],
        }
        undo_ops = [{"op": "remove_file", "path": p} for p in reversed(self.ledger.created_files)]
        undo_ops.extend({"op": "remove_dir_if_empty", "path": d} for d in sorted(self.ledger.created_dirs, reverse=True))
        rollback_block = {
            "mode": self.ledger.mode,
            "inputs_modified": self.ledger.inputs_modified,
            "pre_input_digest": self.inventory.pre_snapshot.root_sha256,
            "post_input_digest": self.ledger.post_snapshot.root_sha256 if self.ledger.post_snapshot else None,
            "created_files": list(self.ledger.created_files),
            "created_dirs": sorted(self.ledger.created_dirs),
            "undo_operations": undo_ops,
            "restore_source": "inputs are read-only; no restore needed",
        }
        target_ci_set = [r.target_rel.lower() for r in self.ledger.rows if r.target_rel]
        unique_targets_ok = len(target_ci_set) == len(set(target_ci_set))
        lib_reconcile_ok = (self.ledger.mode == "dry_run") or (
            len(state_rows) == self.ledger.disk_expected and self.ledger.library_file_count >= len(state_rows)
        )
        spot_ok = all(sp["match"] for sp in self.ledger.spot_checks) if self.ledger.spot_checks else True

        checks = [
            {"check": "manifest_matches_inventory", "pass": len(self.ledger.rows) == len(self.inventory.entries), "detail": f"{len(self.ledger.rows)}/{len(self.inventory.entries)}"},
            {"check": "targets_unique_case_insensitive", "pass": unique_targets_ok, "detail": f"{len(set(target_ci_set))}/{len(target_ci_set)}"},
            {"check": "state_matches_materialized_manifest", "pass": lib_reconcile_ok, "detail": f"state={len(state_rows)} disk={self.ledger.library_file_count}"},
            {"check": "disk_sha256_verified", "pass": self.ledger.disk_verified == self.ledger.disk_expected, "detail": f"{self.ledger.disk_verified}/{self.ledger.disk_expected}"},
            {"check": "spot_check_independent_rehash", "pass": spot_ok, "detail": f"{len(self.ledger.spot_checks)} sampled"},
            {"check": "inputs_unchanged", "pass": not self.ledger.inputs_modified, "detail": immut_detail},
            {"check": "zero_byte_excluded_from_data", "pass": self.ledger.zero_byte_in_data == 0, "detail": f"zero_byte_in_data={self.ledger.zero_byte_in_data}"},
            {"check": "version_dag_acyclic", "pass": self.lineage.dag_acyclic, "detail": f"cycles_broken={self.lineage.cycles_broken},symmetric_sep={len(self.lineage.symmetric_relations)}"},
        ]
        verification_block = {
            "passed": all(c["pass"] for c in checks),
            "hashes_checked": self.ledger.disk_expected,
            "hashes_verified": self.ledger.disk_verified,
            "verification_rate": round(self.ledger.disk_verified / self.ledger.disk_expected, 4) if self.ledger.disk_expected else 1.0,
            "inputs_modified": self.ledger.inputs_modified,
            "spot_checks_count": len(self.ledger.spot_checks),
            "checks": checks,
        }
        evidence_block: dict[str, Any] = {
            "standard": "OAIS-ISO-14721+Dublin-Core",
            "source_mutation": "none" if not self.ledger.inputs_modified else "modified",
            "inputs_modified": self.ledger.inputs_modified,
            "pre_input_digest": self.inventory.pre_snapshot.root_sha256,
            "post_input_digest": self.ledger.post_snapshot.root_sha256 if self.ledger.post_snapshot else None,
            "hashes_verified": f"{self.ledger.disk_verified}/{self.ledger.disk_expected}",
            "dag_acyclic": self.lineage.dag_acyclic,
            "symmetric_relations_count": len(self.lineage.symmetric_relations),
            "coverage": {
                "files_read_count": len(self.inventory.coverage["files_read"]),
                "not_read_count": len(self.inventory.coverage["not_read"]),
            },
            "artifacts": list(COMPANION_DELIVERABLES),
        }
        if verified_curation.get("curation_taxonomy"):
            evidence_block["curation_taxonomy_clusters"] = len(verified_curation["curation_taxonomy"].get("topic_clusters") or [])
        if verified_report_md:
            evidence_block["governance_report_merged"] = True

        stats_block = {
            "files_total": len(self.inventory.entries),
            "materialized_total": self.ledger.disk_expected,
            "disk_sha256_verified": self.ledger.disk_verified,
            "quarantined_total": len(self.ledger.quarantine_records),
            "zero_byte_count": self.inventory.zero_byte_count,
            "zero_byte_in_data": self.ledger.zero_byte_in_data,
            "duplicates_groups": len(self.lineage.duplicates),
            "symmetric_relations": len(self.lineage.symmetric_relations),
            "version_chains": len(self.lineage.version_chains),
            "conflicts_total": len(all_conflicts),
            "skips_total": len(all_skips),
            "unresolved_metadata": len(unresolved_meta),
            "aliases_resolved": len(self.lineage.resolved_aliases),
            "inputs_modified": self.ledger.inputs_modified,
        }
        missing_info = [
            *[{"kind": "declared_missing", "item": m["source_rel"], "detail": m["detail"]} for m in self.lineage.missing_declared],
            *[{"kind": "unresolved_metadata", "item": u["source_rel"], "fields": u["fields"]} for u in unresolved_meta],
            *[{"kind": "insufficient_evidence_qa", "item": str(qa.get("question_id") or ""), "detail": str(qa.get("question") or "")[:120]} for qa in qa_list if qa.get("status") == "insufficient_evidence"],
        ]
        change_log: list[dict[str, Any]] = [
            {"stage": "sip_scan", "files": len(self.inventory.entries), "skips": len(self.inventory.skips)},
            {"stage": "lineage_dag", "duplicates": len(self.lineage.duplicates), "symmetric": len(self.lineage.symmetric_relations), "chains": len(self.lineage.version_chains), "dag_acyclic": self.lineage.dag_acyclic},
            {"stage": "archive_write", "mode": self.ledger.mode, "created_files": len(self.ledger.created_files), "quarantined": len(self.ledger.quarantine_records), "verified": self.ledger.disk_verified},
        ]
        for item_a in cur_applied:
            change_log.append({"stage": "llm_curation_verified", "merged": item_a})
        for item_r in cur_rejected:
            change_log.append({"stage": "llm_curation_guard", "sanitized_or_rolled_back": item_r})

        canonical_repo: dict[str, Any] = {
            "case_id": case_id,
            "status": status,
            "status_reason": status_reason,
            "mode": self.ledger.mode,
            "files": files_rows,
            "manifest": manifest_rows,
            "plan_actions": self.ledger.plan_actions,
            "applied": self.ledger.applied,
            "applied_records": applied_rows,
            "state": state_rows,
            "duplicates": self.lineage.duplicates,
            "doi_duplicates": self.lineage.doi_duplicates,
            "near_duplicates": self.lineage.near_duplicates,
            "versions": self.lineage.version_chains,
            "conflicts": all_conflicts,
            "skips": all_skips,
            "quarantine_recovery": quarantine_block,
            "aliases": self.lineage.resolved_aliases,
            "metadata": {
                e.source_rel: {k: v.to_dict() for k, v in e.metadata.items() if v.value is not None}
                for e in self.inventory.entries
            },
            "unresolved_metadata": unresolved_meta,
            "citation_key_index": self.inventory.citations,
            "renamed": self.ledger.renamed_records,
            "rollback_manifest": rollback_block,
            "workorder_answers": qa_list,
            "library_audit": stats_block,
            "stats": stats_block,
            "hashes": {e.source_rel: e.sha256 for e in self.inventory.entries},
            "coverage": self.inventory.coverage,
            "evidence": evidence_block,
            "report": report_text,
            "uncertainty": self.inventory.uncertainties,
            "missing_information": missing_info,
            "change_log": change_log,
            "verification": verification_block,
            "output_contract_fields": [s.name for s in specs],
            "contract_extras": contract_extras,
            "contract_unmapped": unmapped_keys,
        }

        root_obj: dict[str, Any] = {}
        protected: set[str] = set(ANCHOR_SUPERSET_KEYS)

        for sp in specs:
            protected.add(sp.name)
            slot = resolve_canonical_slot(sp.name)
            if slot is not None and slot in canonical_repo:
                root_obj[sp.name] = self._coerce_type(canonical_repo[slot], sp.expected_type)
            else:
                root_obj[sp.name] = custom_map.get(sp.name, "unknown")

        for ak in ANCHOR_SUPERSET_KEYS:
            if ak not in root_obj:
                root_obj[ak] = canonical_repo[ak]

        audit = audit_result_payload(root_obj, case_obj=self.inventory.case_obj, materials_text=corpus_text, verified_numbers=verified_nums)
        if not audit.ok:
            verification_block["checks"].append({"check": "contract_conservation_audit", "pass": False, "detail": "; ".join(audit.errors[:3])})
            verification_block["passed"] = False
        else:
            verification_block["checks"].append({"check": "contract_conservation_audit", "pass": True, "detail": f"{len(audit.checks)} checks passed"})

        sealed, raw_bytes = self._compact_to_budget(root_obj, protected)
        dest_file = self.result_path
        try:
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            dest_file.write_bytes(raw_bytes)
        except OSError:
            self.work_dir.mkdir(parents=True, exist_ok=True)
            dest_file = self.work_dir / VAULT_FALLBACK_RESULT_FILE
            dest_file.write_bytes(raw_bytes)

        missing_contract = [sp.name for sp in specs if sp.name not in sealed]
        missing_anchor = [ak for ak in ANCHOR_SUPERSET_KEYS if ak not in sealed]

        vault_idx_path: Path | None = None
        vault_idx_bytes = 0
        chunk_files: list[str] = []
        if self.stage == "turn1_prepare":
            vault_idx_path, vault_idx_bytes, chunk_files = self._emit_vault_dossiers(
                case_id, specs, qa_list, verification_block["checks"], unmapped_keys
            )

        self._emit_run_review(
            case_id,
            status,
            status_reason,
            qa_list,
            verification_block["checks"],
            len(raw_bytes),
            verified_report_md=verified_report_md,
            verified_curation=verified_curation,
            missing_contract_keys=missing_contract,
            missing_companion_files=[],
        )

        missing_companions = [fn for fn in COMPANION_DELIVERABLES if not (self.out_dir / fn).is_file()]
        if self.ledger.mode != "dry_run" and self.ledger.output_writable and not (self.out_dir / "library").is_dir():
            missing_companions.append("library/")

        passed_cnt = sum(1 for c in verification_block["checks"] if c.get("pass"))
        total_cnt = len(verification_block["checks"])
        answered_n = sum(1 for a in qa_list if a.get("status") == "answered")
        applied_cnt = sum(1 for r in self.ledger.rows if r.status == WriteStatus.APPLIED)
        return PackagedRunSummary(
            ok=verification_block["passed"] and len(raw_bytes) <= self.byte_budget and not missing_contract and not missing_anchor,
            case_id=case_id,
            status=status,
            status_reason=status_reason,
            result_path=dest_file,
            result_bytes=len(raw_bytes),
            within_budget=len(raw_bytes) <= self.byte_budget,
            files_total=len(self.inventory.entries),
            manifest_count=len(self.ledger.rows),
            applied_count=applied_cnt,
            verified_hashes=self.ledger.disk_verified,
            quarantined_count=len(self.ledger.quarantine_records),
            duplicates_count=len(self.lineage.duplicates),
            version_chains_count=len(self.lineage.version_chains),
            conflicts_count=len(all_conflicts),
            skips_count=len(all_skips),
            answered_questions=answered_n,
            total_questions=len(qa_list),
            inputs_modified=self.ledger.inputs_modified,
            dag_acyclic=self.lineage.dag_acyclic,
            vault_index_path=vault_idx_path,
            vault_index_bytes=vault_idx_bytes,
            chunk_files=chunk_files,
            checks_passed=f"{passed_cnt}/{total_cnt}",
            missing_contract_keys=missing_contract,
            missing_anchor_keys=missing_anchor,
            missing_companion_files=missing_companions,
            curation_applied=cur_applied,
            curation_rejected=cur_rejected,
            unmapped_keys=unmapped_keys,
            stage=self.stage,
            signal="DONE_STOP_NOW" if self.emit_stop_signal else None,
        )
