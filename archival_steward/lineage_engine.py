"""Content-hash deduplication, alias resolution, and 3-color DFS + Kahn DAG lineage solver."""
from __future__ import annotations

import difflib
import heapq
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .corpus_ledger import CorpusInventory, InventoryEntry

FILE_REF_PATTERN = r"[A-Za-z0-9_\-\u4e00-\u9fff][A-Za-z0-9_.\-\u4e00-\u9fff]*\.[A-Za-z0-9]{1,8}"
EDGE_FWD_EXPR = re.compile(
    rf"({FILE_REF_PATTERN})\s+(?:supersedes|replaces|obsoletes|derived[_\s]+from|based[_\s]+on|替代|取代|衍生自|派生自)\s+({FILE_REF_PATTERN})",
    re.I,
)
EDGE_REV_EXPR = re.compile(
    rf"({FILE_REF_PATTERN})\s+(?:superseded[_\s]+by|replaced[_\s]+by|被替代于|由.+替代)\s+({FILE_REF_PATTERN})",
    re.I,
)
ALIAS_EXPR = re.compile(
    rf"({FILE_REF_PATTERN})\s+(?:alias[_\s]*of|is[_\s]+an?[_\s]+alias[_\s]+of|mirror[_\s]*of|镜像别名|别名指向)\s+({FILE_REF_PATTERN})",
    re.I,
)
DUPLICATE_OF_EXPR = re.compile(
    rf"({FILE_REF_PATTERN})\s+(?:duplicate[_\s]*of|is[_\s]+a[_\s]+duplicate[_\s]+of|identical[_\s]+to|same[_\s]+as|完全重复于|副本对应)\s+({FILE_REF_PATTERN})",
    re.I,
)
SYMMETRIC_RELATION_KINDS = frozenset({
    "alias_of", "duplicate_of", "mirror_of", "same_as", "identical_to",
    "exact_duplicate", "duplicate", "alias", "mirror",
})
DIRECTED_RELATION_KINDS = frozenset({
    "", "supersedes", "replaces", "obsoletes", "derived_from", "updates", "revises", "previous_version",
})
DATA_NUM_EXPR = re.compile(r"(?<![A-Za-z0-9_])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![A-Za-z0-9_])")
SHINGLE_TOK_EXPR = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")

COLOR_UNVISITED = 0
COLOR_ACTIVE = 1
COLOR_DONE = 2


@dataclass(frozen=True, slots=True)
class DirectedLink:
    src_older: str
    dst_newer: str
    evidence_basis: str
    weight: int  # 3=explicit note/sidecar, 2=stem revision rank, 1=shared DOI revision


@dataclass(slots=True)
class LineageSummary:
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    doi_duplicates: list[dict[str, Any]] = field(default_factory=list)
    near_duplicates: list[dict[str, Any]] = field(default_factory=list)
    version_chains: list[dict[str, Any]] = field(default_factory=list)
    symmetric_relations: list[dict[str, Any]] = field(default_factory=list)
    superseded_paths: set[str] = field(default_factory=set)
    resolved_aliases: list[dict[str, Any]] = field(default_factory=list)
    missing_declared: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    dag_acyclic: bool = True
    cycles_broken: int = 0
    canonical_map: dict[str, str] = field(default_factory=dict)


class LineageGraphEngine:
    """Separates byte-level identity (SHA-256) from acyclic directed version lineage."""

    def __init__(self, inventory: CorpusInventory) -> None:
        self.inventory = inventory
        self._by_rel: dict[str, InventoryEntry] = {e.source_rel: e for e in inventory.entries}
        self._by_basename: dict[str, list[InventoryEntry]] = defaultdict(list)
        for entry in inventory.entries:
            self._by_basename[entry.filename.lower()].append(entry)

    def _resolve_ref(self, raw_ref: str) -> str | None:
        cleaned = raw_ref.strip().replace("\\", "/")
        if not cleaned:
            return None
        if cleaned in self._by_rel:
            return cleaned
        low = cleaned.lower()
        for rel in self._by_rel:
            if rel.lower() == low or rel.lower().endswith("/" + low):
                return rel
        bname = Path(cleaned).name.lower()
        matches = self._by_basename.get(bname, [])
        if matches:
            return sorted(m.source_rel for m in matches)[0]
        return None

    def _group_exact_hashes(self) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, list[str]]]:
        by_sha: dict[str, list[InventoryEntry]] = defaultdict(list)
        for ent in self.inventory.entries:
            # Strict rule: only readable, size > 0, non-truncated complete SHA-256 participate in dedup
            if ent.readable and ent.bytes_size > 0 and not ent.hash_truncated and ent.sha256:
                by_sha[ent.sha256].append(ent)

        dup_groups: list[dict[str, Any]] = []
        canon_map: dict[str, str] = {}
        canon_members: dict[str, list[str]] = {}

        for sha in sorted(by_sha):
            group = sorted(by_sha[sha], key=lambda e: e.source_rel)
            leader = group[0].source_rel
            members = [e.source_rel for e in group]
            canon_members[leader] = members
            for m in members:
                canon_map[m] = leader
            if len(group) >= 2:
                sz = group[0].bytes_size
                dup_groups.append({
                    "group_id": f"DUP-{len(dup_groups) + 1:03d}",
                    "sha256": sha,
                    "bytes": sz,
                    "canonical": leader,
                    "members": members,
                    "count": len(members),
                    "reclaimable_bytes": sz * (len(members) - 1),
                    "action": "keep_all_no_delete",
                    "policy": "keep_all_no_delete",
                })

        for ent in self.inventory.entries:
            canon_map.setdefault(ent.source_rel, ent.source_rel)
            canon_members.setdefault(ent.source_rel, [ent.source_rel])
        return dup_groups, canon_map, canon_members

    def _reconcile_aliases_and_declared(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        alias_dict: dict[str, str] = {}
        raw_aliases = self.inventory.case_obj.get("aliases")
        if isinstance(raw_aliases, dict):
            for k, v in raw_aliases.items():
                if isinstance(v, str) and v.strip():
                    alias_dict[k.strip().lower()] = v.strip()
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, str) and item.strip():
                            alias_dict[item.strip().lower()] = k.strip()
        elif isinstance(raw_aliases, list):
            for row in raw_aliases:
                if isinstance(row, dict):
                    src = str(row.get("alias") or row.get("from") or "").strip()
                    dst = str(row.get("target") or row.get("canonical") or row.get("to") or "").strip()
                    if src and dst:
                        alias_dict[src.lower()] = dst

        for ent in self.inventory.entries:
            if ent.readable and ent.extracted_text:
                for m in ALIAS_EXPR.finditer(ent.extracted_text):
                    alias_dict.setdefault(m.group(1).strip().lower(), m.group(2).strip())

        resolved: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for a_low, tgt_raw in sorted(alias_dict.items()):
            tgt_rel = self._resolve_ref(tgt_raw)
            a_rel = self._resolve_ref(a_low)
            if tgt_rel and (a_low, tgt_rel) not in seen_pairs:
                seen_pairs.add((a_low, tgt_rel))
                resolved.append({
                    "alias": a_rel or a_low,
                    "canonical_target": tgt_rel,
                    "present_on_disk": a_rel is not None,
                })

        missing: list[dict[str, Any]] = []
        raw_declared = self.inventory.case_obj.get("declared_files")
        if isinstance(raw_declared, list):
            for raw_item in raw_declared:
                if not isinstance(raw_item, str) or not raw_item.strip():
                    continue
                decl = raw_item.strip().replace("\\", "/")
                if self._resolve_ref(decl) is not None:
                    continue
                via_alias = alias_dict.get(decl.lower()) or alias_dict.get(Path(decl).name.lower())
                resolved_via = self._resolve_ref(via_alias) if via_alias else None
                if resolved_via is not None:
                    if (decl.lower(), resolved_via) not in seen_pairs:
                        seen_pairs.add((decl.lower(), resolved_via))
                        resolved.append({
                            "alias": decl,
                            "canonical_target": resolved_via,
                            "present_on_disk": False,
                            "resolved_from_declared": True,
                        })
                    continue
                missing.append({
                    "source_rel": decl,
                    "reason": "declared_but_missing",
                    "detail": "Present in case.json declared_files but absent on disk and unresolved by aliases",
                })
        return resolved, missing

    def _find_doi_and_near_duplicates(self, canon_map: dict[str, str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        doi_map: dict[str, list[InventoryEntry]] = defaultdict(list)
        for ent in self.inventory.entries:
            if ent.is_sidecar or ent.needs_quarantine or not ent.readable:
                continue
            slot = ent.metadata.get("doi")
            if slot and isinstance(slot.value, str) and slot.value.strip():
                doi_map[slot.value.strip().lower()].append(ent)

        doi_groups: list[dict[str, Any]] = []
        for dval in sorted(doi_map):
            grp = sorted(doi_map[dval], key=lambda e: e.source_rel)
            if len(grp) < 2:
                continue
            distinct = {e.sha256 for e in grp if e.sha256}
            doi_groups.append({
                "doi": dval,
                "members": [e.source_rel for e in grp],
                "distinct_hashes": len(distinct),
                "relation": "exact_duplicate" if len(distinct) == 1 else "shared_doi_versions",
            })

        shingle_sets: dict[str, set[str]] = {}
        for ent in self.inventory.entries:
            if not ent.readable or ent.is_sidecar or ent.needs_quarantine or len(ent.extracted_text) < 40:
                continue
            toks = SHINGLE_TOK_EXPR.findall(ent.extracted_text.lower())
            if len(toks) >= 8:
                shingle_sets[ent.source_rel] = {f"{toks[i]}|{toks[i+1]}|{toks[i+2]}" for i in range(len(toks) - 2)}

        near_list: list[dict[str, Any]] = []
        keys = sorted(shingle_sets)
        for idx, ra in enumerate(keys):
            sa = shingle_sets[ra]
            for rb in keys[idx + 1 :]:
                if canon_map.get(ra) == canon_map.get(rb):
                    continue
                sb = shingle_sets[rb]
                denom = len(sa | sb)
                if denom == 0:
                    continue
                sim = len(sa & sb) / denom
                if sim >= 0.55:
                    near_list.append({
                        "pair": [ra, rb],
                        "jaccard": round(sim, 4),
                        "sha256_pair": [self._by_rel[ra].sha256, self._by_rel[rb].sha256],
                    })
        return doi_groups, near_list

    def _gather_lineage_edges(
        self,
        canon_map: dict[str, str],
        duplicates: list[dict[str, Any]],
        resolved_aliases: list[dict[str, Any]],
    ) -> tuple[list[DirectedLink], list[dict[str, Any]], list[dict[str, Any]]]:
        links: dict[tuple[str, str], DirectedLink] = {}
        conflicts: list[dict[str, Any]] = []
        sym_records: list[dict[str, Any]] = []
        sym_seen: set[tuple[str, str, str]] = set()
        sym_pairs: set[frozenset[str]] = set()

        def _record_symmetric(a_rel: str, b_rel: str, relation: str, basis: str) -> None:
            if not a_rel or not b_rel or a_rel == b_rel:
                return
            lo, hi = sorted((a_rel, b_rel))
            key = (relation, lo, hi)
            sym_pairs.add(frozenset({a_rel, b_rel}))
            sym_pairs.add(frozenset({canon_map.get(a_rel, a_rel), canon_map.get(b_rel, b_rel)}))
            if key not in sym_seen:
                sym_seen.add(key)
                sym_records.append({
                    "relation": relation,
                    "members": [lo, hi],
                    "symmetric": True,
                    "excluded_from_directed_dag": True,
                    "basis": basis,
                })

        for g in duplicates:
            members = g.get("members") or []
            if len(members) >= 2:
                leader = members[0]
                for other in members[1:]:
                    _record_symmetric(leader, other, "duplicate_of", f"exact_sha256:{g['group_id']}")

        for al in resolved_aliases:
            a_ref = str(al.get("alias") or "")
            t_ref = str(al.get("canonical_target") or "")
            a_res = self._resolve_ref(a_ref)
            if a_res and t_ref:
                _record_symmetric(a_res, t_ref, "alias_of", "declared_alias")

        def _put(old_rel: str, new_rel: str, basis: str, weight: int) -> None:
            u = canon_map.get(old_rel, old_rel)
            v = canon_map.get(new_rel, new_rel)
            if u == v:
                return
            if frozenset({old_rel, new_rel}) in sym_pairs or frozenset({u, v}) in sym_pairs:
                return
            if self._by_rel[u].is_sidecar or self._by_rel[v].is_sidecar:
                return
            existing = links.get((u, v))
            if existing is None or weight > existing.weight:
                links[(u, v)] = DirectedLink(src_older=u, dst_newer=v, evidence_basis=basis, weight=weight)

        # Harvest all symmetric relations BEFORE constructing directed edges so aliases/duplicates never create false cycles
        text_sources: list[tuple[str, str]] = []
        directed_json_notes: list[tuple[str, str, str]] = []
        for field_key in ("administrative_notes", "version_notes", "notes", "relations", "lineage_relations"):
            raw = self.inventory.case_obj.get(field_key)
            if isinstance(raw, str) and raw.strip():
                text_sources.append((f"case.json:{field_key}", raw))
            elif isinstance(raw, list):
                for item in raw:
                    if isinstance(item, str) and item.strip():
                        text_sources.append((f"case.json:{field_key}", item))
                    elif isinstance(item, dict):
                        rel_kind = str(item.get("relation") or item.get("type") or item.get("edge_type") or "").strip().lower()
                        if rel_kind in SYMMETRIC_RELATION_KINDS:
                            lhs = item.get("from") or item.get("source") or item.get("alias") or item.get("a") or item.get("file")
                            rhs = item.get("to") or item.get("target") or item.get("canonical") or item.get("b") or item.get("other")
                            if isinstance(lhs, str) and isinstance(rhs, str):
                                lr = self._resolve_ref(lhs)
                                rr = self._resolve_ref(rhs)
                                if lr and rr:
                                    _record_symmetric(lr, rr, rel_kind, f"case.json:{field_key}")
                            continue
                        if rel_kind in DIRECTED_RELATION_KINDS:
                            sup = item.get("supersedes") or item.get("replaces") or item.get("derived_from") or item.get("from")
                            cur = item.get("file") or item.get("current") or item.get("to") or item.get("newer")
                            if isinstance(sup, str) and isinstance(cur, str):
                                u_r = self._resolve_ref(sup)
                                v_r = self._resolve_ref(cur)
                                if u_r and v_r:
                                    directed_json_notes.append((u_r, v_r, f"administrative_note_json:{rel_kind or 'supersedes'}"))
                        if isinstance(item.get("note"), str):
                            text_sources.append((f"case.json:{field_key}", item["note"]))

        if self.inventory.task_text:
            text_sources.append(("task.md", self.inventory.task_text))

        for ent in self.inventory.entries:
            if ent.readable and ent.extracted_text and not ent.needs_quarantine:
                text_sources.append((ent.source_rel, ent.extracted_text))
            if ent.is_sidecar:
                continue
            for sym_kind, sym_ref in ent.declared_symmetric:
                s_r = self._resolve_ref(sym_ref)
                if s_r:
                    _record_symmetric(ent.source_rel, s_r, sym_kind, "sidecar_symmetric")

        for origin, content in text_sources:
            for m in ALIAS_EXPR.finditer(content):
                a_r = self._resolve_ref(m.group(1))
                b_r = self._resolve_ref(m.group(2))
                if a_r and b_r:
                    _record_symmetric(a_r, b_r, "alias_of", f"explicit_symmetric:{origin}")
            for m in DUPLICATE_OF_EXPR.finditer(content):
                a_r = self._resolve_ref(m.group(1))
                b_r = self._resolve_ref(m.group(2))
                if a_r and b_r:
                    _record_symmetric(a_r, b_r, "duplicate_of", f"explicit_symmetric:{origin}")

        # Tier 3 (highest): explicit directed supersedes / derived_from edges (symmetric pairs excluded)
        for u_r, v_r, basis_lbl in directed_json_notes:
            _put(u_r, v_r, basis_lbl, 3)

        for ent in self.inventory.entries:
            if ent.is_sidecar:
                continue
            for sup_ref in ent.declared_supersedes:
                u_r = self._resolve_ref(sup_ref)
                if u_r:
                    _put(u_r, ent.source_rel, "sidecar_supersedes", 3)

        for origin, content in text_sources:
            for m in EDGE_FWD_EXPR.finditer(content):
                n_r = self._resolve_ref(m.group(1))
                o_r = self._resolve_ref(m.group(2))
                if o_r and n_r:
                    _put(o_r, n_r, f"explicit_note:{origin}", 3)
            for m in EDGE_REV_EXPR.finditer(content):
                o_r = self._resolve_ref(m.group(1))
                n_r = self._resolve_ref(m.group(2))
                if o_r and n_r:
                    _put(o_r, n_r, f"explicit_note:{origin}", 3)

        # Tier 2: stem_key + ext 5-condition rule (incl. same-directory case/NFC-only exception)
        stem_buckets: dict[tuple[str, str], list[InventoryEntry]] = defaultdict(list)
        eligible_canons: set[str] = set()
        for ent in self.inventory.entries:
            if ent.is_sidecar or ent.needs_quarantine or not ent.readable or ent.hash_truncated:
                continue
            c = canon_map.get(ent.source_rel, ent.source_rel)
            if c != ent.source_rel or c in eligible_canons:
                continue
            eligible_canons.add(c)
            stem_buckets[(ent.stem_key, ent.ext)].append(ent)

        for (skey, ext), grp in sorted(stem_buckets.items()):
            if len(grp) < 2:
                continue
            has_marker = any(e.revision_marker is not None for e in grp)
            parent_dirs = {Path(e.source_rel).parent.as_posix() for e in grp}
            # Same-dir case/NFC-only exception (all members in one dir, casefold+NFC identical filename)
            folded_names = {unicodedata.normalize("NFC", e.filename).casefold() for e in grp}
            same_dir_case_nfc_only = (len(parent_dirs) == 1 and len(folded_names) == 1)

            if not has_marker and not same_dir_case_nfc_only:
                if len(parent_dirs) >= 2:
                    conflicts.append({
                        "type": "stem_ambiguity",
                        "stem_key": skey,
                        "ext": ext,
                        "members": sorted(e.source_rel for e in grp),
                        "resolution": "kept_distinct_with_sha8_disambiguation_no_inferred_version",
                        "silent_overwrite": False,
                    })
                continue

            ordered = sorted(grp, key=lambda e: (e.revision_rank, e.mtime_ns, e.source_rel))
            basis_tag = "same_dir_case_nfc_variant" if (same_dir_case_nfc_only and not has_marker) else "stem_revision_rank"
            for prev_e, next_e in zip(ordered, ordered[1:]):
                if same_dir_case_nfc_only or prev_e.revision_rank != next_e.revision_rank or prev_e.revision_marker != next_e.revision_marker:
                    _put(prev_e.source_rel, next_e.source_rel, basis_tag, 2)

        # Tier 1: shared DOI among manuscript files with explicit revision markers
        doc_exts = {".md", ".pdf", ".docx", ".doc", ".tex", ".txt", ".rtf"}
        doi_buckets: dict[str, list[InventoryEntry]] = defaultdict(list)
        for c in sorted(eligible_canons):
            ent = self._by_rel[c]
            if ent.category not in {"papers", "documents"} or ent.ext not in doc_exts:
                continue
            slot = ent.metadata.get("doi")
            if slot and isinstance(slot.value, str) and slot.value.strip():
                doi_buckets[slot.value.strip().lower()].append(ent)

        for _, grp in sorted(doi_buckets.items()):
            if len(grp) < 2 or all(e.revision_marker is None for e in grp):
                continue
            ordered = sorted(grp, key=lambda e: (e.revision_rank, e.mtime_ns, e.source_rel))
            for prev_e, next_e in zip(ordered, ordered[1:]):
                if prev_e.revision_rank < next_e.revision_rank:
                    _put(prev_e.source_rel, next_e.source_rel, "shared_doi_revision", 1)

        return list(links.values()), conflicts, sym_records

    @staticmethod
    def _enforce_acyclic_dag(
        nodes: list[str],
        links: list[DirectedLink],
        ranks: dict[str, tuple[int, int, int]] | None = None,
    ) -> tuple[list[DirectedLink], list[dict[str, Any]], list[str], bool]:
        active_edges: dict[tuple[str, str], DirectedLink] = {(lk.src_older, lk.dst_newer): lk for lk in links}
        cycle_conflicts: list[dict[str, Any]] = []

        while True:
            adj: dict[str, list[str]] = {n: [] for n in nodes}
            for u, v in sorted(active_edges):
                adj[u].append(v)

            state: dict[str, int] = {n: COLOR_UNVISITED for n in nodes}
            pred: dict[str, str | None] = {}
            cycle_edges: list[tuple[str, str]] = []

            def _dfs(u: str) -> bool:
                state[u] = COLOR_ACTIVE
                for v in adj[u]:
                    if state[v] == COLOR_UNVISITED:
                        pred[v] = u
                        if _dfs(v):
                            return True
                    elif state[v] == COLOR_ACTIVE:
                        ring: list[tuple[str, str]] = [(u, v)]
                        cur = u
                        while cur != v and pred.get(cur) is not None:
                            p = pred[cur]
                            assert p is not None
                            ring.append((p, cur))
                            cur = p
                        cycle_edges.extend(ring)
                        return True
                state[u] = COLOR_DONE
                return False

            found = False
            for n in sorted(nodes):
                if state[n] == COLOR_UNVISITED:
                    pred[n] = None
                    if _dfs(n):
                        found = True
                        break
            if not found:
                break

            rank_map = ranks or {}
            weakest = min(
                cycle_edges,
                key=lambda e: (
                    active_edges[e].weight,
                    0 if rank_map.get(e[0], (0, 0, 0)) > rank_map.get(e[1], (0, 0, 0)) else 1,
                    -1 if e[0] > e[1] else 0,
                    e[0],
                    e[1],
                ),
            )
            dropped = active_edges.pop(weakest)
            cycle_conflicts.append({
                "type": "version_dag_cycle_broken",
                "cycle_nodes": sorted({x for pair in cycle_edges for x in pair}),
                "dropped_edge": [dropped.src_older, dropped.dst_newer],
                "dropped_basis": dropped.evidence_basis,
                "resolution": "deterministic_3color_dfs_back_edge_removal",
                "silent_overwrite": False,
            })

        indeg: dict[str, int] = {n: 0 for n in nodes}
        final_adj: dict[str, list[str]] = {n: [] for n in nodes}
        for u, v in sorted(active_edges):
            final_adj[u].append(v)
            indeg[v] += 1

        pq = [n for n in sorted(nodes) if indeg[n] == 0]
        heapq.heapify(pq)
        topo: list[str] = []
        while pq:
            cur = heapq.heappop(pq)
            topo.append(cur)
            for nxt in final_adj[cur]:
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    heapq.heappush(pq, nxt)

        acyclic = len(topo) == len(nodes)
        clean_links = sorted(active_edges.values(), key=lambda lk: (lk.src_older, lk.dst_newer))
        return clean_links, cycle_conflicts, topo, acyclic

    def _edge_diff_evidence(self, older_rel: str, newer_rel: str) -> dict[str, Any]:
        old_e = self._by_rel[older_rel]
        new_e = self._by_rel[newer_rel]
        info: dict[str, Any] = {
            "bytes_delta": new_e.bytes_size - old_e.bytes_size,
            "sha256_changed": old_e.sha256 != new_e.sha256,
        }
        if old_e.extracted_text and new_e.extracted_text:
            added = 0
            removed = 0
            for ln in difflib.unified_diff(old_e.extracted_text.splitlines(), new_e.extracted_text.splitlines(), n=0):
                if ln.startswith(("+++", "---", "@@")):
                    continue
                if ln.startswith("+"):
                    added += 1
                elif ln.startswith("-"):
                    removed += 1
            old_nums = set(DATA_NUM_EXPR.findall(old_e.extracted_text))
            new_nums = set(DATA_NUM_EXPR.findall(new_e.extracted_text))
            info["lines_added"] = added
            info["lines_removed"] = removed
            info["numeric_changes"] = {
                "added": sorted(new_nums - old_nums)[:12],
                "removed": sorted(old_nums - new_nums)[:12],
            }
        return info

    def solve(self) -> LineageSummary:
        duplicates, canon_map, canon_members = self._group_exact_hashes()
        resolved_aliases, missing_declared = self._reconcile_aliases_and_declared()
        doi_dups, near_dups = self._find_doi_and_near_duplicates(canon_map)
        raw_links, stem_conflicts, sym_relations = self._gather_lineage_edges(canon_map, duplicates, resolved_aliases)

        graph_nodes = sorted({lk.src_older for lk in raw_links} | {lk.dst_newer for lk in raw_links})
        rank_lookup = {e.source_rel: e.revision_rank for e in self.inventory.entries}
        clean_links, cycle_conflicts, topo, acyclic = self._enforce_acyclic_dag(graph_nodes, raw_links, ranks=rank_lookup)

        undirected: dict[str, set[str]] = defaultdict(set)
        for lk in clean_links:
            undirected[lk.src_older].add(lk.dst_newer)
            undirected[lk.dst_newer].add(lk.src_older)

        topo_idx = {n: i for i, n in enumerate(topo)}
        visited: set[str] = set()
        chains: list[dict[str, Any]] = []
        superseded_all: set[str] = set()

        for seed in sorted(graph_nodes):
            if seed in visited:
                continue
            comp: list[str] = []
            stack = [seed]
            visited.add(seed)
            while stack:
                node = stack.pop()
                comp.append(node)
                for nb in sorted(undirected[node]):
                    if nb not in visited:
                        visited.add(nb)
                        stack.append(nb)
            comp.sort(key=lambda n: (topo_idx.get(n, 0), n))
            comp_set = set(comp)
            comp_edges = [lk for lk in clean_links if lk.src_older in comp_set and lk.dst_newer in comp_set]
            sinks = [n for n in comp if not any(lk.src_older == n for lk in comp_edges)]
            current_head = sinks[-1] if sinks else comp[-1]
            older_nodes = [n for n in comp if n != current_head]
            for old_n in older_nodes:
                for member_path in canon_members.get(old_n, [old_n]):
                    superseded_all.add(member_path)

            edge_rows = [
                {
                    "from": lk.src_older,
                    "to": lk.dst_newer,
                    "basis": lk.evidence_basis,
                    **self._edge_diff_evidence(lk.src_older, lk.dst_newer),
                }
                for lk in comp_edges
            ]
            mirrors = {n: canon_members[n] for n in comp if len(canon_members.get(n, [])) > 1}
            distinct_shas = len({self._by_rel[n].sha256 for n in comp if self._by_rel[n].sha256})
            chains.append({
                "chain_id": f"VER-{len(chains) + 1:03d}",
                "stem_key": self._by_rel[current_head].stem_key,
                "ext": self._by_rel[current_head].ext,
                "members": comp,
                "current": current_head,
                "current_sha256": self._by_rel[current_head].sha256,
                "superseded": older_nodes,
                "distinct_sha256": distinct_shas,
                "exact_mirrors": mirrors,
                "edges": edge_rows,
                "dag_acyclic": acyclic,
                "diff_basis": "sha256/bytes/mtime and line/numeric diff; semantic review recommended",
            })

        return LineageSummary(
            duplicates=duplicates,
            doi_duplicates=doi_dups,
            near_duplicates=near_dups,
            version_chains=chains,
            symmetric_relations=sym_relations,
            superseded_paths=superseded_all,
            resolved_aliases=resolved_aliases,
            missing_declared=missing_declared,
            conflicts=stem_conflicts + cycle_conflicts,
            dag_acyclic=acyclic,
            cycles_broken=len(cycle_conflicts),
            canonical_map=canon_map,
        )
