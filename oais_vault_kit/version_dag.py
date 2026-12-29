"""Exact/near-duplicate grouping, alias resolution, and 3-color DFS + Kahn DAG version solver."""
from __future__ import annotations

import difflib
import heapq
import re
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .sip_scanner import FileAuditRecord, ScanBundle

FILENAME_TOKEN_RE = r"[A-Za-z0-9_\-\u4e00-\u9fff][A-Za-z0-9_.\-\u4e00-\u9fff]*\.[A-Za-z0-9]{1,8}"
SUPERSEDES_RE = re.compile(
    rf"({FILENAME_TOKEN_RE})\s+(?:supersedes|replaces|obsoletes|替代|取代)\s+({FILENAME_TOKEN_RE})",
    re.I,
)
SUPERSEDED_BY_RE = re.compile(
    rf"({FILENAME_TOKEN_RE})\s+(?:superseded[_\s]+by|replaced[_\s]+by|被替代于|由.+替代)\s+({FILENAME_TOKEN_RE})",
    re.I,
)
ALIAS_NOTE_RE = re.compile(
    rf"({FILENAME_TOKEN_RE})\s+(?:alias[_\s]*of|is[_\s]+an?[_\s]+alias[_\s]+of|mirror[_\s]*of|镜像别名|别名指向)\s+({FILENAME_TOKEN_RE})",
    re.I,
)
NUM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?![A-Za-z0-9_])")
SHINGLE_WORD_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")


class NodeVisitColor(Enum):
    WHITE = 0
    GRAY = 1
    BLACK = 2


@dataclass(frozen=True, slots=True)
class LineageEdge:
    older: str
    newer: str
    basis: str
    priority: int  # 3=explicit note/sidecar, 2=stem revision rank, 1=doi revision


@dataclass(slots=True)
class LineageReport:
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    doi_duplicates: list[dict[str, Any]] = field(default_factory=list)
    near_duplicates: list[dict[str, Any]] = field(default_factory=list)
    version_chains: list[dict[str, Any]] = field(default_factory=list)
    superseded_rels: set[str] = field(default_factory=set)
    aliases_resolved: list[dict[str, Any]] = field(default_factory=list)
    declared_missing: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    dag_acyclic: bool = True
    cycles_broken: int = 0
    canonical_by_rel: dict[str, str] = field(default_factory=dict)


class LineageDagSolver:
    """Decouples content identity (SHA-256) from acyclic directed version evolution."""

    def __init__(self, bundle: ScanBundle) -> None:
        self.bundle = bundle
        self.by_rel: dict[str, FileAuditRecord] = {r.source_rel: r for r in bundle.records}
        self.by_name: dict[str, list[FileAuditRecord]] = defaultdict(list)
        for rec in bundle.records:
            self.by_name[rec.filename.lower()].append(rec)

    def _lookup_rel(self, ref: str) -> str | None:
        token = ref.strip().replace("\\", "/")
        if not token:
            return None
        if token in self.by_rel:
            return token
        low = token.lower()
        for rel in self.by_rel:
            if rel.lower() == low or rel.lower().endswith("/" + low):
                return rel
        base = Path(token).name.lower()
        hits = self.by_name.get(base, [])
        if len(hits) == 1:
            return hits[0].source_rel
        if len(hits) > 1:
            return sorted(h.source_rel for h in hits)[0]
        return None

    def _build_exact_duplicates(self) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, list[str]]]:
        buckets: dict[str, list[FileAuditRecord]] = defaultdict(list)
        for rec in self.bundle.records:
            if rec.readable and rec.bytes_size > 0 and not rec.hash_truncated and rec.sha256:
                buckets[rec.sha256].append(rec)

        groups: list[dict[str, Any]] = []
        canonical_map: dict[str, str] = {}
        members_by_canon: dict[str, list[str]] = {}

        for sha in sorted(buckets):
            recs = sorted(buckets[sha], key=lambda r: r.source_rel)
            canon = recs[0].source_rel
            members = [r.source_rel for r in recs]
            members_by_canon[canon] = members
            for m in members:
                canonical_map[m] = canon
            if len(recs) >= 2:
                groups.append(
                    {
                        "group_id": f"DUP-{len(groups) + 1:03d}",
                        "sha256": sha,
                        "bytes": recs[0].bytes_size,
                        "canonical": canon,
                        "members": members,
                        "count": len(members),
                        "policy": "keep_all_no_delete",
                    }
                )
        for rec in self.bundle.records:
            canonical_map.setdefault(rec.source_rel, rec.source_rel)
            members_by_canon.setdefault(rec.source_rel, [rec.source_rel])
        return groups, canonical_map, members_by_canon

    def _resolve_aliases_and_declared(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
        alias_map: dict[str, str] = {}
        raw_aliases = self.bundle.case_data.get("aliases")
        if isinstance(raw_aliases, dict):
            for k, v in raw_aliases.items():
                if isinstance(v, str):
                    alias_map[k.strip().lower()] = v.strip()
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, str) and item.strip():
                            alias_map[item.strip().lower()] = k.strip()
        elif isinstance(raw_aliases, list):
            for entry in raw_aliases:
                if isinstance(entry, dict):
                    a = str(entry.get("alias") or entry.get("from") or "").strip()
                    t = str(entry.get("target") or entry.get("canonical") or entry.get("to") or "").strip()
                    if a and t:
                        alias_map[a.lower()] = t

        for rec in self.bundle.records:
            if rec.readable and rec.extracted_text:
                for m in ALIAS_NOTE_RE.finditer(rec.extracted_text):
                    alias_map.setdefault(m.group(1).strip().lower(), m.group(2).strip())

        resolved_aliases: list[dict[str, Any]] = []
        seen_alias_pairs: set[tuple[str, str]] = set()
        for a_low, target_raw in sorted(alias_map.items()):
            target_rel = self._lookup_rel(target_raw)
            alias_rel = self._lookup_rel(a_low)
            if target_rel and (a_low, target_rel) not in seen_alias_pairs:
                seen_alias_pairs.add((a_low, target_rel))
                resolved_aliases.append(
                    {
                        "alias": alias_rel or a_low,
                        "canonical_target": target_rel,
                        "present_on_disk": alias_rel is not None,
                    }
                )

        declared_missing: list[dict[str, Any]] = []
        raw_declared = self.bundle.case_data.get("declared_files")
        if isinstance(raw_declared, list):
            for item in raw_declared:
                if not isinstance(item, str) or not item.strip():
                    continue
                decl = item.strip().replace("\\", "/")
                if self._lookup_rel(decl) is not None:
                    continue
                alias_target = alias_map.get(decl.lower()) or alias_map.get(Path(decl).name.lower())
                if alias_target and self._lookup_rel(alias_target) is not None:
                    resolved_rel = self._lookup_rel(alias_target)
                    if resolved_rel and (decl.lower(), resolved_rel) not in seen_alias_pairs:
                        seen_alias_pairs.add((decl.lower(), resolved_rel))
                        resolved_aliases.append(
                            {
                                "alias": decl,
                                "canonical_target": resolved_rel,
                                "present_on_disk": False,
                                "resolved_from_declared": True,
                            }
                        )
                    continue
                declared_missing.append(
                    {
                        "source_rel": decl,
                        "reason": "declared_but_missing",
                        "detail": "Listed in declared_files but absent on disk and unresolved by aliases",
                    }
                )
        return resolved_aliases, declared_missing, alias_map

    def _build_doi_and_near_duplicates(self, canonical_map: dict[str, str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        doi_buckets: dict[str, list[FileAuditRecord]] = defaultdict(list)
        for rec in self.bundle.records:
            if rec.is_sidecar or rec.is_quarantined or not rec.readable:
                continue
            slot = rec.metadata.get("doi")
            if slot and isinstance(slot.value, str) and slot.value.strip():
                doi_buckets[slot.value.strip().lower()].append(rec)

        doi_groups: list[dict[str, Any]] = []
        for doi_val in sorted(doi_buckets):
            recs = sorted(doi_buckets[doi_val], key=lambda r: r.source_rel)
            if len(recs) < 2:
                continue
            unique_shas = {r.sha256 for r in recs if r.sha256}
            doi_groups.append(
                {
                    "doi": doi_val,
                    "members": [r.source_rel for r in recs],
                    "distinct_hashes": len(unique_shas),
                    "relation": "exact_duplicate" if len(unique_shas) == 1 else "shared_doi_versions",
                }
            )

        text_recs = [
            r
            for r in self.bundle.records
            if r.readable and not r.is_sidecar and not r.is_quarantined and len(r.extracted_text) >= 40
        ]
        shingles: dict[str, set[str]] = {}
        for rec in text_recs:
            toks = SHINGLE_WORD_RE.findall(rec.extracted_text.lower())
            if len(toks) >= 8:
                shingles[rec.source_rel] = {f"{toks[i]}|{toks[i+1]}|{toks[i+2]}" for i in range(len(toks) - 2)}

        near_groups: list[dict[str, Any]] = []
        rels = sorted(shingles)
        for idx, rel_a in enumerate(rels):
            set_a = shingles[rel_a]
            for rel_b in rels[idx + 1 :]:
                if canonical_map.get(rel_a) == canonical_map.get(rel_b):
                    continue
                set_b = shingles[rel_b]
                union = len(set_a | set_b)
                if union == 0:
                    continue
                jac = len(set_a & set_b) / union
                if jac >= 0.55:
                    near_groups.append(
                        {
                            "pair": [rel_a, rel_b],
                            "jaccard": round(jac, 4),
                            "sha256_pair": [self.by_rel[rel_a].sha256, self.by_rel[rel_b].sha256],
                        }
                    )
        return doi_groups, near_groups

    def _collect_candidate_edges(
        self,
        canonical_map: dict[str, str],
    ) -> tuple[list[LineageEdge], list[dict[str, Any]]]:
        edges: dict[tuple[str, str], LineageEdge] = {}
        conflicts: list[dict[str, Any]] = []

        def _add_edge(older_raw: str, newer_raw: str, basis: str, priority: int) -> None:
            u = canonical_map.get(older_raw, older_raw)
            v = canonical_map.get(newer_raw, newer_raw)
            if u == v:
                return
            key = (u, v)
            prev = edges.get(key)
            if prev is None or priority > prev.priority:
                edges[key] = LineageEdge(older=u, newer=v, basis=basis, priority=priority)

        # 1. Explicit administrative_notes in case.json and corpus documents
        note_texts: list[tuple[str, str]] = []
        for field_name in ("administrative_notes", "version_notes", "notes"):
            raw = self.bundle.case_data.get(field_name)
            if isinstance(raw, str) and raw.strip():
                note_texts.append((f"case.json:{field_name}", raw))
            elif isinstance(raw, list):
                for item in raw:
                    if isinstance(item, str) and item.strip():
                        note_texts.append((f"case.json:{field_name}", item))
                    elif isinstance(item, dict):
                        sup = item.get("supersedes") or item.get("replaces") or item.get("from")
                        cur = item.get("file") or item.get("current") or item.get("to") or item.get("newer")
                        if isinstance(sup, str) and isinstance(cur, str):
                            u_rel = self._lookup_rel(sup)
                            v_rel = self._lookup_rel(cur)
                            if u_rel and v_rel:
                                _add_edge(u_rel, v_rel, "administrative_note_json", 3)
                        elif isinstance(item.get("note"), str):
                            note_texts.append((f"case.json:{field_name}", item["note"]))
        if self.bundle.task_text:
            note_texts.append(("task.md", self.bundle.task_text))
        for rec in self.bundle.records:
            if rec.readable and rec.extracted_text and not rec.is_quarantined:
                note_texts.append((rec.source_rel, rec.extracted_text))
            for sup_ref in rec.declared_supersedes:
                u_rel = self._lookup_rel(sup_ref)
                if u_rel:
                    _add_edge(u_rel, rec.source_rel, "sidecar_supersedes", 3)

        for src_label, blob in note_texts:
            for m in SUPERSEDES_RE.finditer(blob):
                newer_rel = self._lookup_rel(m.group(1))
                older_rel = self._lookup_rel(m.group(2))
                if older_rel and newer_rel:
                    _add_edge(older_rel, newer_rel, f"explicit_note:{src_label}", 3)
            for m in SUPERSEDED_BY_RE.finditer(blob):
                older_rel = self._lookup_rel(m.group(1))
                newer_rel = self._lookup_rel(m.group(2))
                if older_rel and newer_rel:
                    _add_edge(older_rel, newer_rel, f"explicit_note:{src_label}", 3)

        # 2. Stem + revision rank grouping (only canonical representatives of non-quarantined, non-sidecar files)
        by_stem: dict[tuple[str, str], list[FileAuditRecord]] = defaultdict(list)
        seen_canons: set[str] = set()
        for rec in self.bundle.records:
            if rec.is_sidecar or rec.is_quarantined or not rec.readable or rec.hash_truncated:
                continue
            canon = canonical_map.get(rec.source_rel, rec.source_rel)
            if canon != rec.source_rel or canon in seen_canons:
                continue
            seen_canons.add(canon)
            by_stem[(rec.stem_key, rec.ext)].append(rec)

        for (stem_key, _ext), grp in sorted(by_stem.items()):
            if len(grp) < 2:
                continue
            marked = [r for r in grp if r.rev_label is not None]
            if not marked:
                parent_dirs = {Path(r.source_rel).parent.as_posix() for r in grp}
                if len(parent_dirs) >= 2:
                    conflicts.append(
                        {
                            "type": "stem_ambiguity",
                            "stem_key": stem_key,
                            "items": sorted(r.source_rel for r in grp),
                            "resolution": "no_inferred_version_edge_kept_distinct",
                            "silent_overwrite": False,
                        }
                    )
                continue
            ordered = sorted(grp, key=lambda r: (r.rev_rank, r.mtime_ns, r.source_rel))
            for prev_r, next_r in zip(ordered, ordered[1:]):
                if prev_r.rev_rank != next_r.rev_rank or prev_r.rev_label != next_r.rev_label:
                    _add_edge(prev_r.source_rel, next_r.source_rel, "stem_revision_rank", 2)

        # 3. Shared DOI version linking ONLY among manuscript/document files (never bibliography/sidecar/data)
        manuscript_exts = {".md", ".pdf", ".docx", ".doc", ".tex", ".txt", ".rtf"}
        doi_map: dict[str, list[FileAuditRecord]] = defaultdict(list)
        for canon in sorted(seen_canons):
            rec = self.by_rel[canon]
            if rec.category not in {"papers", "documents"} or rec.ext not in manuscript_exts:
                continue
            slot = rec.metadata.get("doi")
            if slot and isinstance(slot.value, str) and slot.value.strip():
                doi_map[slot.value.strip().lower()].append(rec)
        for _doi, grp in sorted(doi_map.items()):
            if len(grp) < 2:
                continue
            if all(r.rev_label is None for r in grp):
                continue
            ordered = sorted(grp, key=lambda r: (r.rev_rank, r.mtime_ns, r.source_rel))
            for prev_r, next_r in zip(ordered, ordered[1:]):
                if prev_r.rev_rank < next_r.rev_rank:
                    _add_edge(prev_r.source_rel, next_r.source_rel, "shared_doi_revision", 1)

        return list(edges.values()), conflicts

    @staticmethod
    def _detect_and_break_cycles(
        nodes: list[str],
        edges: list[LineageEdge],
    ) -> tuple[list[LineageEdge], list[dict[str, Any]], list[str], bool]:
        edge_map: dict[tuple[str, str], LineageEdge] = {(e.older, e.newer): e for e in edges}
        broken_conflicts: list[dict[str, Any]] = []

        while True:
            adj: dict[str, list[str]] = {n: [] for n in nodes}
            for u, v in sorted(edge_map):
                adj[u].append(v)

            color: dict[str, NodeVisitColor] = {n: NodeVisitColor.WHITE for n in nodes}
            parent: dict[str, str | None] = {}
            found_cycle_edges: list[tuple[str, str]] = []

            def _dfs(u: str) -> bool:
                color[u] = NodeVisitColor.GRAY
                for v in adj[u]:
                    match color[v]:
                        case NodeVisitColor.WHITE:
                            parent[v] = u
                            if _dfs(v):
                                return True
                        case NodeVisitColor.GRAY:
                            cycle: list[tuple[str, str]] = [(u, v)]
                            cur = u
                            while cur != v and cur in parent and parent[cur] is not None:
                                prev = parent[cur]
                                cycle.append((prev, cur))
                                cur = prev
                            found_cycle_edges.extend(cycle)
                            return True
                        case NodeVisitColor.BLACK:
                            continue
                color[u] = NodeVisitColor.BLACK
                return False

            has_cycle = False
            for n in sorted(nodes):
                if color[n] == NodeVisitColor.WHITE:
                    parent[n] = None
                    if _dfs(n):
                        has_cycle = True
                        break

            if not has_cycle:
                break

            # Break weakest priority edge in cycle (ties broken by lexicographically largest edge)
            drop_key = min(
                found_cycle_edges,
                key=lambda k: (edge_map[k].priority, (-1 if k[0] > k[1] else 0), k[0], k[1]),
            )
            dropped = edge_map.pop(drop_key)
            cycle_nodes = sorted({x for pair in found_cycle_edges for x in pair})
            broken_conflicts.append(
                {
                    "type": "version_dag_cycle_broken",
                    "cycle_nodes": cycle_nodes,
                    "dropped_edge": [dropped.older, dropped.newer],
                    "dropped_basis": dropped.basis,
                    "resolution": "deterministic_3color_dfs_back_edge_removal",
                    "silent_overwrite": False,
                }
            )

        # Kahn's topological sort with min-heap for deterministic ordering
        indeg: dict[str, int] = {n: 0 for n in nodes}
        adj_final: dict[str, list[str]] = {n: [] for n in nodes}
        for u, v in sorted(edge_map):
            adj_final[u].append(v)
            indeg[v] += 1

        heap: list[str] = [n for n in sorted(nodes) if indeg[n] == 0]
        heapq.heapify(heap)
        topo: list[str] = []
        while heap:
            cur = heapq.heappop(heap)
            topo.append(cur)
            for nxt in adj_final[cur]:
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    heapq.heappush(heap, nxt)

        acyclic = len(topo) == len(nodes)
        return sorted(edge_map.values(), key=lambda e: (e.older, e.newer)), broken_conflicts, topo, acyclic

    def _compute_edge_diff(self, older_rel: str, newer_rel: str) -> dict[str, Any]:
        old_r = self.by_rel[older_rel]
        new_r = self.by_rel[newer_rel]
        diff_info: dict[str, Any] = {
            "bytes_delta": new_r.bytes_size - old_r.bytes_size,
            "sha256_changed": old_r.sha256 != new_r.sha256,
        }
        if old_r.extracted_text and new_r.extracted_text:
            old_lines = old_r.extracted_text.splitlines()
            new_lines = new_r.extracted_text.splitlines()
            added = 0
            removed = 0
            for tag_line in difflib.unified_diff(old_lines, new_lines, n=0):
                if tag_line.startswith("+++") or tag_line.startswith("---") or tag_line.startswith("@@"):
                    continue
                if tag_line.startswith("+"):
                    added += 1
                elif tag_line.startswith("-"):
                    removed += 1
            old_nums = set(NUM_TOKEN_RE.findall(old_r.extracted_text))
            new_nums = set(NUM_TOKEN_RE.findall(new_r.extracted_text))
            diff_info["lines_added"] = added
            diff_info["lines_removed"] = removed
            diff_info["numeric_changes"] = {
                "added": sorted(new_nums - old_nums)[:12],
                "removed": sorted(old_nums - new_nums)[:12],
            }
        return diff_info

    def solve(self) -> LineageReport:
        duplicates, canonical_map, members_by_canon = self._build_exact_duplicates()
        aliases_resolved, declared_missing, _ = self._resolve_aliases_and_declared()
        doi_dups, near_dups = self._build_doi_and_near_duplicates(canonical_map)
        raw_edges, stem_conflicts = self._collect_candidate_edges(canonical_map)

        edge_nodes = sorted({e.older for e in raw_edges} | {e.newer for e in raw_edges})
        clean_edges, cycle_conflicts, topo_order, acyclic = self._detect_and_break_cycles(edge_nodes, raw_edges)

        # Group acyclic edges into weakly connected version chains
        undirected: dict[str, set[str]] = defaultdict(set)
        outgoing: dict[str, list[LineageEdge]] = defaultdict(list)
        for e in clean_edges:
            undirected[e.older].add(e.newer)
            undirected[e.newer].add(e.older)
            outgoing[e.older].append(e)

        topo_rank = {n: idx for idx, n in enumerate(topo_order)}
        visited: set[str] = set()
        chains: list[dict[str, Any]] = []
        superseded_rels: set[str] = set()

        for seed in sorted(edge_nodes):
            if seed in visited:
                continue
            comp: list[str] = []
            stack = [seed]
            visited.add(seed)
            while stack:
                cur = stack.pop()
                comp.append(cur)
                for nb in sorted(undirected[cur]):
                    if nb not in visited:
                        visited.add(nb)
                        stack.append(nb)
            comp.sort(key=lambda n: (topo_rank.get(n, 0), n))
            comp_set = set(comp)
            comp_edges = [e for e in clean_edges if e.older in comp_set and e.newer in comp_set]
            heads = [n for n in comp if not any(e.older == n for e in comp_edges)]
            current_head = heads[-1] if heads else comp[-1]
            superseded_nodes = [n for n in comp if n != current_head]
            for s_node in superseded_nodes:
                for member_rel in members_by_canon.get(s_node, [s_node]):
                    superseded_rels.add(member_rel)

            edge_records = [
                {
                    "from": e.older,
                    "to": e.newer,
                    "basis": e.basis,
                    **self._compute_edge_diff(e.older, e.newer),
                }
                for e in comp_edges
            ]
            mirrors = {n: members_by_canon[n] for n in comp if len(members_by_canon.get(n, [])) > 1}
            chains.append(
                {
                    "chain_id": f"VER-{len(chains) + 1:03d}",
                    "stem_key": self.by_rel[current_head].stem_key,
                    "members": comp,
                    "current": current_head,
                    "superseded": superseded_nodes,
                    "exact_mirrors": mirrors,
                    "edges": edge_records,
                    "dag_acyclic": acyclic,
                }
            )

        return LineageReport(
            duplicates=duplicates,
            doi_duplicates=doi_dups,
            near_duplicates=near_dups,
            version_chains=chains,
            superseded_rels=superseded_rels,
            aliases_resolved=aliases_resolved,
            declared_missing=declared_missing,
            conflicts=stem_conflicts + cycle_conflicts,
            dag_acyclic=acyclic,
            cycles_broken=len(cycle_conflicts),
            canonical_by_rel=canonical_map,
        )
