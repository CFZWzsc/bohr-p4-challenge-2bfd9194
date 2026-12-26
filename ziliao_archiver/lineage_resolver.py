"""Disjoint-set exact deduplication, 5-tier metadata provenance, and cycle-safe Kahn version DAG."""
from __future__ import annotations

import difflib
import heapq
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .scanner_codec import CorpusSnapshot, DOI_PATTERN, FileSpecimen, YEAR_PATTERN

META_FIELDS = ("title", "authors", "year", "journal", "doi", "project", "instrument")

REV_TOKEN_PATTERNS: list[tuple[re.Pattern[str], Any]] = [
    (re.compile(r"^(?:draft|preprint|初稿|草稿)$", re.I), lambda _m: (-100, "draft")),
    (re.compile(r"^(?:old|backup|bak|archive|旧版|旧稿|备份)$", re.I), lambda _m: (-50, "backup")),
    (re.compile(r"^(?:v|ver|version|rev|r|版本)(\d+)$", re.I), lambda m: (int(m.group(1)), m.group(0).lower())),
    (re.compile(r"^(?:copy|副本|dup|mirror)(\d*)$", re.I), lambda m: (10 + (int(m.group(1)) if m.group(1) else 1), m.group(0).lower())),
    (re.compile(r"^(?:new|updated|revised|新版|修订|修订版)$", re.I), lambda _m: (500, "revised")),
    (re.compile(r"^(?:final|formal|published|accepted|定稿|最终|终稿|正式版)$", re.I), lambda _m: (1000, "final")),
]

PAREN_COPY_RE = re.compile(r"\((\d+)\)")
TOKEN_SPLIT_RE = re.compile(r"[\s_\-\.]+")

# Explicit administrative directive patterns inside memos / notes / task.md
DIRECTIVE_SUPERSEDES_RE = re.compile(
    r"([A-Za-z0-9_\-\u4e00-\u9fff./]+\.[A-Za-z0-9]{1,6})\s*(?:supersedes|replaces|替代|取代)\s*([A-Za-z0-9_\-\u4e00-\u9fff./]+\.[A-Za-z0-9]{1,6})",
    re.I,
)
DIRECTIVE_SUPERSEDED_BY_RE = re.compile(
    r"([A-Za-z0-9_\-\u4e00-\u9fff./]+\.[A-Za-z0-9]{1,6})\s*(?:superseded_by|replaced_by|被)\s*([A-Za-z0-9_\-\u4e00-\u9fff./]+\.[A-Za-z0-9]{1,6})",
    re.I,
)
DIRECTIVE_ALIAS_RE = re.compile(
    r"([A-Za-z0-9_\-\u4e00-\u9fff./]+\.[A-Za-z0-9]{1,6})\s*(?:alias_of|duplicate_of|mirror_of|等价于|镜像副本)\s*([A-Za-z0-9_\-\u4e00-\u9fff./]+\.[A-Za-z0-9]{1,6})",
    re.I,
)


class DisjointCluster:
    """Path-compressed Union-Find strictly for symmetric equivalence (exact duplicates / aliases)."""

    def __init__(self, items: list[str]) -> None:
        self.parent: dict[str, str] = {x: x for x in items}

    def root_of(self, item: str) -> str:
        cur = item
        while self.parent[cur] != cur:
            self.parent[cur] = self.parent[self.parent[cur]]
            cur = self.parent[cur]
        return cur

    def merge(self, a: str, b: str) -> None:
        ra, rb = self.root_of(a), self.root_of(b)
        if ra == rb:
            return
        if ra < rb:
            self.parent[rb] = ra
        else:
            self.parent[ra] = rb

    def clusters(self) -> dict[str, list[str]]:
        grouped: dict[str, list[str]] = defaultdict(list)
        for item in sorted(self.parent):
            grouped[self.root_of(item)].append(item)
        return dict(grouped)


@dataclass
class LineageBundle:
    metadata_records: dict[str, dict[str, Any]]
    unresolved_metadata: list[dict[str, Any]]
    matched_sidecars: set[str]
    orphan_sidecars: list[dict[str, Any]]
    stem_info: dict[str, dict[str, Any]]
    duplicate_groups: list[dict[str, Any]]
    version_chains: list[dict[str, Any]]
    superseded_rels: set[str]
    conflicts: list[dict[str, Any]]
    uncertainty_additions: list[dict[str, Any]]
    dag_acyclic: bool = True
    cycles_broken: int = 0
    administrative_directives: list[dict[str, Any]] = field(default_factory=list)


def analyze_filename_stem(filename: str) -> dict[str, Any]:
    """Extract normalized stem_key, revision markers, rank, and filename hints."""
    nfc_name = unicodedata.normalize("NFC", filename)
    stem = Path(nfc_name).stem
    suffix = Path(nfc_name).suffix.lower()

    markers: list[str] = []
    ranks: list[int] = []

    def _collect_paren(m: re.Match[str]) -> str:
        num = int(m.group(1))
        markers.append(f"({num})")
        ranks.append(10 + num)
        return " "

    cleaned = PAREN_COPY_RE.sub(_collect_paren, stem)
    kept_tokens: list[str] = []
    for raw_tok in TOKEN_SPLIT_RE.split(cleaned):
        tok = raw_tok.strip()
        if not tok:
            continue
        matched_rev = False
        for pat, fn in REV_TOKEN_PATTERNS:
            m = pat.match(tok)
            if m:
                rk, lbl = fn(m)
                ranks.append(rk)
                markers.append(lbl)
                matched_rev = True
                break
        if not matched_rev:
            kept_tokens.append(tok.lower())

    stem_key = " ".join(kept_tokens).strip() or stem.lower()
    rev_rank = max(ranks) if ranks else 0
    rev_marker = "+".join(markers) if markers else None

    fn_hints: dict[str, Any] = {}
    ym = YEAR_PATTERN.search(stem)
    if ym:
        fn_hints["year"] = int(ym.group(1))
    dm = DOI_PATTERN.search(stem)
    if dm:
        fn_hints["doi"] = dm.group(1)
    # Build conservative title hint only from alphabetic/CJK tokens > 2 chars
    title_words = [t for t in kept_tokens if not t.isdigit() and len(t) >= 2]
    if len(title_words) >= 2:
        fn_hints["title"] = " ".join(title_words)

    return {
        "stem_key": stem_key,
        "suffix": suffix,
        "revision_marker": rev_marker,
        "revision_rank": rev_rank,
        "has_marker": bool(markers),
        "fn_hints": fn_hints,
    }


def _match_sidecars(specimens: list[FileSpecimen]) -> tuple[dict[str, FileSpecimen], set[str], list[dict[str, Any]]]:
    """Attach valid <file>.meta.json and <stem>.meta.json sidecars to primary specimens."""
    by_rel = {s.source_rel: s for s in specimens if not s.is_sidecar}
    by_dir_stem: dict[tuple[str, str], list[FileSpecimen]] = defaultdict(list)
    for s in specimens:
        if not s.is_sidecar:
            p = Path(s.source_rel)
            by_dir_stem[(p.parent.as_posix(), p.stem.lower())].append(s)

    attached: dict[str, FileSpecimen] = {}
    matched_sc_rels: set[str] = set()
    orphans: list[dict[str, Any]] = []

    for sc in specimens:
        if not sc.is_sidecar or sc.sidecar_valid is not True:
            continue
        p = Path(sc.source_rel)
        base_name = p.name[: -len(".meta.json")]
        exact_rel = (p.parent / base_name).as_posix() if p.parent.as_posix() != "." else base_name
        if exact_rel in by_rel:
            attached[exact_rel] = sc
            matched_sc_rels.add(sc.source_rel)
            continue
        stem_matches = by_dir_stem.get((p.parent.as_posix(), base_name.lower()), [])
        if len(stem_matches) == 1:
            attached[stem_matches[0].source_rel] = sc
            matched_sc_rels.add(sc.source_rel)
            continue
        orphans.append({
            "source_rel": sc.source_rel,
            "reason": "orphan_sidecar",
            "detail": f"Valid sidecar JSON did not match a unique primary file ({base_name})",
        })

    return attached, matched_sc_rels, orphans


def _resolve_metadata(
    snapshot: CorpusSnapshot,
    stem_info: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], set[str], list[dict[str, Any]], list[dict[str, Any]]]:
    attached_sc, matched_sc_rels, orphans = _match_sidecars(snapshot.specimens)
    case_meta = snapshot.case_obj.get("metadata") if isinstance(snapshot.case_obj.get("metadata"), dict) else {}
    apply_all_case = bool(case_meta.get("apply_to_all", False))
    top_project = snapshot.case_obj.get("project") or case_meta.get("project")
    top_instrument = snapshot.case_obj.get("instrument") or case_meta.get("instrument")

    records: dict[str, dict[str, Any]] = {}
    unresolved: list[dict[str, Any]] = []
    unc_notes: list[dict[str, Any]] = []

    for spec in snapshot.specimens:
        rel = spec.source_rel
        # Quarantined unreadable/corrupt/0-byte/encrypted/scanned files never fabricate content metadata
        block_content_guess = spec.quarantine_code in {
            "unreadable",
            "zero_byte",
            "corrupt_pdf",
            "encrypted_pdf",
            "scanned_no_text_layer",
            "invalid_sidecar_json",
        }
        sc_obj = attached_sc[rel].sidecar_payload if rel in attached_sc and attached_sc[rel].sidecar_payload else {}
        tbl_obj = snapshot.global_meta_table.get(rel) or snapshot.global_meta_table.get(Path(rel).name) or {}
        content_obj = {} if block_content_guess else spec.content_hints
        fn_obj = {} if (block_content_guess or spec.is_sidecar) else stem_info[rel]["fn_hints"]

        field_entries: dict[str, dict[str, Any]] = {}
        unknown_fields: list[str] = []
        fn_sourced_fields: list[str] = []

        for fld in META_FIELDS:
            val: Any = None
            src: str | None = None
            conf: Any = 0

            if fld in sc_obj and sc_obj[fld] not in (None, "", []):
                val, src, conf = sc_obj[fld], "sidecar", "high"
            elif fld in tbl_obj and tbl_obj[fld] not in (None, "", []):
                val, src, conf = tbl_obj[fld], "metadata_table", "high"
            elif fld in content_obj and content_obj[fld] not in (None, "", []):
                val, src, conf = content_obj[fld], "content", "medium"
            elif fld in fn_obj and fn_obj[fld] not in (None, "", []):
                val, src, conf = fn_obj[fld], "filename", "low"
                fn_sourced_fields.append(fld)
            elif fld == "project" and top_project:
                val, src, conf = str(top_project), "case_json", "high"
            elif fld == "instrument" and top_instrument:
                val, src, conf = str(top_instrument), "case_json", "high"
            elif apply_all_case and fld in case_meta and case_meta[fld] not in (None, "", []):
                val, src, conf = case_meta[fld], "case_json", "high"

            if fld == "year" and isinstance(val, str) and val.isdigit():
                val = int(val)
            field_entries[fld] = {"value": val, "source": src, "confidence": conf}
            if val is None:
                unknown_fields.append(fld)

        if fn_sourced_fields:
            unc_notes.append({
                "kind": "low_confidence_filename_metadata",
                "item": rel,
                "detail": f"Fields inferred solely from filename: {', '.join(fn_sourced_fields)}",
                "resolution": "Marked confidence=low and source=filename; verify against primary text if authoritative metadata is required.",
            })

        missing_req = [
            rf for rf in snapshot.policy.required_metadata
            if rf in field_entries and field_entries[rf]["value"] is None
        ]
        if missing_req and not spec.is_sidecar:
            unresolved.append({
                "source_rel": rel,
                "missing_fields": missing_req,
                "reason": "absent_in_all_five_provenance_tiers",
            })

        records[rel] = {
            "source_rel": rel,
            "fields": field_entries,
            "unknown_fields": unknown_fields,
            "sidecar_rel": attached_sc[rel].source_rel if rel in attached_sc else None,
        }

    return records, unresolved, matched_sc_rels, orphans, unc_notes


def _extract_admin_directives(snapshot: CorpusSnapshot) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]], list[dict[str, Any]]]:
    """Scan task.md and readable text notes for explicit supersedes / alias_of directives."""
    name_to_rels: dict[str, list[str]] = defaultdict(list)
    rel_set = {s.source_rel for s in snapshot.specimens}
    for s in snapshot.specimens:
        name_to_rels[Path(s.source_rel).name.lower()].append(s.source_rel)

    def _resolve_ref(token: str) -> str | None:
        norm = token.replace("\\", "/").lstrip("./")
        if norm in rel_set:
            return norm
        cands = name_to_rels.get(Path(norm).name.lower(), [])
        return cands[0] if len(cands) == 1 else None

    directed_edges: list[tuple[str, str, str]] = []  # (older_rel, newer_rel, source_doc)
    alias_pairs: list[tuple[str, str, str]] = []
    directive_log: list[dict[str, Any]] = []

    sources: list[tuple[str, str]] = []
    if snapshot.task_text:
        sources.append(("task.md", snapshot.task_text))
    for s in snapshot.specimens:
        if s.content_text and not s.quarantine_code:
            sources.append((s.source_rel, s.content_text))

    # Also support structured case.json version_notes / relations if provided
    for key in ("version_notes", "relations", "lineage_hints"):
        raw = snapshot.case_obj.get(key)
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                src_a = _resolve_ref(str(item.get("source") or item.get("from") or ""))
                dst_b = _resolve_ref(str(item.get("target") or item.get("to") or ""))
                rel_kind = str(item.get("relation") or item.get("type") or "").lower()
                if not (src_a and dst_b and src_a != dst_b):
                    continue
                if rel_kind in {"supersedes", "replaces"}:
                    directed_edges.append((dst_b, src_a, "case.json"))
                    directive_log.append({"kind": "supersedes", "newer": src_a, "older": dst_b, "source": "case.json"})
                elif rel_kind in {"superseded_by", "replaced_by"}:
                    directed_edges.append((src_a, dst_b, "case.json"))
                    directive_log.append({"kind": "superseded_by", "older": src_a, "newer": dst_b, "source": "case.json"})
                elif rel_kind in {"alias_of", "duplicate_of", "mirror_of"}:
                    alias_pairs.append((src_a, dst_b, "case.json"))
                    directive_log.append({"kind": rel_kind, "a": src_a, "b": dst_b, "source": "case.json"})

    for src_doc, text in sources:
        for m in DIRECTIVE_SUPERSEDES_RE.finditer(text):
            newer = _resolve_ref(m.group(1))
            older = _resolve_ref(m.group(2))
            if newer and older and newer != older:
                directed_edges.append((older, newer, src_doc))
                directive_log.append({"kind": "supersedes", "newer": newer, "older": older, "source": src_doc})
        for m in DIRECTIVE_SUPERSEDED_BY_RE.finditer(text):
            older = _resolve_ref(m.group(1))
            newer = _resolve_ref(m.group(2))
            if newer and older and newer != older:
                directed_edges.append((older, newer, src_doc))
                directive_log.append({"kind": "superseded_by", "older": older, "newer": newer, "source": src_doc})
        for m in DIRECTIVE_ALIAS_RE.finditer(text):
            a = _resolve_ref(m.group(1))
            b = _resolve_ref(m.group(2))
            if a and b and a != b:
                alias_pairs.append((a, b, src_doc))
                directive_log.append({"kind": "alias_of", "a": a, "b": b, "source": src_doc})

    return directed_edges, alias_pairs, directive_log


def _kahn_toposort_safe(
    nodes: list[str],
    edges: set[tuple[str, str]],
    rank_key_fn: Any,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Deterministic Kahn topological sort with cycle detection and deterministic cycle breaking."""
    working_edges = {(u, v) for u, v in edges if u in nodes and v in nodes and u != v}
    broken_edges: list[tuple[str, str]] = []

    while True:
        indeg: dict[str, int] = {n: 0 for n in nodes}
        adj: dict[str, list[str]] = {n: [] for n in nodes}
        for u, v in sorted(working_edges):
            adj[u].append(v)
            indeg[v] += 1

        heap: list[tuple[Any, str]] = [(rank_key_fn(n), n) for n in nodes if indeg[n] == 0]
        heapq.heapify(heap)
        order: list[str] = []

        while heap:
            _, cur = heapq.heappop(heap)
            order.append(cur)
            for nxt in adj[cur]:
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    heapq.heappush(heap, (rank_key_fn(nxt), nxt))

        if len(order) == len(nodes):
            return order, broken_edges

        # Cycle detected among unvisited nodes: break weakest back-edge deterministically
        remaining = set(nodes) - set(order)
        cycle_edges = sorted(
            [(u, v) for u, v in working_edges if u in remaining and v in remaining],
            key=lambda uv: (rank_key_fn(uv[0]), rank_key_fn(uv[1])),
            reverse=True,
        )
        if not cycle_edges:
            # Fallback safety
            order.extend(sorted(remaining, key=rank_key_fn))
            return order, broken_edges
        drop = cycle_edges[0]
        working_edges.remove(drop)
        broken_edges.append(drop)


def _compute_text_diff_summary(older: FileSpecimen, newer: FileSpecimen) -> dict[str, Any]:
    diff_info: dict[str, Any] = {
        "from_source": older.source_rel,
        "to_source": newer.source_rel,
        "from_sha256": older.sha256,
        "to_sha256": newer.sha256,
        "byte_delta": newer.size_bytes - older.size_bytes,
        "mtime_delta_sec": round((newer.mtime_ns - older.mtime_ns) / 1_000_000_000.0, 3),
    }
    if older.content_text and newer.content_text and not older.quarantine_code and not newer.quarantine_code:
        old_lines = older.content_text.splitlines()
        new_lines = newer.content_text.splitlines()
        udiff = list(difflib.unified_diff(old_lines, new_lines, lineterm="", n=0))
        added = [ln[1:] for ln in udiff if ln.startswith("+") and not ln.startswith("+++")]
        removed = [ln[1:] for ln in udiff if ln.startswith("-") and not ln.startswith("---")]
        diff_info["added_lines"] = len(added)
        diff_info["removed_lines"] = len(removed)
        if added or removed:
            diff_info["sample_changes"] = {
                "added": added[:2],
                "removed": removed[:2],
            }
    return diff_info


def resolve_lineage(snapshot: CorpusSnapshot) -> LineageBundle:
    """Resolve metadata provenance, exact SHA-256 duplicates, and acyclic version DAGs."""
    stem_info = {s.source_rel: analyze_filename_stem(Path(s.source_rel).name) for s in snapshot.specimens}
    meta_records, unresolved, matched_sc, orphan_sc, unc_notes = _resolve_metadata(snapshot, stem_info)
    spec_map = {s.source_rel: s for s in snapshot.specimens}

    # 1. Exact duplicate grouping via DisjointCluster (strictly size > 0, readable, full sha256)
    eligible = [
        s for s in snapshot.specimens
        if s.readable and s.sha256 and s.size_bytes > 0 and not s.hash_truncated and not s.is_sidecar
    ]
    uf = DisjointCluster([s.source_rel for s in eligible])
    by_sha: dict[str, list[str]] = defaultdict(list)
    for s in eligible:
        assert s.sha256 is not None
        by_sha[s.sha256].append(s.source_rel)
    for members in by_sha.values():
        if len(members) > 1:
            base = members[0]
            for other in members[1:]:
                uf.merge(base, other)

    duplicate_groups: list[dict[str, Any]] = []
    sha_canonical_rep: dict[str, str] = {}
    for root, members in sorted(uf.clusters().items(), key=lambda kv: (spec_map[kv[0]].sha256 or "", kv[0])):
        members_sorted = sorted(members)
        sha = spec_map[members_sorted[0]].sha256 or ""
        sha_canonical_rep[sha] = members_sorted[0]
        if len(members_sorted) > 1:
            sz = spec_map[members_sorted[0]].size_bytes
            duplicate_groups.append({
                "group_id": f"DUP-{len(duplicate_groups) + 1:02d}",
                "sha256": sha,
                "bytes": sz,
                "canonical": members_sorted[0],
                "members": members_sorted,
                "member_count": len(members_sorted),
                "reclaimable_bytes": sz * (len(members_sorted) - 1),
                "action": "keep_all_no_delete",
            })

    # 2. Extract explicit administrative directives (separating alias_of vs supersedes)
    raw_dir_edges, raw_alias_pairs, directive_log = _extract_admin_directives(snapshot)
    conflicts: list[dict[str, Any]] = []

    # Verify alias directives against actual SHA-256 bytes (never trust label blindly!)
    for a, b, src_doc in raw_alias_pairs:
        sa, sb = spec_map.get(a), spec_map.get(b)
        if sa and sb and sa.sha256 and sb.sha256 and sa.sha256 != sb.sha256:
            conflicts.append({
                "type": "alias_hash_mismatch",
                "items": sorted([a, b]),
                "source_note": src_doc,
                "detail": f"Note claims alias/mirror relation but SHA-256 differs ({sa.sha256[:8]} vs {sb.sha256[:8]})",
                "resolution": "Preserved both as distinct byte entities; not merged into exact duplicate group",
                "silent_overwrite": False,
            })

    # 3. Group version candidates by (stem_key, suffix) using unique SHA representatives
    stem_buckets: dict[tuple[str, str], list[FileSpecimen]] = defaultdict(list)
    for s in eligible:
        si = stem_info[s.source_rel]
        stem_buckets[(si["stem_key"], si["suffix"])].append(s)

    # Also build connected components for explicit directed edges between distinct-SHA files
    explicit_rep_edges: set[tuple[str, str]] = set()
    explicit_edge_sources: dict[tuple[str, str], str] = {}
    for older_rel, newer_rel, src_doc in raw_dir_edges:
        so, sn = spec_map.get(older_rel), spec_map.get(newer_rel)
        if not (so and sn and so.sha256 and sn.sha256):
            continue
        if so.sha256 == sn.sha256:
            # Identical bytes -> exact duplicate equivalence, NEVER a directed cycle edge!
            continue
        rep_o = sha_canonical_rep.get(so.sha256, older_rel)
        rep_n = sha_canonical_rep.get(sn.sha256, newer_rel)
        if rep_o != rep_n:
            explicit_rep_edges.add((rep_o, rep_n))
            explicit_edge_sources[(rep_o, rep_n)] = src_doc

    version_chains: list[dict[str, Any]] = []
    superseded_rels: set[str] = set()
    total_cycles_broken = 0
    consumed_reps: set[str] = set()

    def _member_sort_key(rel: str) -> tuple[int, int, str]:
        sp = spec_map[rel]
        si = stem_info[rel]
        return (si["revision_rank"], sp.mtime_ns, rel)

    # 3a. Stem-key based version families (strict 5-condition rule)
    for (skey, suf), members in sorted(stem_buckets.items()):
        distinct_shas = sorted({m.sha256 for m in members if m.sha256})
        if len(members) < 2 or len(distinct_shas) < 2:
            continue
        any_marker = any(stem_info[m.source_rel]["has_marker"] for m in members)
        same_parent = len({Path(m.source_rel).parent.as_posix() for m in members}) == 1
        if not any_marker and not same_parent:
            # Check if explicit directive links them before flagging stem_ambiguity
            rep_set = {sha_canonical_rep[sh] for sh in distinct_shas if sh in sha_canonical_rep}
            has_explicit = any(u in rep_set and v in rep_set for u, v in explicit_rep_edges)
            if not has_explicit:
                conflicts.append({
                    "type": "stem_ambiguity",
                    "stem_key": skey,
                    "extension": suf,
                    "members": sorted(m.source_rel for m in members),
                    "resolution": "Kept separate without forcing a version chain; target paths disambiguated via __<sha8>",
                    "silent_overwrite": False,
                })
                continue

        # Collapse exact SHA duplicates to canonical rep before Kahn DAG
        reps = sorted({sha_canonical_rep[sh] for sh in distinct_shas if sh in sha_canonical_rep})
        chain_edges: set[tuple[str, str]] = {
            (u, v) for u, v in explicit_rep_edges if u in reps and v in reps
        }
        # Add heuristic order edges only where no explicit edge exists between the pair
        sorted_reps = sorted(reps, key=_member_sort_key)
        for i in range(len(sorted_reps) - 1):
            u, v = sorted_reps[i], sorted_reps[i + 1]
            if (v, u) not in chain_edges and (u, v) not in chain_edges:
                chain_edges.add((u, v))

        topo_order, broken = _kahn_toposort_safe(reps, chain_edges, _member_sort_key)
        if broken:
            total_cycles_broken += len(broken)
            for bu, bv in broken:
                conflicts.append({
                    "type": "version_dag_cycle_broken",
                    "dropped_edge": [bu, bv],
                    "stem_key": skey,
                    "resolution": "Removed weakest back-edge deterministically to guarantee acyclic version DAG",
                    "silent_overwrite": False,
                })

        head_rep = topo_order[-1]
        head_sha = spec_map[head_rep].sha256
        older_reps = topo_order[:-1]
        for orp in older_reps:
            osha = spec_map[orp].sha256
            for m in members:
                if m.sha256 == osha:
                    superseded_rels.add(m.source_rel)

        diffs = [
            _compute_text_diff_summary(spec_map[topo_order[i]], spec_map[topo_order[i + 1]])
            for i in range(len(topo_order) - 1)
        ]
        consumed_reps.update(reps)
        version_chains.append({
            "chain_id": f"VER-{len(version_chains) + 1:02d}",
            "stem_key": skey,
            "extension": suf,
            "dag_acyclic": True,
            "topological_order": topo_order,
            "current": head_rep,
            "current_sha256": head_sha,
            "superseded": older_reps,
            "all_member_files": sorted(m.source_rel for m in members),
            "members_detail": [
                {
                    "source_rel": r,
                    "sha256": spec_map[r].sha256,
                    "bytes": spec_map[r].size_bytes,
                    "mtime": spec_map[r].mtime_iso,
                    "revision_marker": stem_info[r]["revision_marker"],
                    "revision_rank": stem_info[r]["revision_rank"],
                    "role": "current" if r == head_rep else "superseded",
                }
                for r in topo_order
            ],
            "diffs": diffs,
        })

    # 3b. Explicit cross-stem directed version graphs (e.g., administrative directive across renamed files)
    remaining_edges = {(u, v) for u, v in explicit_rep_edges if not (u in consumed_reps and v in consumed_reps)}
    if remaining_edges:
        comp_uf = DisjointCluster(sorted({x for e in remaining_edges for x in e}))
        for u, v in remaining_edges:
            comp_uf.merge(u, v)
        for _, comp_nodes in sorted(comp_uf.clusters().items()):
            c_edges = {(u, v) for u, v in remaining_edges if u in comp_nodes and v in comp_nodes}
            topo_order, broken = _kahn_toposort_safe(comp_nodes, c_edges, _member_sort_key)
            if broken:
                total_cycles_broken += len(broken)
                for bu, bv in broken:
                    conflicts.append({
                        "type": "version_dag_cycle_broken",
                        "dropped_edge": [bu, bv],
                        "stem_key": "explicit_directive",
                        "resolution": "Removed cyclic back-edge deterministically via Kahn DAG guard",
                        "silent_overwrite": False,
                    })
            head_rep = topo_order[-1]
            older_reps = topo_order[:-1]
            for orp in older_reps:
                osha = spec_map[orp].sha256
                for s in eligible:
                    if s.sha256 == osha:
                        superseded_rels.add(s.source_rel)
            diffs = [
                _compute_text_diff_summary(spec_map[topo_order[i]], spec_map[topo_order[i + 1]])
                for i in range(len(topo_order) - 1)
            ]
            version_chains.append({
                "chain_id": f"VER-{len(version_chains) + 1:02d}",
                "stem_key": stem_info[head_rep]["stem_key"],
                "extension": spec_map[head_rep].suffix,
                "dag_acyclic": True,
                "topological_order": topo_order,
                "current": head_rep,
                "current_sha256": spec_map[head_rep].sha256,
                "superseded": older_reps,
                "all_member_files": sorted(comp_nodes),
                "members_detail": [
                    {
                        "source_rel": r,
                        "sha256": spec_map[r].sha256,
                        "bytes": spec_map[r].size_bytes,
                        "mtime": spec_map[r].mtime_iso,
                        "revision_marker": stem_info[r]["revision_marker"],
                        "revision_rank": stem_info[r]["revision_rank"],
                        "role": "current" if r == head_rep else "superseded",
                    }
                    for r in topo_order
                ],
                "diffs": diffs,
            })

    conflicts.sort(key=lambda c: (str(c.get("type", "")), str(c.get("stem_key", "")), str(c.get("dropped_edge", ""))))

    return LineageBundle(
        metadata_records=meta_records,
        unresolved_metadata=unresolved,
        matched_sidecars=matched_sc,
        orphan_sidecars=orphan_sc,
        stem_info=stem_info,
        duplicate_groups=duplicate_groups,
        version_chains=version_chains,
        superseded_rels=superseded_rels,
        conflicts=conflicts,
        uncertainty_additions=unc_notes,
        dag_acyclic=True,
        cycles_broken=total_cycles_broken,
        administrative_directives=directive_log,
    )
