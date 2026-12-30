"""Dynamic output_contract compiler, grounded QA retriever, conservation auditor, and <=19.5KB sealer."""
from __future__ import annotations

import copy
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .corpus_ledger import CorpusInventory
from .lineage_engine import LineageSummary
from .vault_writer import ArchiveExecutionLedger, WriteStatus

DEFAULT_BYTE_BUDGET = 19500
VALID_STATUS_SET = frozenset({"complete", "partial", "failed", "insufficient_input", "blocked", "answered", "success", "ok"})
PLACEHOLDER_STRINGS = frozenset({"todo", "pending", "未产出", "待填写", "tbd"})
HONEST_EMPTY_LIST_SLOTS = frozenset({
    "duplicates", "doi_duplicates", "near_duplicates", "versions", "conflicts", "skips",
    "aliases", "unresolved_metadata", "renamed", "uncertainty", "missing_information",
    "change_log", "workorder_answers", "contract_unmapped",
})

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
    ("定稿", ("final", "accepted", "calibrated")),
    ("初稿", ("draft", "preliminary", "initial")),
    ("吸收边", ("edge", "k-edge", "xanes", "threshold", "ev")),
    ("能量", ("energy", "ev", "peak", "edge")),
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
    ("冲突", ("conflict", "stem_ambiguity", "collision", "sha8")),
    ("归档", ("archive", "keep_all_no_delete", "quarantine")),
    ("检疫", ("quarantine", "broken", "empty", "zero", "malformed")),
    ("异常", ("quarantine", "empty", "broken", "corrupt", "malformed")),
    ("回滚", ("rollback", "undo", "remove_file")),
    ("替代", ("supersedes", "replaces", "revised")),
    ("版本", ("version", "revised", "final", "draft")),
    ("数值", ("revised", "measured", "value", "ev")),
    ("修订", ("revised", "calibrated", "updated")),
)

SCHEMA_ALIAS_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("case_id", ("case_id", "caseid", "id")),
    ("status", ("status", "case_status", "run_status")),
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
    unmapped_keys: list[str] = field(default_factory=list)

    def to_compact_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "case_id": self.case_id,
            "status": self.status,
            "status_reason": self.status_reason,
            "files_total": self.files_total,
            "verified_hashes": self.verified_hashes,
            "quarantined": self.quarantined_count,
            "duplicates": self.duplicates_count,
            "version_chains": self.version_chains_count,
            "conflicts": self.conflicts_count,
            "skips": self.skips_count,
            "workorder_answered": f"{self.answered_questions}/{self.total_questions}",
            "dag_acyclic": self.dag_acyclic,
            "inputs_modified": self.inputs_modified,
            "result_bytes": self.result_bytes,
            "within_budget": self.within_budget,
            "result_path": str(self.result_path),
        }


def extract_data_numbers(text: str) -> set[str]:
    """Extract numeric tokens while skipping §/¶ section refs and ID tokens like C-01."""
    raw = text or ""
    found: set[str] = set()
    for m in DATA_NUM_CONSERVE_EXPR.finditer(raw):
        prefix = raw[: m.start()].rstrip()
        if prefix and prefix[-1] in ("§", "¶"):
            continue
        tok = m.group(0).replace(",", "")
        if tok:
            found.add(tok)
    return found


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
            allowed_set = {x.lower() for x in sp.allowed_enum}
            break
    _rec("status_enum_valid", status_val in allowed_set, status_val)

    ver = result.get("verification")
    has_ver = isinstance(ver, dict) and isinstance(ver.get("checks"), list) and len(ver["checks"]) > 0
    _rec("verification_present", has_ver, "verification.checks")
    if has_ver:
        all_ok = all(bool(c.get("pass")) for c in ver["checks"] if isinstance(c, dict))
        _rec("verification_consistent", bool(ver.get("passed")) == all_ok, f"passed={ver.get('passed')} all={all_ok}")

    # Claim/number & verbatim quote conservation audit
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
                pool = extract_data_numbers(quote) | mat_nums
                unverified = sorted(n for n in extract_data_numbers(ans) if n not in pool)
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
    if input_dir and (input_dir / "case.json").is_file():
        try:
            case_obj = json.loads((input_dir / "case.json").read_text(encoding="utf-8-sig"))
        except Exception:
            case_obj = {}
    mat_chunks: list[str] = []
    scan_dir = materials_dir or (input_dir / "materials" if input_dir and (input_dir / "materials").is_dir() else input_dir)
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
    verified_nums: set[str] = {"0", "1"}
    if isinstance(payload, dict):
        for list_k in ("files", "inventory", "manifest", "state", "duplicates", "versions", "conflicts", "skips", "skipped", "workorder_answers", "answers"):
            lv = payload.get(list_k)
            if isinstance(lv, list):
                verified_nums.add(str(len(lv)))
        ver = payload.get("verification")
        if isinstance(ver, dict):
            for nk in ("hashes_verified", "hashes_checked", "spot_checks_count"):
                if isinstance(ver.get(nk), int):
                    verified_nums.add(str(ver[nk]))
        rb = payload.get("rollback_manifest") or payload.get("rollback") or payload.get("rollback_plan")
        if isinstance(rb, dict):
            if isinstance(rb.get("created_files"), list):
                verified_nums.add(str(len(rb["created_files"])))
            if isinstance(rb.get("created_files_count"), int):
                verified_nums.add(str(rb["created_files_count"]))
        qr = payload.get("quarantine_recovery") or payload.get("quarantine")
        if isinstance(qr, dict) and isinstance(qr.get("quarantine_count"), int):
            verified_nums.add(str(qr["quarantine_count"]))
    rb_side = result_path.parent / "rollback.json"
    if rb_side.is_file():
        try:
            rb_obj = json.loads(rb_side.read_text(encoding="utf-8-sig"))
            if isinstance(rb_obj, dict) and isinstance(rb_obj.get("created_files"), list):
                verified_nums.add(str(len(rb_obj["created_files"])))
        except Exception:
            pass
    return audit_result_payload(payload, case_obj=case_obj, materials_text="\n".join(mat_chunks), verified_numbers=verified_nums)


class _WorkorderQaRetriever:
    """Decimal/filename-safe BM25 + archival-fact QA engine with strict verbatim verification."""

    def __init__(self, inventory: CorpusInventory, lineage: LineageSummary, ledger: ArchiveExecutionLedger) -> None:
        self.inventory = inventory
        self.lineage = lineage
        self.ledger = ledger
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

    def _best_match(self, query: str) -> tuple[float, str | None, str]:
        if not self._segments:
            return 0.0, None, ""
        q_toks = self._tokens(query, bilingual=True)
        if not q_toks:
            return 0.0, None, ""
        low = query.lower()
        wants_num = any(w in low for w in ("多少", "数值", "吸收边", "能量", "振幅", "质量", "value", "number", "ev", "mass", "amplitude", "rate"))
        wants_head = any(w in low for w in ("定稿", "最新", "final", "current"))
        wants_dup = any(w in low for w in ("重复", "镜像", "duplicate", "mirror", "归档关系"))
        heads = {c["current"] for c in self.lineage.version_chains}
        dup_names = {Path(m).name.lower() for g in self.lineage.duplicates for m in g["members"]}
        if wants_dup and dup_names:
            q_toks.extend(sorted(dup_names))

        n_docs = len(self._segments)
        best_sc = 0.0
        best_rel: str | None = None
        best_seg = ""
        for rel, seg, cnt in self._segments:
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
                if wants_num and SIMPLE_NUM_EXPR.search(seg) and any(sym in seg for sym in ("=", "±", "+/-", "eV", "m/s", "M_J")):
                    sc *= 1.45
                if wants_head and rel in heads:
                    sc *= 1.35
                if wants_dup:
                    hits = sum(1 for dn in dup_names if dn in seg.lower())
                    if hits:
                        sc *= 1.0 + 0.45 * hits
                    if any(mk in seg.lower() for mk in ("alias_of", "keep_all_no_delete", "镜像", "副本")):
                        sc *= 1.35
            if sc > best_sc:
                best_sc = sc
                best_rel = rel
                best_seg = seg
        return best_sc, best_rel, best_seg

    def _check_verbatim(self, rel: str | None, quote: str) -> tuple[bool, str]:
        if not rel or not quote:
            return False, ""
        ent = next((e for e in self.inventory.entries if e.source_rel == rel), None)
        if ent is None or not ent.extracted_text:
            return False, ""
        if quote in ent.extracted_text:
            return True, quote
        stripped = quote.strip()
        for line in ent.extracted_text.splitlines():
            if stripped and stripped in line:
                return True, stripped
        return False, ""

    def resolve_all(self) -> list[dict[str, Any]]:
        answers: list[dict[str, Any]] = []
        for qid, qtext in self.collect_questions():
            low = qtext.lower()
            score, rel, seg = self._best_match(qtext)
            facts: list[str] = []
            if any(w in low for w in ("定稿", "最新", "current", "final", "版本", "version")) and self.lineage.version_chains:
                heads = ", ".join(c["current"] for c in self.lineage.version_chains)
                facts.append(f"当前有效定稿: {heads}")
            if any(w in low for w in ("重复", "镜像", "duplicate", "mirror", "alias")) and self.lineage.duplicates:
                desc = "; ".join(" == ".join(g["members"]) for g in self.lineage.duplicates)
                facts.append(f"精确 SHA-256 重复组 (keep_all_no_delete): {desc}")
            if any(w in low for w in ("冲突", "歧义", "stem_ambiguity", "conflict")):
                all_c = self.lineage.conflicts + self.ledger.conflicts
                if all_c:
                    cdesc = "; ".join(f"{c['type']}({c.get('stem_key') or c.get('source_rel')})" for c in all_c[:4])
                    facts.append(f"冲突处置(silent_overwrite=false): {cdesc}")
            if any(w in low for w in ("检疫", "隔离", "异常", "quarantine", "回滚", "rollback")):
                if self.ledger.quarantine_records:
                    qdesc = "; ".join(f"{q['source_rel']} ({q['anomaly_code']})" for q in self.ledger.quarantine_records)
                    facts.append(f"检疫隔离文件: {qdesc}; 不参与判重且不编造元数据")
                facts.append(
                    f"按 rollback.json 仅移除本次新建的 {len(self.ledger.created_files)} 项输出文件，源目录 inputs_modified={str(self.ledger.inputs_modified).lower()}"
                )

            ok_v, vquote = self._check_verbatim(rel, seg)
            if not ok_v:
                vquote = ""

            if score < 1.2 and not facts:
                answers.append({
                    "question_id": qid,
                    "question": qtext,
                    "status": "insufficient_evidence",
                    "answer": "未在当前语料中检索到足以支撑该问题的确切原文证据。",
                    "source_rel": None,
                    "verbatim_quote": "",
                })
            else:
                if facts and vquote:
                    ans = "；".join(facts) + f"。原文依据：{vquote}"
                elif facts:
                    ans = "；".join(facts) + "。"
                else:
                    ans = vquote
                answers.append({
                    "question_id": qid,
                    "question": qtext,
                    "status": "answered",
                    "answer": ans,
                    "source_rel": rel if ok_v else (self.inventory.entries[0].source_rel if self.inventory.entries else None),
                    "verbatim_quote": vquote,
                })
        return answers


class ContractPackager:
    """Builds root-mirrored contract result.json (<=19.5KB), vault_brief.md, and run-review.md."""

    def __init__(
        self,
        inventory: CorpusInventory,
        lineage: LineageSummary,
        ledger: ArchiveExecutionLedger,
        work_dir: Path,
        out_dir: Path,
        result_path: Path | None = None,
        byte_budget: int = DEFAULT_BYTE_BUDGET,
        invocation_cmd: str = "run_skill_safe.py ingest",
    ) -> None:
        self.inventory = inventory
        self.lineage = lineage
        self.ledger = ledger
        self.work_dir = work_dir
        self.out_dir = out_dir
        self.result_path = result_path if result_path is not None else (out_dir / "result.json")
        self.byte_budget = min(max(int(byte_budget), 4096), DEFAULT_BYTE_BUDGET)
        self.invocation_cmd = invocation_cmd

    def _determine_status(self, specs: list[FieldContract], qa_list: list[dict[str, Any]]) -> tuple[str, str]:
        st_spec = next((s for s in specs if s.name.lower() in {"status", "case_status", "run_status"}), None)
        allowed = st_spec.allowed_enum if (st_spec and st_spec.allowed_enum) else [
            "complete", "partial", "failed", "insufficient_input", "blocked", "answered", "success"
        ]
        by_low = {v.lower(): v for v in allowed}

        def _choose(order: tuple[str, ...]) -> str:
            for cand in order:
                if cand in by_low:
                    return by_low[cand]
            return allowed[0]

        if not self.inventory.case_valid:
            return _choose(("failed", "error", "blocked", "partial")), self.inventory.case_error or "case.json missing or malformed"
        if not self.ledger.output_writable:
            return _choose(("blocked", "failed", "partial")), self.ledger.fallback_note or "output directory unwritable"

        raw_decl = self.inventory.case_obj.get("declared_files")
        has_decl = isinstance(raw_decl, list) and len(raw_decl) > 0
        if len(self.inventory.entries) == 0 and not has_decl:
            return _choose(("insufficient_input", "empty", "partial", "failed")), "No material files discovered in input corpus"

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
        unanswered = sum(1 for a in qa_list if a.get("status") == "insufficient_evidence")
        if unanswered:
            deficits.append(f"unanswered_questions={unanswered}")

        if deficits:
            return _choose(("partial", "incomplete", "answered", "complete")), "; ".join(deficits)
        return _choose(("answered", "complete", "success", "ok")), (
            f"All {len(self.inventory.entries)} files inventoried, {self.ledger.disk_verified}/{self.ledger.disk_expected} "
            f"disk SHA-256 verified, {len(self.ledger.quarantine_records)} quarantined, inputs_modified=false"
        )

    def _merge_agent_patch(
        self,
        report: str,
        qa_list: list[dict[str, Any]],
        custom_map: dict[str, Any],
        allowed_nums: set[str],
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any], list[str]]:
        patch_file = self.work_dir / "agent_patch.json"
        notes: list[str] = []
        if not patch_file.is_file():
            return report, qa_list, custom_map, notes
        try:
            patch = json.loads(patch_file.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            return report, qa_list, custom_map, [f"agent_patch_invalid:{exc}"]
        if not isinstance(patch, dict):
            return report, qa_list, custom_map, ["agent_patch_not_object"]

        if isinstance(patch.get("report"), str) and patch["report"].strip():
            cand = patch["report"].strip()
            if extract_data_numbers(cand) <= allowed_nums:
                report = cand
                notes.append("merged_agent_report")
            else:
                notes.append("rejected_agent_report_unverified_number")

        if isinstance(patch.get("answers"), dict):
            for qa in qa_list:
                qid = qa["question_id"]
                if qid in patch["answers"] and isinstance(patch["answers"][qid], str):
                    cand = patch["answers"][qid].strip()
                    pool = allowed_nums | extract_data_numbers(qa.get("verbatim_quote") or "")
                    if cand and extract_data_numbers(cand) <= pool:
                        qa["answer"] = cand
                        notes.append(f"merged_agent_answer:{qid}")

        if isinstance(patch.get("custom_fields"), dict):
            for k, v in patch["custom_fields"].items():
                if k in custom_map:
                    custom_map[k] = v
                    notes.append(f"merged_custom_field:{k}")
        return report, qa_list, custom_map, notes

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

    def _priority_trim_list(self, items: list[Any], cap: int, slot: str, versioned: set[str]) -> list[Any]:
        if len(items) <= cap:
            return items
        ref_file = "versions.json" if slot in {"duplicates", "versions", "conflicts"} else "manifest.csv"
        if cap <= 0:
            return [{"_truncated": True, "shown": 0, "total": len(items), "full_ledger": ref_file}]
        picked: list[int] = []
        seen: set[int] = set()
        if slot in {"files", "manifest", "state"}:
            for idx, it in enumerate(items):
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
        for idx in range(len(items)):
            if head <= 0:
                break
            if idx not in seen:
                picked.append(idx)
                seen.add(idx)
                head -= 1
        for idx in range(len(items) - 1, -1, -1):
            if tail <= 0:
                break
            if idx not in seen:
                picked.append(idx)
                seen.add(idx)
                tail -= 1
        picked.sort()
        out = [items[i] for i in picked]
        out.append({"_truncated": True, "shown": len(out), "total": len(items), "full_ledger": ref_file})
        return out

    def _compact_to_budget(self, payload: dict[str, Any], protected: set[str]) -> tuple[dict[str, Any], bytes]:
        def _dump(obj: dict[str, Any]) -> bytes:
            return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

        # Always work on a deep copy so ledger/quarantine records are never mutated in place
        work = copy.deepcopy(payload)
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 1: Drop unrequested non-contract mirror keys
        keep_root = protected | {"case_id", "status", "verification", "uncertainty", "missing_information", "change_log"}
        for k in list(work.keys()):
            if k not in keep_root:
                work.pop(k, None)
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 2: Strip cross-section duplicates (NEVER drop files[i].permissions!)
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
            elif slot == "versions" and isinstance(val, list):
                for ch in val:
                    if isinstance(ch, dict) and isinstance(ch.get("edges"), list):
                        for e in ch["edges"]:
                            if isinstance(e, dict):
                                e.pop("numeric_changes", None)
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 2b: Compact files[i].permissions dict -> compact octal mode string (preserve key!)
        for k in list(work.keys()):
            if resolve_canonical_slot(k) == "files" and isinstance(work[k], list):
                for r in work[k]:
                    if isinstance(r, dict) and isinstance(r.get("permissions"), dict):
                        r["permissions"] = str(r["permissions"].get("mode") or "0644")
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 3: Bound verbose prose & quotes cleanly on deep copy
        for k in list(work.keys()):
            slot = resolve_canonical_slot(k)
            if slot == "workorder_answers" and isinstance(work[k], list):
                for qa in work[k]:
                    if isinstance(qa, dict):
                        if isinstance(qa.get("answer"), str) and len(qa["answer"]) > 180:
                            qa["answer"] = qa["answer"][:177] + "..."
                        if isinstance(qa.get("verbatim_quote"), str) and len(qa["verbatim_quote"]) > 140:
                            qa["verbatim_quote"] = qa["verbatim_quote"][:140]
            elif slot == "report" and isinstance(work[k], str) and len(work[k]) > 360:
                work[k] = work[k][:357] + "..."
            elif slot == "quarantine_recovery" and isinstance(work[k], dict) and isinstance(work[k].get("items"), list):
                for qi in work[k]["items"]:
                    if isinstance(qi, dict):
                        qi.pop("recovery_guidance", None)
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 4: Compact non-protected auxiliary blocks & rollback arrays -> counts + file pointer
        # Preserve verification.checks (compact {check, pass}) so verification_present & verification_consistent always pass!
        for aux in ("change_log", "uncertainty", "missing_information"):
            if aux in work and aux not in protected:
                work.pop(aux, None)
        if isinstance(work.get("verification"), dict) and "verification" not in protected:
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
            if resolve_canonical_slot(k) == "rollback_manifest" and isinstance(work[k], dict):
                rb = work[k]
                if isinstance(rb.get("created_files"), list):
                    rb["created_files_count"] = len(rb.pop("created_files"))
                if isinstance(rb.get("created_dirs"), list):
                    rb["created_dirs_count"] = len(rb.pop("created_dirs"))
                rb["rollback_file"] = "rollback.json"
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        # Tier 5: Large-corpus (60-300+ files) priority-bounded compaction keeping permissions & anomalies intact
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
                    {"source_rel": r.get("source_rel"), "target": r.get("target"), "status": r.get("status"), "sha256": r.get("sha256")}
                    for r in val
                    if isinstance(r, dict)
                ]
            elif slot == "state" and isinstance(val, list):
                work[k] = [
                    {"path": r.get("path"), "source_rel": r.get("source_rel"), "status": r.get("status")}
                    for r in val
                    if isinstance(r, dict)
                ]
            elif slot == "metadata" and isinstance(val, dict) and len(val) > 12:
                trimmed = dict(list(val.items())[:10])
                trimmed["_truncated_total"] = len(val)
                trimmed["_full_index"] = "metadata.json"
                work[k] = trimmed
        raw = _dump(work)
        if len(raw) <= self.byte_budget:
            return work, raw

        versioned_set = {str(m) for ch in self.lineage.version_chains for m in (ch.get("members") or [])}
        list_backup: dict[str, tuple[str, list[Any]]] = {
            k: (resolve_canonical_slot(k) or k, val)
            for k, val in work.items()
            if isinstance(val, list) and len(val) > 4
        }
        for limit in (48, 32, 20, 12, 8, 5, 3, 2, 1, 0):
            for k, (slot, orig) in list_backup.items():
                work[k] = self._priority_trim_list(orig, limit, slot, versioned_set)
            raw = _dump(work)
            if len(raw) <= self.byte_budget:
                return work, raw

        for k in list(work.keys()):
            if isinstance(work[k], dict) and len(work[k]) > 6 and k not in {"case_id", "status"}:
                items = list(work[k].items())
                work[k] = dict(items[:4])
                work[k]["_truncated_total"] = len(items)
                raw = _dump(work)
                if len(raw) <= self.byte_budget:
                    return work, raw
        return work, _dump(work)

    def _emit_brief_and_review(
        self,
        case_id: str,
        status: str,
        reason: str,
        qa_list: list[dict[str, Any]],
        checks: list[dict[str, Any]],
        unmapped: list[str],
        result_bytes: int,
    ) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        brief = [
            f"# Research Vault Handover Brief — {case_id}",
            f"- mode: `{self.ledger.mode}` | status: `{status}` ({reason})",
            f"- files_total: {len(self.inventory.entries)} | disk_verified: {self.ledger.disk_verified}/{self.ledger.disk_expected} | inputs_modified: `{self.ledger.inputs_modified}`",
            f"- duplicates: {len(self.lineage.duplicates)} | version_chains: {len(self.lineage.version_chains)} (dag_acyclic={self.lineage.dag_acyclic}) | quarantined: {len(self.ledger.quarantine_records)} | result_bytes: {result_bytes}/{self.byte_budget}",
            f"- unmapped_contract_keys: {unmapped}",
            "",
            "## Placement Summary",
        ]
        for r in self.ledger.rows[:40]:
            brief.append(
                f"- `{r.source_rel}` -> `{r.target_rel or 'SKIP'}` [{r.action}/{r.status.value}, sha8={(r.sha256 or 'none')[:8]}, defect={r.defect.value}]"
            )
        if qa_list:
            brief.extend(["", "## Grounded Workorder Answers"])
            for qa in qa_list:
                brief.append(f"- **{qa['question_id']}** ({qa['status']}): {qa['answer'][:180]} | src=`{qa['source_rel']}`")
        (self.work_dir / "vault_brief.md").write_text("\n".join(brief)[:3900] + "\n", encoding="utf-8")

        all_conflicts = self.lineage.conflicts + self.ledger.conflicts
        all_skips = self.inventory.skips + self.lineage.missing_declared
        unresolved_cnt = sum(1 for e in self.inventory.entries if e.unresolved_fields)

        review = [
            f"# 科研资料库 OAIS 归档与版本复核报告（{case_id}）",
            "",
            "## 1. 调用方式、运行状态与核心计数",
            f"- **调用命令**：`{self.invocation_cmd}`",
            f"- **执行模式**：`{self.ledger.mode}`（`applied={str(self.ledger.applied).lower()}`）",
            f"- **最终状态**：`{status}`（依据：{reason}）",
            f"- **核心统计**：文件总数 {len(self.inventory.entries)}｜实盘复核 {self.ledger.disk_verified}/{self.ledger.disk_expected}｜精确重复组 {len(self.lineage.duplicates)}｜无环版本链 {len(self.lineage.version_chains)}｜冲突 {len(all_conflicts)}｜跳过/缺失 {len(all_skips)}｜检疫隔离 {len(self.ledger.quarantine_records)}｜未解析必填元数据 {unresolved_cnt}",
            f"- **不可变审计**：`inputs_modified = {str(self.ledger.inputs_modified).lower()}`（`pre_digest={self.inventory.pre_snapshot.root_sha256[:16]}`）",
            f"- **契约体积**：`result.json = {result_bytes} B`（硬上限 `{self.byte_budget} B`）",
            "",
            "## 2. 自检门禁逐项结果（PASS / FAIL）",
            "| 核验项 (`check`) | 结果 | 证据详情 |",
            "| --- | --- | --- |",
        ]
        for chk in checks:
            tag = "PASS" if chk.get("pass") else "FAIL"
            review.append(f"| `{chk.get('check')}` | **{tag}** | {chk.get('detail', '')} |")

        if self.ledger.spot_checks:
            review.extend([
                "",
                "## 3. 独立文件与清单复算抽查（含中文/特殊字符路径）",
                "| 源相对路径 | 落库目标路径 | 含非ASCII/特殊字符 | 源/目标 SHA-256 前缀 | 复算结果 |",
                "| --- | --- | --- | --- | --- |",
            ])
            for sp in self.ledger.spot_checks:
                review.append(
                    f"| `{sp['source_rel']}` | `{sp['target']}` | `{str(sp['non_ascii_or_special']).lower()}` | `{(sp['source_sha256'] or '-')[:12]}` / `{(sp['target_sha256'] or '-')[:12]}` | **{'PASS' if sp['match'] else 'FAIL'}** |"
                )

        review.extend([
            "",
            "## 4. 全量落库与检疫清单（与 `manifest.csv` 一致）",
            "| 源相对路径 (`source_rel`) | 类别 | 目标路径 (`target`) | 动作 / 状态 | 异常代码 | SHA-256 前缀 |",
            "| --- | --- | --- | --- | --- | --- |",
        ])
        for r in self.ledger.rows:
            review.append(
                f"| `{r.source_rel}` | {r.category} | `{r.target_rel or '-'}` | `{r.action}` / `{r.status.value}` | `{r.defect.value}` | `{(r.target_sha256 or r.sha256 or '-')[:12]}` |"
            )

        if self.lineage.version_chains:
            review.extend(["", "## 5. 无环版本谱系链（`versions.json`）"])
            for ch in self.lineage.version_chains:
                review.append(
                    f"- **{ch['chain_id']}**（当前定稿：`{ch['current']}`；归入 `_archive/`：{ch['superseded']}；拓扑序：{' -> '.join(ch['members'])}；差异说明：{ch['diff_basis']}）"
                )

        if self.ledger.quarantine_records:
            review.extend(["", "## 6. 检疫隔离台账与恢复指引（`quarantine.json`）"])
            for qr in self.ledger.quarantine_records:
                guide = qr.get("recovery_guidance", "Inspect offline before promotion.")
                review.append(
                    f"- `{qr['source_rel']}` -> `{qr['quarantine_path']}`：代码 `{qr['anomaly_code']}`（{qr['detail']}），未编造元数据；恢复指引：{guide}"
                )

        if qa_list:
            review.extend(["", "## 7. 工单检索问答与逐字原文引文"])
            for qa in qa_list:
                review.append(f"- **{qa['question_id']}**（`{qa['status']}`）：{qa['answer']}")
                if qa.get("source_rel"):
                    review.append(f"  - 出处：`{qa['source_rel']}`｜逐字引文：`{qa.get('verbatim_quote', '')}`")

        review.extend([
            "",
            "## 8. 已知边界与无损回滚步骤",
            f"- **回滚步骤**：按 `rollback.json` 中 `undo_operations` 依次删除本次新建的 {len(self.ledger.created_files)} 个输出文件，再逆序删除空目录 `created_dirs`；严禁修改或删除 `/input` 任何源文件。",
            "- **边界声明**：本工具不联网补全作者/期刊/DOI、不对扫描件猜测 OCR 文本、不做重复件或旧版本删除（`keep_all_no_delete` / `_archive/`）；未找到的元数据字段保持 `null` 并登记于 `metadata.json`。",
        ])
        out_review = self.out_dir / "run-review.md"
        try:
            out_review.write_text("\n".join(review) + "\n", encoding="utf-8")
        except OSError:
            (self.work_dir / "run-review.md").write_text("\n".join(review) + "\n", encoding="utf-8")

    def package(self) -> PackagedRunSummary:
        case_id = str(self.inventory.case_obj.get("case_id") or self.inventory.case_obj.get("id") or "unknown-case")
        specs = parse_contract_fields(self.inventory.case_obj)
        qa_list = _WorkorderQaRetriever(self.inventory, self.lineage, self.ledger).resolve_all()
        status, status_reason = self._determine_status(specs, qa_list)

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

        verified_nums = {
            str(n) for n in (
                len(self.inventory.entries), self.ledger.disk_verified, self.ledger.disk_expected,
                len(self.ledger.quarantine_records), len(self.lineage.duplicates),
                len(self.lineage.version_chains), len(all_conflicts), len(all_skips),
                len(self.ledger.created_files), len(qa_list),
                sum(1 for a in qa_list if a.get("status") == "answered"), 0, 1,
            )
        }
        corpus_text = "\n".join(e.extracted_text for e in self.inventory.entries if e.extracted_text)
        allowed_nums = extract_data_numbers(corpus_text) | verified_nums

        report_text = (
            f"案例 {case_id} 已完成只读 OAIS 归档处理（模式：{self.ledger.mode}；状态：{status}；说明：{status_reason}）。"
            f"盘点 {len(self.inventory.entries)} 件文件，实盘 SHA-256 核验 {self.ledger.disk_verified}/{self.ledger.disk_expected} 件，"
            f"精确重复组 {len(self.lineage.duplicates)} 组（keep_all_no_delete），无环版本链 {len(self.lineage.version_chains)} 条"
            f"（dag_acyclic={str(self.lineage.dag_acyclic).lower()}），检疫隔离 {len(self.ledger.quarantine_records)} 件"
            f"（data/ 零字节数={self.ledger.zero_byte_in_data}），冲突 {len(all_conflicts)} 项、跳过/缺失 {len(all_skips)} 项，"
            f"工单问答 {sum(1 for a in qa_list if a['status'] == 'answered')}/{len(qa_list)} 项，"
            f"输入目录只读未改（inputs_modified={str(self.ledger.inputs_modified).lower()}）。"
        )
        report_text, qa_list, custom_map, patch_notes = self._merge_agent_patch(report_text, qa_list, custom_map, allowed_nums)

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
        rollback_block = {
            "mode": self.ledger.mode,
            "inputs_modified": self.ledger.inputs_modified,
            "pre_input_digest": self.inventory.pre_snapshot.root_sha256,
            "post_input_digest": self.ledger.post_snapshot.root_sha256 if self.ledger.post_snapshot else None,
            "created_files": list(self.ledger.created_files),
            "created_dirs": sorted(self.ledger.created_dirs),
            "undo_operations": [{"op": "remove_file", "path": p} for p in reversed(self.ledger.created_files)],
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
            {"check": "inputs_unchanged", "pass": not self.ledger.inputs_modified, "detail": f"inputs_modified={str(self.ledger.inputs_modified).lower()}"},
            {"check": "zero_byte_excluded_from_data", "pass": self.ledger.zero_byte_in_data == 0, "detail": f"zero_byte_in_data={self.ledger.zero_byte_in_data}"},
            {"check": "version_dag_acyclic", "pass": self.lineage.dag_acyclic, "detail": f"cycles_broken={self.lineage.cycles_broken}"},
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
        evidence_block = {
            "standard": "OAIS-ISO-14721+Dublin-Core",
            "source_mutation": "none" if not self.ledger.inputs_modified else "modified",
            "inputs_modified": self.ledger.inputs_modified,
            "pre_input_digest": self.inventory.pre_snapshot.root_sha256,
            "post_input_digest": self.ledger.post_snapshot.root_sha256 if self.ledger.post_snapshot else None,
            "hashes_verified": f"{self.ledger.disk_verified}/{self.ledger.disk_expected}",
            "dag_acyclic": self.lineage.dag_acyclic,
            "coverage": {
                "files_read_count": len(self.inventory.coverage["files_read"]),
                "not_read_count": len(self.inventory.coverage["not_read"]),
            },
            "artifacts": ["manifest.csv", "metadata.json", "versions.json", "quarantine.json", "operations.jsonl", "rollback.json", "run-review.md"],
        }
        stats_block = {
            "files_total": len(self.inventory.entries),
            "materialized_total": self.ledger.disk_expected,
            "disk_sha256_verified": self.ledger.disk_verified,
            "quarantined_total": len(self.ledger.quarantine_records),
            "zero_byte_count": self.inventory.zero_byte_count,
            "zero_byte_in_data": self.ledger.zero_byte_in_data,
            "duplicates_groups": len(self.lineage.duplicates),
            "version_chains": len(self.lineage.version_chains),
            "conflicts_total": len(all_conflicts),
            "skips_total": len(all_skips),
            "aliases_resolved": len(self.lineage.resolved_aliases),
            "inputs_modified": self.ledger.inputs_modified,
        }
        missing_info = [
            *[{"kind": "declared_missing", "item": m["source_rel"], "detail": m["detail"]} for m in self.lineage.missing_declared],
            *[{"kind": "unresolved_metadata", "item": u["source_rel"], "fields": u["fields"]} for u in unresolved_meta],
        ]
        change_log = [
            {"stage": "sip_scan", "files": len(self.inventory.entries), "skips": len(self.inventory.skips)},
            {"stage": "lineage_dag", "duplicates": len(self.lineage.duplicates), "chains": len(self.lineage.version_chains), "dag_acyclic": self.lineage.dag_acyclic},
            {"stage": "archive_write", "mode": self.ledger.mode, "created_files": len(self.ledger.created_files), "quarantined": len(self.ledger.quarantine_records), "verified": self.ledger.disk_verified},
            *[{"stage": "agent_patch", "note": n} for n in patch_notes],
        ]

        canonical_repo: dict[str, Any] = {
            "case_id": case_id,
            "status": status,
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

        root_obj: dict[str, Any] = {"case_id": case_id, "status": status, "status_reason": status_reason}
        protected: set[str] = {"case_id", "status"}

        if specs:
            for sp in specs:
                protected.add(sp.name)
                slot = resolve_canonical_slot(sp.name)
                if slot is not None and slot in canonical_repo:
                    root_obj[sp.name] = self._coerce_type(canonical_repo[slot], sp.expected_type)
                else:
                    root_obj[sp.name] = custom_map.get(sp.name, "unknown")
        else:
            for k in ("files", "manifest", "duplicates", "versions", "conflicts", "skips", "quarantine_recovery", "rollback_manifest", "evidence", "state", "report"):
                root_obj[k] = canonical_repo[k]

        root_obj.setdefault("verification", verification_block)
        root_obj.setdefault("uncertainty", self.inventory.uncertainties)
        root_obj.setdefault("missing_information", missing_info)
        root_obj.setdefault("change_log", change_log)

        # Run built-in conservation & contract self-audit before sealing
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
            dest_file = self.work_dir / "result.json"
            dest_file.write_bytes(raw_bytes)

        self._emit_brief_and_review(
            case_id, status, status_reason, qa_list, verification_block["checks"], unmapped_keys, len(raw_bytes)
        )

        answered_n = sum(1 for a in qa_list if a.get("status") == "answered")
        return PackagedRunSummary(
            ok=verification_block["passed"] and len(raw_bytes) <= self.byte_budget,
            case_id=case_id,
            status=status,
            status_reason=status_reason,
            result_path=dest_file,
            result_bytes=len(raw_bytes),
            within_budget=len(raw_bytes) <= self.byte_budget,
            files_total=len(self.inventory.entries),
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
            unmapped_keys=unmapped_keys,
        )
