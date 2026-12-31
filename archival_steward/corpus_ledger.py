"""Read-only OAIS SIP corpus walker, immutability snapshotter, and 6-tier Dublin Core profiler."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import stat
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator

IO_BLOCK_BYTES = 1024 * 1024
MAX_HASH_WINDOW_BYTES = 64 * 1024 * 1024
DEFAULT_DEPTH_LIMIT = 32
DEFAULT_FILE_LIMIT = 5000
CONTENT_HEAD_BYTES = 16 * 1024
FULL_TEXT_CAP_BYTES = 2 * 1024 * 1024

SYSTEM_EXCLUDED_DIRS = frozenset({
    ".git", "__pycache__", "node_modules", ".venv", ".cache", ".svn", ".hg", ".pytest_cache",
})
MATERIAL_ROOT_ALIASES = (
    "materials", "input_dir", "data_dir", "files", "materials_dir", "corpus_dir",
)
CONTROL_ROOT_FILES = frozenset({"case.json", "input.json", "task.md"})
TEXT_READABLE_EXTS = frozenset({
    ".md", ".txt", ".csv", ".tsv", ".bib", ".json", ".tex", ".yaml", ".yml",
    ".py", ".r", ".sh", ".sql", ".ris", ".ini", ".cfg", ".toml",
})

EXTENSION_TAXONOMY: dict[str, str] = {
    ".bib": "references", ".ris": "references", ".enw": "references", ".csl": "references",
    ".csv": "data", ".tsv": "data", ".dat": "data", ".xlsx": "data", ".xls": "data",
    ".parquet": "data", ".h5": "data", ".hdf5": "data", ".nc": "data", ".json": "data",
    ".pdf": "papers", ".tex": "papers",
    ".docx": "documents", ".doc": "documents", ".md": "documents", ".txt": "documents",
    ".rtf": "documents", ".odt": "documents",
    ".png": "images", ".jpg": "images", ".jpeg": "images", ".tif": "images",
    ".tiff": "images", ".svg": "images", ".eps": "images", ".bmp": "images",
    ".py": "code", ".r": "code", ".m": "code", ".sh": "code", ".ipynb": "code",
    ".sql": "code", ".yaml": "code", ".yml": "code",
    ".zip": "archives", ".tar": "archives", ".gz": "archives", ".7z": "archives",
}

DIR_NOTE_MARKERS = ("note", "notes", "log", "logs", "memo", "手记", "记录", "备忘", "笔记")
DIR_PAPER_MARKERS = ("paper", "papers", "manuscript", "manuscripts", "论文", "文稿")
DOI_EXPR = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")
YEAR_EXPR = re.compile(r"\b(19\d{2}|20[0-3]\d)\b")
BIB_BLOCK_EXPR = re.compile(r"@([A-Za-z]+)\s*\{\s*([^,\s]+)\s*,(.*?)\n\s*\}", re.DOTALL)
BIB_KV_EXPR = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:\{((?:[^{}]|\{[^{}]*\})*)\}|\"([^\"]*)\"|(\d+))")
PAREN_COPY_EXPR = re.compile(r"\((\d+)\)")

DUBLIN_CORE_KEYS: dict[str, str] = {
    "title": "dc:title",
    "authors": "dc:creator",
    "year": "dc:date",
    "doi": "dc:identifier",
    "journal": "dc:publisher",
    "project": "dc:relation",
    "instrument": "dc:source",
}
ALL_METADATA_FIELDS = ("title", "authors", "year", "doi", "journal", "project", "instrument")


class DefectCode(str, Enum):
    OK = "NONE"
    ZERO_BYTE = "ZERO_BYTE"
    MALFORMED_SIDECAR_JSON = "MALFORMED_SIDECAR_JSON"
    CORRUPT_PDF = "CORRUPT_PDF"
    ENCRYPTED_PDF = "ENCRYPTED_PDF"
    SCAN_NO_TEXT_LAYER = "SCAN_NO_TEXT_LAYER"
    UNREADABLE_FILE = "UNREADABLE_FILE"
    HASH_TRUNCATED = "HASH_TRUNCATED"


QUARANTINE_DEFECTS = frozenset({
    DefectCode.ZERO_BYTE,
    DefectCode.MALFORMED_SIDECAR_JSON,
    DefectCode.CORRUPT_PDF,
    DefectCode.ENCRYPTED_PDF,
    DefectCode.SCAN_NO_TEXT_LAYER,
})


class SourceTier(str, Enum):
    SIDECAR = "paired_sidecar"
    METADATA_TABLE = "metadata_table"
    BIBTEX = "bibtex_index"
    CONTENT = "document_content"
    FILENAME = "filename"
    CASE_JSON = "case_json"


PROVENANCE_CONFIDENCE: dict[SourceTier, str] = {
    SourceTier.SIDECAR: "high",
    SourceTier.METADATA_TABLE: "high",
    SourceTier.BIBTEX: "medium",
    SourceTier.CONTENT: "medium",
    SourceTier.FILENAME: "low",
    SourceTier.CASE_JSON: "high",
}


@dataclass(slots=True)
class FieldProvenance:
    value: Any = None
    source: str | None = None
    confidence: str | int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "source": self.source, "confidence": self.confidence}


@dataclass(frozen=True, slots=True)
class VaultConfig:
    project: str = "_unassigned"
    has_explicit_project: bool = False
    instrument: str | None = None
    apply_to_all: bool = False
    mode: str = "apply"
    allow_move_requested: bool = False
    target_template: str = "{project}/{category}/{filename}"
    archive_template: str = "{project}/_archive/{category}/{filename}"
    sidecar_template: str = "{project}/_metadata/{filename}"
    quarantine_template: str = "{project}/_quarantine/{filename}"
    max_depth: int = DEFAULT_DEPTH_LIMIT
    max_files: int = DEFAULT_FILE_LIMIT
    hash_cap_bytes: int = MAX_HASH_WINDOW_BYTES
    required_metadata: tuple[str, ...] = ("title", "authors", "year")
    excluded_dirs: frozenset[str] = SYSTEM_EXCLUDED_DIRS

    @classmethod
    def from_case_dict(cls, case_obj: dict[str, Any], force_dry_run: bool = False) -> VaultConfig:
        pol = case_obj.get("policy") if isinstance(case_obj.get("policy"), dict) else {}
        cmeta = case_obj.get("metadata") if isinstance(case_obj.get("metadata"), dict) else {}
        raw_proj = case_obj.get("project") or cmeta.get("project") or pol.get("project")
        has_proj = bool(raw_proj and str(raw_proj).strip())
        proj = str(raw_proj).strip() if has_proj else "_unassigned"
        inst = case_obj.get("instrument") or cmeta.get("instrument")
        apply_all = bool(cmeta.get("apply_to_all") or case_obj.get("apply_to_all"))

        raw_mode = str(pol.get("mode") or case_obj.get("mode") or "apply").strip().lower()
        allow_move = bool(pol.get("allow_move")) or raw_mode == "move"
        eff_mode = "dry_run" if (force_dry_run or raw_mode in {"dry_run", "dry-run", "plan"}) else "apply"

        req_raw = case_obj.get("required_metadata")
        if isinstance(req_raw, list) and req_raw:
            req_meta = tuple(str(x).strip() for x in req_raw if str(x).strip())
        else:
            req_meta = ("title", "authors", "year")

        extra_ex = pol.get("exclude_dirs")
        ex_set = set(SYSTEM_EXCLUDED_DIRS)
        if isinstance(extra_ex, list):
            ex_set.update(str(x).strip() for x in extra_ex if str(x).strip())

        def _pos_int(val: Any, fallback: int) -> int:
            try:
                num = int(val)
                return num if num > 0 else fallback
            except (TypeError, ValueError):
                return fallback

        return cls(
            project=proj,
            has_explicit_project=has_proj,
            instrument=str(inst).strip() if inst else None,
            apply_to_all=apply_all,
            mode=eff_mode,
            allow_move_requested=allow_move,
            target_template=str(pol.get("target_template") or "{project}/{category}/{filename}"),
            archive_template=str(pol.get("archive_template") or "{project}/_archive/{category}/{filename}"),
            sidecar_template=str(pol.get("sidecar_template") or "{project}/_metadata/{filename}"),
            quarantine_template=str(pol.get("quarantine_template") or "{project}/_quarantine/{filename}"),
            max_depth=_pos_int(pol.get("max_depth"), DEFAULT_DEPTH_LIMIT),
            max_files=_pos_int(pol.get("max_files"), DEFAULT_FILE_LIMIT),
            hash_cap_bytes=_pos_int(pol.get("hash_cap_bytes"), MAX_HASH_WINDOW_BYTES),
            required_metadata=req_meta,
            excluded_dirs=frozenset(ex_set),
        )


@dataclass(frozen=True, slots=True)
class SnapshotDigest:
    root_exists: bool
    entries: dict[str, tuple[int, int, str | None]]
    root_sha256: str
    file_count: int

    def verify_unchanged(self, after: SnapshotDigest) -> tuple[bool, list[str]]:
        deltas: list[str] = []
        if self.root_exists != after.root_exists:
            deltas.append(f"root_exists:{self.root_exists}->{after.root_exists}")
        for rel in sorted(set(self.entries) | set(after.entries)):
            if self.entries.get(rel) != after.entries.get(rel):
                deltas.append(f"mutated:{rel}")
        return (not deltas and self.root_sha256 == after.root_sha256), deltas


@dataclass(slots=True)
class InventoryEntry:
    source_rel: str
    abs_path: Path
    filename: str
    ext: str
    bytes_size: int
    mtime_iso: str
    mtime_ns: int
    depth: int
    sha256: str | None
    hash_truncated: bool
    readable: bool
    mode_octal: str
    writable: bool
    category: str
    is_sidecar: bool
    defect: DefectCode = DefectCode.OK
    defect_detail: str = ""
    extracted_text: str = ""
    text_engine: str = "none"
    page_count: int = 0
    stem_key: str = ""
    revision_marker: str | None = None
    revision_rank: tuple[int, int, int] = (0, 0, 0)
    pre_extracted_meta: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, FieldProvenance] = field(default_factory=dict)
    dublin_core: dict[str, Any] = field(default_factory=dict)
    sidecar_data: dict[str, Any] | None = None
    declared_supersedes: list[str] = field(default_factory=list)
    declared_symmetric: list[tuple[str, str]] = field(default_factory=list)
    unresolved_fields: list[str] = field(default_factory=list)
    low_confidence_fields: list[str] = field(default_factory=list)

    @property
    def needs_quarantine(self) -> bool:
        return self.defect in QUARANTINE_DEFECTS


@dataclass(slots=True)
class CorpusInventory:
    input_dir: Path
    case_path: Path
    case_valid: bool
    case_error: str | None
    case_obj: dict[str, Any]
    task_text: str
    config: VaultConfig
    entries: list[InventoryEntry]
    skips: list[dict[str, Any]]
    uncertainties: list[dict[str, Any]]
    citations: dict[str, dict[str, Any]]
    coverage: dict[str, list[str]]
    pre_snapshot: SnapshotDigest
    zero_byte_count: int = 0
    cap_triggered: bool = False


def stream_sha256(path: Path, max_bytes: int = MAX_HASH_WINDOW_BYTES) -> tuple[str | None, bool, int, str | None]:
    """Compute streaming SHA-256 (1 MiB blocks) up to max_bytes prefix window."""
    try:
        size = path.stat().st_size
        truncated = size > max_bytes
        to_read = max_bytes if truncated else size
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            while to_read > 0:
                buf = fh.read(min(IO_BLOCK_BYTES, to_read))
                if not buf:
                    break
                digest.update(buf)
                to_read -= len(buf)
        return digest.hexdigest(), truncated, size, None
    except OSError as exc:
        return None, False, 0, str(exc)


def parse_stem_and_revision(filename: str) -> tuple[str, str | None, tuple[int, int, int]]:
    """Normalize stem_key (NFC, preserving years) and compute deterministic revision rank."""
    is_sc = filename.lower().endswith(".meta.json")
    raw_stem = filename[:-10] if is_sc else Path(filename).stem
    norm = unicodedata.normalize("NFC", raw_stem)

    stage = 0
    major = 0
    minor = 0
    markers: list[str] = []

    def _replace_paren(m: re.Match[str]) -> str:
        nonlocal stage, major
        num = int(m.group(1))
        if stage == 0 or stage == 10:
            stage = 10
            major = max(major, num)
        markers.append(f"copy({num})")
        return " "

    work = PAREN_COPY_EXPR.sub(_replace_paren, norm)
    tokens = [t for t in re.split(r"[_\-.\s]+", work) if t]

    kept_tokens: list[str] = []
    has_final = False
    has_draft = False
    has_old = False
    has_new = False

    for tok in tokens:
        low = tok.lower()
        if low in {"final", "accepted", "published", "cameraready", "定稿", "终稿", "最终"}:
            has_final = True
            markers.append(low)
            continue
        if low in {"draft", "prelim", "raw", "wip", "初稿", "草稿"}:
            has_draft = True
            markers.append(low)
            continue
        if low in {"old", "backup", "旧版", "备份"}:
            has_old = True
            markers.append(low)
            continue
        if low in {"new", "新版"}:
            has_new = True
            markers.append(low)
            continue

        m_rc = re.fullmatch(r"rc(\d+)", low)
        if m_rc:
            stage = max(stage, 60)
            major = max(major, int(m_rc.group(1)))
            markers.append(low)
            continue

        m_rev = re.fullmatch(r"(?:rev|revision|r|修订)(\d+)", low)
        if m_rev:
            stage = max(stage, 40)
            major = max(major, int(m_rev.group(1)))
            markers.append(low)
            continue

        m_ver = re.fullmatch(r"(?:v|ver|version|版本)(\d+)", low)
        if m_ver:
            stage = max(stage, 20)
            major = max(major, int(m_ver.group(1)))
            markers.append(f"v{m_ver.group(1)}")
            continue

        m_copy = re.fullmatch(r"(?:copy|副本)(\d+)", low)
        if m_copy:
            if stage <= 10:
                stage = 10
                major = max(major, int(m_copy.group(1)))
            markers.append(low)
            continue

        kept_tokens.append(low)

    if has_final:
        stage = 900 if major > 0 else 1000
    elif has_new and stage < 500:
        stage = 500
    elif has_draft and stage == 0:
        stage = -100
    elif has_old and stage == 0:
        stage = -50

    cleaned_key = " ".join(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", " ".join(kept_tokens))).strip()
    if not cleaned_key:
        cleaned_key = norm.lower()
    marker_str = "_".join(markers) if markers else None
    return cleaned_key, marker_str, (stage, major, minor)


class DocumentCodec:
    """Guarded content & metadata extraction with pure-stdlib fallbacks."""

    @staticmethod
    def decode_utf_text(blob: bytes) -> str:
        for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
            try:
                return blob.decode(enc)
            except UnicodeDecodeError:
                continue
        return blob.decode("utf-8", errors="replace")

    @classmethod
    def read_text_corpus(cls, path: Path) -> tuple[str, str]:
        with path.open("rb") as fh:
            data = fh.read(FULL_TEXT_CAP_BYTES)
        return cls.decode_utf_text(data), "stdlib_text"

    @classmethod
    def read_docx_corpus(cls, path: Path) -> tuple[str, dict[str, Any], str]:
        doc_meta: dict[str, Any] = {}
        try:
            import docx as _docx  # type: ignore
        except ImportError:
            _docx = None
        if _docx is not None:
            try:
                doc = _docx.Document(str(path))
                lines = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
                cp = doc.core_properties
                if getattr(cp, "title", None):
                    doc_meta["title"] = str(cp.title).strip()
                if getattr(cp, "author", None):
                    doc_meta["authors"] = [str(cp.author).strip()]
                if getattr(cp, "created", None):
                    doc_meta["year"] = int(cp.created.year)
                return "\n".join(lines), doc_meta, "python_docx"
            except Exception:
                pass
        try:
            with zipfile.ZipFile(path, "r") as zf:
                names = set(zf.namelist())
                lines: list[str] = []
                if "word/document.xml" in names:
                    root = ET.fromstring(zf.read("word/document.xml"))
                    for elem in root.iter():
                        if elem.tag.endswith("}p"):
                            joined = "".join(t.text for t in elem.iter() if t.tag.endswith("}t") and t.text).strip()
                            if joined:
                                lines.append(joined)
                if "docProps/core.xml" in names:
                    croot = ET.fromstring(zf.read("docProps/core.xml"))
                    for elem in croot.iter():
                        local = elem.tag.split("}")[-1].lower()
                        val = (elem.text or "").strip()
                        if not val:
                            continue
                        if local == "title":
                            doc_meta["title"] = val
                        elif local == "creator":
                            doc_meta["authors"] = [val]
                        elif local in {"created", "modified"}:
                            ym = YEAR_EXPR.search(val)
                            if ym:
                                doc_meta["year"] = int(ym.group(1))
                if not lines and "word/document.xml" not in names:
                    return "", doc_meta, "unavailable"
                return "\n".join(lines), doc_meta, "stdlib_ooxml"
        except Exception:
            return "", doc_meta, "unavailable"

    @classmethod
    def probe_pdf(cls, path: Path, size: int) -> tuple[DefectCode, str, str, int, dict[str, Any], str]:
        if size == 0:
            return DefectCode.ZERO_BYTE, "Zero-byte PDF file", "", 0, {}, "none"
        try:
            with path.open("rb") as fh:
                blob = fh.read(min(size, 8 * 1024 * 1024))
        except OSError as exc:
            return DefectCode.UNREADABLE_FILE, f"PDF unreadable: {exc}", "", 0, {}, "none"

        if not blob.lstrip().startswith(b"%PDF-"):
            return DefectCode.CORRUPT_PDF, "Missing %PDF- header signature", "", 0, {}, "stdlib_pdf"
        if b"/Encrypt" in blob:
            return DefectCode.ENCRYPTED_PDF, "PDF contains /Encrypt security dictionary", "", 0, {}, "stdlib_pdf"

        meta: dict[str, Any] = {}
        try:
            import fitz as _fitz  # type: ignore
        except ImportError:
            _fitz = None
        if _fitz is not None:
            try:
                doc = _fitz.open(str(path))
                if getattr(doc, "is_encrypted", False):
                    doc.close()
                    return DefectCode.ENCRYPTED_PDF, "Encrypted PDF reported by PyMuPDF", "", 0, {}, "pymupdf"
                n_pages = len(doc)
                text = "\n".join((doc[i].get_text("text") or "") for i in range(min(n_pages, 40))).strip()
                md = doc.metadata or {}
                if md.get("title"):
                    meta["title"] = str(md["title"]).strip()
                if md.get("author"):
                    meta["authors"] = [a.strip() for a in re.split(r"[;,]", str(md["author"])) if a.strip()]
                ym = YEAR_EXPR.search(str(md.get("creationDate") or md.get("modDate") or ""))
                if ym:
                    meta["year"] = int(ym.group(1))
                doc.close()
                if cls._count_readable_chars(text) < 15:
                    return DefectCode.SCAN_NO_TEXT_LAYER, f"Valid PDF ({n_pages}p) lacking text layer; OCR required offline", text, n_pages, meta, "pymupdf"
                return DefectCode.OK, "", text, n_pages, meta, "pymupdf"
            except Exception as exc:
                if b"%%EOF" not in blob:
                    return DefectCode.CORRUPT_PDF, f"Damaged PDF container: {exc}", "", 0, {}, "pymupdf"

        try:
            import pypdf as _pypdf  # type: ignore
        except ImportError:
            _pypdf = None
        if _pypdf is not None:
            try:
                reader = _pypdf.PdfReader(io.BytesIO(blob))
                if reader.is_encrypted:
                    return DefectCode.ENCRYPTED_PDF, "Encrypted PDF reported by pypdf", "", 0, {}, "pypdf"
                n_pages = len(reader.pages)
                text = "\n".join((reader.pages[i].extract_text() or "") for i in range(min(n_pages, 40))).strip()
                info = reader.metadata or {}
                if info.get("/Title"):
                    meta["title"] = str(info["/Title"]).strip()
                if info.get("/Author"):
                    meta["authors"] = [str(info["/Author"]).strip()]
                if cls._count_readable_chars(text) < 15:
                    return DefectCode.SCAN_NO_TEXT_LAYER, f"Valid PDF ({n_pages}p) lacking text layer; OCR required offline", text, n_pages, meta, "pypdf"
                return DefectCode.OK, "", text, n_pages, meta, "pypdf"
            except Exception as exc:
                if b"%%EOF" not in blob:
                    return DefectCode.CORRUPT_PDF, f"Damaged PDF stream: {exc}", "", 0, {}, "pypdf"

        return cls._stdlib_pdf_inspect(blob)

    @staticmethod
    def _count_readable_chars(text: str) -> int:
        return sum(1 for ch in text if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")

    @classmethod
    def _stdlib_pdf_inspect(cls, blob: bytes) -> tuple[DefectCode, str, str, int, dict[str, Any], str]:
        if b"%%EOF" not in blob and b"endobj" not in blob:
            return DefectCode.CORRUPT_PDF, "Truncated PDF missing endobj/%%EOF trailer", "", 0, {}, "stdlib_pdf"
        pages = max(len(re.findall(rb"/Type\s*/Page\b", blob)), 1 if b"/Pages" in blob else 0)
        meta: dict[str, Any] = {}
        for pat, field_name in ((rb"/Title\s*\(([^)]{2,240})\)", "title"), (rb"/Author\s*\(([^)]{2,160})\)", "authors")):
            m = re.search(pat, blob)
            if m:
                val = m.group(1).decode("latin-1", errors="ignore").strip()
                if val:
                    meta[field_name] = [val] if field_name == "authors" else val
        chunks: list[str] = []
        for sm in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", blob, re.DOTALL):
            payload = sm.group(1)
            try:
                payload = zlib.decompress(payload)
            except zlib.error:
                pass
            if b"BT" in payload or b"Tj" in payload or b"TJ" in payload:
                for tm in re.finditer(rb"\(([^()\\]{2,400})\)", payload):
                    seg = tm.group(1).decode("latin-1", errors="ignore").strip()
                    if any(c.isalpha() for c in seg):
                        chunks.append(seg)
        text = "\n".join(chunks).strip()
        if cls._count_readable_chars(text) < 15:
            if pages >= 1 or b"/Image" in blob or b"/XObject" in blob:
                return DefectCode.SCAN_NO_TEXT_LAYER, "Valid PDF container without extractable text layer", text, pages, meta, "stdlib_pdf"
            return DefectCode.CORRUPT_PDF, "PDF lacks valid page/text/image structures", "", 0, meta, "stdlib_pdf"
        return DefectCode.OK, "", text, pages, meta, "stdlib_pdf"


def discover_case_location(input_dir: Path, explicit_case: Path | None = None) -> tuple[Path, Path]:
    """Auto-detect case root and case JSON across all 4 Harbor/Wenyon topologies."""
    if explicit_case is not None:
        cp = explicit_case.resolve()
        return cp.parent, cp

    base = input_dir.resolve() if input_dir.exists() else input_dir
    for direct_name in ("case.json", "input.json"):
        cand = base / direct_name
        if cand.is_file() and not cand.is_symlink():
            return base, cand

    if base.is_dir():
        nested_globs = (
            "environment/cases/*/case.json",
            "environment/cases/*/input.json",
            "cases/*/case.json",
            "cases/*/input.json",
        )
        for pat in nested_globs:
            hits = sorted(p for p in base.glob(pat) if p.is_file() and not p.is_symlink())
            if hits:
                return hits[0].parent, hits[0]

        skip_dirs = SYSTEM_EXCLUDED_DIRS | {"materials", "library", "output", "work"}
        queue: list[tuple[Path, int]] = [(base, 0)]
        found: list[Path] = []
        while queue:
            cur, dep = queue.pop(0)
            if dep >= 4:
                continue
            try:
                children = sorted(os.scandir(cur), key=lambda e: e.name)
            except OSError:
                continue
            for ch in children:
                if ch.is_symlink():
                    continue
                cp = Path(ch.path)
                if ch.is_file(follow_symlinks=False) and ch.name in {"case.json", "input.json"}:
                    found.append(cp)
                elif ch.is_dir(follow_symlinks=False) and ch.name not in skip_dirs:
                    queue.append((cp, dep + 1))
        if found:
            found.sort(key=lambda p: (len(p.parts), p.as_posix()))
            return found[0].parent, found[0]

    return base, base / "case.json"


class CorpusLedgerBuilder:
    """Deterministic read-only corpus scanner honoring all OAIS and anchor schema rules."""

    def __init__(self, input_dir: Path, case_path: Path | None = None, dry_run: bool = False) -> None:
        self.input_dir = input_dir
        self.case_root, self.case_path = discover_case_location(input_dir, explicit_case=case_path)
        self.force_dry_run = dry_run

    def snapshot_input_tree(self, hash_cap: int = MAX_HASH_WINDOW_BYTES, excluded: frozenset[str] = SYSTEM_EXCLUDED_DIRS) -> SnapshotDigest:
        if not self.input_dir.is_dir():
            return SnapshotDigest(False, {}, hashlib.sha256(b"ABSENT_INPUT").hexdigest(), 0)
        digests: dict[str, tuple[int, int, str | None]] = {}
        root_hash = hashlib.sha256()
        for rel, fpath in self._iter_regular_files(self.input_dir, DEFAULT_DEPTH_LIMIT, excluded):
            try:
                st = fpath.stat()
                sha, _, sz, _ = stream_sha256(fpath, max_bytes=hash_cap)
                digests[rel] = (sz, st.st_mtime_ns, sha)
                root_hash.update(f"{rel}|{sz}|{st.st_mtime_ns}|{sha or 'ERR'}\n".encode("utf-8"))
            except OSError:
                digests[rel] = (-1, -1, None)
                root_hash.update(f"{rel}|STAT_ERR\n".encode("utf-8"))
        return SnapshotDigest(True, digests, root_hash.hexdigest(), len(digests))

    @staticmethod
    def _iter_regular_files(root: Path, max_depth: int, excluded: frozenset[str]) -> Iterator[tuple[str, Path]]:
        def _walk(cur: Path, depth: int) -> Iterator[tuple[str, Path]]:
            if depth > max_depth:
                return
            try:
                items = sorted(os.scandir(cur), key=lambda e: e.name)
            except OSError:
                return
            for ent in items:
                if ent.is_symlink():
                    continue
                ep = Path(ent.path)
                if ent.is_dir(follow_symlinks=False):
                    if ent.name in excluded:
                        continue
                    yield from _walk(ep, depth + 1)
                elif ent.is_file(follow_symlinks=False):
                    yield ep.relative_to(root).as_posix(), ep

        yield from _walk(root, 0)

    def _read_case_and_task(self) -> tuple[bool, str | None, dict[str, Any], str]:
        case_obj: dict[str, Any] = {}
        valid = False
        err: str | None = None
        if not self.case_path.is_file():
            err = f"case.json missing at {self.case_path.name}"
        else:
            try:
                parsed = json.loads(self.case_path.read_text(encoding="utf-8-sig"))
                if isinstance(parsed, dict):
                    case_obj = parsed
                    valid = True
                else:
                    err = "case.json root must be a JSON object"
            except Exception as exc:
                err = f"malformed case.json: {exc}"

        task_txt = ""
        for task_cand in (self.case_root / "task.md", self.input_dir / "task.md"):
            if task_cand.is_file() and not task_cand.is_symlink():
                try:
                    task_txt = task_cand.read_text(encoding="utf-8-sig", errors="replace")
                    if task_txt.strip():
                        break
                except OSError:
                    pass
        if not task_txt.strip() and isinstance(case_obj, dict):
            for tk in ("task_instruction", "task", "prompt", "instructions"):
                val = case_obj.get(tk)
                if isinstance(val, str) and val.strip():
                    task_txt = val.strip()
                    break
        return valid, err, case_obj, task_txt

    def _resolve_material_roots(self, case_obj: dict[str, Any]) -> list[Path]:
        if not self.input_dir.is_dir() and not self.case_root.is_dir():
            return []
        found: list[Path] = []
        seen: set[Path] = set()

        def _try_add(raw_path: str) -> None:
            cleaned = raw_path.strip()
            if not cleaned:
                return
            p_raw = Path(cleaned)
            cands = [p_raw] if p_raw.is_absolute() else [self.case_root / cleaned, self.input_dir / cleaned]
            for cand in cands:
                if cand.exists() and not cand.is_symlink():
                    res = cand.resolve()
                    if res not in seen:
                        seen.add(res)
                        found.append(res)
                    break

        for alias in MATERIAL_ROOT_ALIASES:
            val = case_obj.get(alias)
            if isinstance(val, str):
                _try_add(val)
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        _try_add(item)
                    elif isinstance(item, dict):
                        sub = item.get("path") or item.get("file") or item.get("dir")
                        if isinstance(sub, str):
                            _try_add(sub)
            if found:
                break

        if not found:
            for default_mat in (self.case_root / "materials", self.input_dir / "materials"):
                if default_mat.is_dir() and not default_mat.is_symlink():
                    found.append(default_mat.resolve())
                    break
        if not found and self.case_root.is_dir():
            found.append(self.case_root.resolve())
        elif not found and self.input_dir.is_dir():
            found.append(self.input_dir.resolve())
        return found

    @staticmethod
    def _categorize_file(rel_path: str, is_sidecar: bool) -> str:
        if is_sidecar:
            return "sidecars"
        ext = Path(rel_path).suffix.lower()
        cat = EXTENSION_TAXONOMY.get(ext, "other")
        parent_parts = [p.lower() for p in Path(rel_path).parts[:-1]]
        if cat in {"documents", "papers"}:
            if any(any(m in seg for m in DIR_NOTE_MARKERS) for seg in parent_parts):
                return "notes"
            if any(any(m in seg for m in DIR_PAPER_MARKERS) for seg in parent_parts):
                return "papers"
        return cat

    def _load_companion_metadata_tables(self) -> dict[str, dict[str, Any]]:
        table: dict[str, dict[str, Any]] = {}
        if not self.input_dir.is_dir():
            return table

        def _register_row(key_raw: Any, row: dict[str, Any]) -> None:
            key = str(key_raw or "").strip().replace("\\", "/").lower()
            if key:
                table[key] = row
                table.setdefault(Path(key).name.lower(), row)

        seen_folders: set[Path] = set()
        for folder in (self.case_root, self.case_root / "materials", self.input_dir, self.input_dir / "materials"):
            if not folder.is_dir():
                continue
            rf = folder.resolve()
            if rf in seen_folders:
                continue
            seen_folders.add(rf)
            mj = folder / "metadata.json"
            if mj.is_file() and not mj.is_symlink():
                try:
                    raw = json.loads(mj.read_text(encoding="utf-8-sig"))
                    if isinstance(raw, dict):
                        inner = raw.get("files") if isinstance(raw.get("files"), (dict, list)) else raw
                        if isinstance(inner, dict):
                            for k, v in inner.items():
                                if isinstance(v, dict):
                                    _register_row(k, v)
                        elif isinstance(inner, list):
                            for item in inner:
                                if isinstance(item, dict):
                                    k = item.get("file") or item.get("filename") or item.get("source_rel") or item.get("path")
                                    _register_row(k, item)
                    elif isinstance(raw, list):
                        for item in raw:
                            if isinstance(item, dict):
                                k = item.get("file") or item.get("filename") or item.get("source_rel") or item.get("path")
                                _register_row(k, item)
                except Exception:
                    pass

            mc = folder / "metadata.csv"
            if mc.is_file() and not mc.is_symlink():
                try:
                    with mc.open("r", encoding="utf-8-sig", newline="") as fh:
                        for row in csv.DictReader(fh):
                            k = row.get("file") or row.get("filename") or row.get("source_rel") or row.get("path")
                            cleaned_row = {rk: rv.strip() for rk, rv in row.items() if rk and rv and rv.strip()}
                            _register_row(k, cleaned_row)
                except Exception:
                    pass
        return table

    @staticmethod
    def _parse_bib_entries(text: str, source_rel: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for bm in BIB_BLOCK_EXPR.finditer(text):
            etype = bm.group(1).lower()
            ckey = bm.group(2).strip()
            body = bm.group(3)
            rec: dict[str, Any] = {"entry_type": etype, "citation_key": ckey, "source_rel": source_rel}
            for kv in BIB_KV_EXPR.finditer(body):
                fk = kv.group(1).strip().lower()
                fv = re.sub(r"\s+", " ", (kv.group(2) or kv.group(3) or kv.group(4) or "").strip())
                fv = fv.replace("{", "").replace("}", "")
                if fk == "author":
                    rec["authors"] = [a.strip() for a in re.split(r"\s+and\s+", fv) if a.strip()]
                elif fk == "year":
                    ym = YEAR_EXPR.search(fv)
                    rec["year"] = int(ym.group(1)) if ym else fv
                else:
                    rec[fk] = fv
            out[ckey] = rec
        return out

    @staticmethod
    def _extract_head_metadata(text: str, pre_meta: dict[str, Any]) -> dict[str, Any]:
        found = dict(pre_meta)
        snippet = text[:CONTENT_HEAD_BYTES]
        lines = [ln.strip() for ln in snippet.splitlines() if ln.strip()][:60]
        patterns: tuple[tuple[str, re.Pattern[str]], ...] = (
            ("title", re.compile(r"^(?:title|标题)\s*[:：]\s*(.+)$", re.I)),
            ("authors", re.compile(r"^(?:authors?|creator|作者)\s*[:：]\s*(.+)$", re.I)),
            ("year", re.compile(r"^(?:year|date|年份|日期)\s*[:：]\s*(.+)$", re.I)),
            ("journal", re.compile(r"^(?:journal|venue|期刊)\s*[:：]\s*(.+)$", re.I)),
            ("project", re.compile(r"^(?:project|项目)\s*[:：]\s*(.+)$", re.I)),
            ("instrument", re.compile(r"^(?:instrument|beamline|仪器|线站)\s*[:：]\s*(.+)$", re.I)),
        )
        for ln in lines:
            if "title" not in found and ln.startswith("# "):
                found["title"] = ln.lstrip("#").strip()
            for fname, pat in patterns:
                if fname in found:
                    continue
                m = pat.match(ln)
                if not m:
                    continue
                val = m.group(1).strip()
                if fname == "authors":
                    found[fname] = [a.strip() for a in re.split(r"[;；,，、]|\s+and\s+", val) if a.strip()]
                elif fname == "year":
                    ym = YEAR_EXPR.search(val)
                    if ym:
                        found[fname] = int(ym.group(1))
                else:
                    found[fname] = val
        dm = DOI_EXPR.search(snippet)
        if dm and "doi" not in found:
            found["doi"] = dm.group(1).rstrip(".,;)")
        return found

    @staticmethod
    def _extract_filename_hints(filename: str) -> dict[str, Any]:
        hints: dict[str, Any] = {}
        stem = Path(filename).stem
        m_tri = re.match(
            r"^(19\d{2}|20[0-3]\d)[_\-\s]+([A-Za-z\u4e00-\u9fff]{2,24})[_\-\s]+([A-Za-z0-9\u4e00-\u9fff_\-\s]+)$",
            stem,
        )
        if m_tri:
            hints["year"] = int(m_tri.group(1))
            hints["authors"] = [m_tri.group(2)]
            raw_topic = re.sub(
                r"(?:^|[_\-\s])(?:v\d+|rev\d+|rc\d+|final|draft|old|new|backup|copy\d+|定稿|初稿)(?=$|[_\-\s])",
                " ",
                m_tri.group(3),
                flags=re.I,
            )
            topic = re.sub(r"[_\-\s]+", " ", raw_topic).strip()
            if len(topic) >= 3:
                hints["title"] = topic
        else:
            ym = YEAR_EXPR.search(stem)
            if ym:
                hints["year"] = int(ym.group(1))
        dm = DOI_EXPR.search(filename)
        if dm:
            hints["doi"] = dm.group(1)
        return hints

    @staticmethod
    def _find_matching_bib(entry: InventoryEntry, citations: dict[str, dict[str, Any]], content_meta: dict[str, Any]) -> dict[str, Any] | None:
        if not citations:
            return None
        doi_val = str(content_meta.get("doi") or "").strip().lower()
        if doi_val:
            for item in citations.values():
                if str(item.get("doi") or "").strip().lower() == doi_val:
                    return item
        stem_toks = set(re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", entry.stem_key.lower()))
        if not stem_toks:
            return None
        best_hits = 0
        best_rec: dict[str, Any] | None = None
        for item in citations.values():
            pool = " ".join([
                str(item.get("citation_key") or ""),
                str(item.get("title") or ""),
                " ".join(item.get("authors") or []),
                str(item.get("year") or ""),
            ]).lower()
            ptoks = set(re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", pool))
            hits = len(stem_toks & ptoks)
            if hits >= 2 and hits > best_hits:
                best_hits = hits
                best_rec = item
        return best_rec

    def _inspect_file(self, fpath: Path, rel: str, depth: int, cfg: VaultConfig) -> InventoryEntry:
        fname = fpath.name
        is_sc = fname.lower().endswith(".meta.json")
        ext = ".meta.json" if is_sc else fpath.suffix.lower()
        category = self._categorize_file(rel, is_sc)
        stem_key, rev_marker, rev_rank = parse_stem_and_revision(fname)

        try:
            st = fpath.stat()
            size = st.st_size
            mtime_ns = st.st_mtime_ns
            mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            mode_oct = f"0{stat.S_IMODE(st.st_mode):03o}"
            writable = os.access(fpath, os.W_OK)
        except OSError as exc:
            return InventoryEntry(
                source_rel=rel, abs_path=fpath, filename=fname, ext=ext, bytes_size=0,
                mtime_iso="", mtime_ns=0, depth=depth, sha256=None, hash_truncated=False,
                readable=False, mode_octal="0000", writable=False, category=category,
                is_sidecar=is_sc, defect=DefectCode.UNREADABLE_FILE, defect_detail=str(exc),
                stem_key=stem_key, revision_marker=rev_marker, revision_rank=rev_rank,
            )

        sha, truncated, _, hash_err = stream_sha256(fpath, max_bytes=cfg.hash_cap_bytes)
        if hash_err is not None or sha is None:
            return InventoryEntry(
                source_rel=rel, abs_path=fpath, filename=fname, ext=ext, bytes_size=size,
                mtime_iso=mtime_iso, mtime_ns=mtime_ns, depth=depth, sha256=None,
                hash_truncated=False, readable=False, mode_octal=mode_oct, writable=writable,
                category=category, is_sidecar=is_sc, defect=DefectCode.UNREADABLE_FILE,
                defect_detail=hash_err or "file unreadable", stem_key=stem_key,
                revision_marker=rev_marker, revision_rank=rev_rank,
            )

        defect = DefectCode.HASH_TRUNCATED if truncated else DefectCode.OK
        defect_detail = f"File exceeds {cfg.hash_cap_bytes} B; prefix SHA-256 only" if truncated else ""
        text = ""
        engine = "none"
        pages = 0
        pre_meta: dict[str, Any] = {}
        sidecar_data: dict[str, Any] | None = None
        supersedes: list[str] = []
        symmetric_links: list[tuple[str, str]] = []

        if size == 0:
            defect = DefectCode.ZERO_BYTE
            defect_detail = "Zero-byte empty file"
        elif is_sc:
            text, engine = DocumentCodec.read_text_corpus(fpath)
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    sidecar_data = parsed
                    for sk in ("supersedes", "replaces", "previous_version", "derived_from"):
                        sv = parsed.get(sk)
                        if isinstance(sv, str) and sv.strip():
                            supersedes.append(sv.strip())
                        elif isinstance(sv, list):
                            supersedes.extend(str(x).strip() for x in sv if str(x).strip())
                    for sym_k in ("alias_of", "duplicate_of", "mirror_of", "same_as", "identical_to"):
                        sv = parsed.get(sym_k)
                        if isinstance(sv, str) and sv.strip():
                            symmetric_links.append((sym_k, sv.strip()))
                        elif isinstance(sv, list):
                            for x in sv:
                                if isinstance(x, str) and x.strip():
                                    symmetric_links.append((sym_k, x.strip()))
                else:
                    defect = DefectCode.MALFORMED_SIDECAR_JSON
                    defect_detail = "Sidecar JSON root is not an object"
            except Exception as exc:
                defect = DefectCode.MALFORMED_SIDECAR_JSON
                defect_detail = f"Invalid sidecar JSON: {exc}"
        elif ext == ".pdf":
            pdf_def, pdf_det, pdf_txt, pdf_pg, pdf_m, pdf_eng = DocumentCodec.probe_pdf(fpath, size)
            if pdf_def != DefectCode.OK:
                defect = pdf_def
                defect_detail = pdf_det
            text = pdf_txt
            pages = pdf_pg
            pre_meta = pdf_m
            engine = pdf_eng
        elif ext == ".docx":
            text, pre_meta, engine = DocumentCodec.read_docx_corpus(fpath)
        elif ext in TEXT_READABLE_EXTS:
            text, engine = DocumentCodec.read_text_corpus(fpath)

        return InventoryEntry(
            source_rel=rel, abs_path=fpath, filename=fname, ext=ext, bytes_size=size,
            mtime_iso=mtime_iso, mtime_ns=mtime_ns, depth=depth, sha256=sha,
            hash_truncated=truncated, readable=True, mode_octal=mode_oct, writable=writable,
            category=category, is_sidecar=is_sc, defect=defect, defect_detail=defect_detail,
            extracted_text=text, text_engine=engine, page_count=pages,
            stem_key=stem_key, revision_marker=rev_marker, revision_rank=rev_rank,
            pre_extracted_meta=pre_meta, sidecar_data=sidecar_data,
            declared_supersedes=supersedes, declared_symmetric=symmetric_links,
        )

    def build(self) -> CorpusInventory:
        case_valid, case_error, case_obj, task_text = self._read_case_and_task()
        cfg = VaultConfig.from_case_dict(case_obj, force_dry_run=self.force_dry_run)
        pre_snap = self.snapshot_input_tree(hash_cap=cfg.hash_cap_bytes, excluded=cfg.excluded_dirs)

        entries: list[InventoryEntry] = []
        skips: list[dict[str, Any]] = []
        uncertainties: list[dict[str, Any]] = []
        citations: dict[str, dict[str, Any]] = {}
        cap_triggered = False

        if not self.input_dir.is_dir():
            return CorpusInventory(
                input_dir=self.input_dir, case_path=self.case_path, case_valid=False,
                case_error=case_error or f"input directory missing: {self.input_dir}",
                case_obj={}, task_text="", config=cfg, entries=[],
                skips=[{"source_rel": str(self.input_dir), "reason": "input_dir_missing", "detail": "Input directory absent"}],
                uncertainties=[{
                    "kind": "input_dir_missing",
                    "item": str(self.input_dir),
                    "detail": "Input directory does not exist on disk",
                    "resolution": "Emit structured failed result without fabricating files",
                }],
                citations={}, coverage={"files_read": [], "not_read": []}, pre_snapshot=pre_snap,
            )

        roots = self._resolve_material_roots(case_obj)
        base_resolved = self.case_root.resolve() if self.case_root.is_dir() else self.input_dir.resolve()
        input_resolved = self.input_dir.resolve()
        seen_rels: set[str] = set()

        def _rel_str(p: Path) -> str:
            rp = p.resolve(strict=False)
            for anchor in (base_resolved, input_resolved):
                try:
                    return rp.relative_to(anchor).as_posix()
                except ValueError:
                    continue
            return p.name

        def _walk_dir(cur: Path, depth: int) -> None:
            nonlocal cap_triggered
            if depth > cfg.max_depth:
                cap_triggered = True
                rel_d = _rel_str(cur)
                skips.append({"source_rel": rel_d, "reason": "depth_cap", "detail": f"Exceeded max_depth={cfg.max_depth}"})
                uncertainties.append({
                    "kind": "depth_cap", "item": rel_d,
                    "detail": f"Directory depth exceeds {cfg.max_depth}",
                    "resolution": "Subtree skipped without silent omission",
                })
                return
            try:
                children = sorted(os.scandir(cur), key=lambda e: e.name)
            except OSError as exc:
                rel_d = _rel_str(cur)
                skips.append({"source_rel": rel_d, "reason": "unreadable_directory", "detail": str(exc)})
                return

            kept_children = 0
            for child in children:
                cp = Path(child.path)
                if cur.resolve() == base_resolved and child.name in CONTROL_ROOT_FILES:
                    continue
                if child.is_symlink():
                    kept_children += 1
                    rel_s = (cur / child.name).relative_to(base_resolved).as_posix() if cur.resolve().is_relative_to(base_resolved) else child.name
                    skips.append({"source_rel": rel_s, "reason": "symlink", "detail": "Symlink not followed (read-only OAIS invariant)"})
                    continue
                if child.is_dir(follow_symlinks=False):
                    if child.name in cfg.excluded_dirs:
                        continue
                    kept_children += 1
                    _walk_dir(cp, depth + 1)
                elif child.is_file(follow_symlinks=False):
                    kept_children += 1
                    rel_f = _rel_str(cp)
                    if rel_f in seen_rels:
                        continue
                    if len(entries) >= cfg.max_files:
                        cap_triggered = True
                        skips.append({"source_rel": rel_f, "reason": "file_cap_reached", "detail": f"Exceeded max_files={cfg.max_files}"})
                        uncertainties.append({
                            "kind": "file_cap_reached", "item": rel_f,
                            "detail": f"Scan reached max_files={cfg.max_files}",
                            "resolution": "Stopped scanning additional files and flagged scan_cap_reached",
                        })
                        return
                    seen_rels.add(rel_f)
                    entries.append(self._inspect_file(cp, rel_f, depth, cfg))

            if kept_children == 0 and cur.resolve() != base_resolved:
                skips.append({"source_rel": _rel_str(cur), "reason": "empty_directory", "detail": "Directory contains no files"})

        for root in roots:
            if root.is_dir():
                _walk_dir(root, 0)
            elif root.is_file():
                rel_f = _rel_str(root)
                if rel_f not in seen_rels and root.name not in CONTROL_ROOT_FILES:
                    seen_rels.add(rel_f)
                    entries.append(self._inspect_file(root, rel_f, 0, cfg))

        entries.sort(key=lambda e: e.source_rel)

        # Sidecar indexing, BibTeX parsing, anomaly & orphan sidecar accounting
        sidecar_lookup: dict[str, InventoryEntry] = {}
        valid_sidecar_entries: list[InventoryEntry] = []
        matched_sidecars: set[str] = set()
        zero_count = 0

        for ent in entries:
            if ent.ext == ".bib" and ent.readable and ent.extracted_text:
                citations.update(self._parse_bib_entries(ent.extracted_text, ent.source_rel))
            if ent.bytes_size == 0 and ent.readable:
                zero_count += 1
            if ent.is_sidecar:
                if ent.defect == DefectCode.MALFORMED_SIDECAR_JSON:
                    skips.append({"source_rel": ent.source_rel, "reason": "invalid_sidecar_json", "detail": ent.defect_detail})
                    uncertainties.append({
                        "kind": "invalid_sidecar_json", "item": ent.source_rel,
                        "detail": ent.defect_detail,
                        "resolution": "Quarantined raw bytes to _quarantine/ without fabricating fields",
                    })
                elif ent.sidecar_data is not None:
                    valid_sidecar_entries.append(ent)
                    base_target = ent.source_rel[:-10]
                    sidecar_lookup[base_target.lower()] = ent
                    sidecar_lookup[Path(base_target).name.lower()] = ent
                    sidecar_lookup[Path(base_target).stem.lower()] = ent
            if not ent.readable:
                skips.append({"source_rel": ent.source_rel, "reason": "unreadable", "detail": ent.defect_detail})
            elif ent.defect == DefectCode.ZERO_BYTE:
                uncertainties.append({
                    "kind": "zero_byte_file", "item": ent.source_rel,
                    "detail": "Zero-byte empty artifact",
                    "resolution": "Quarantined to _quarantine/; excluded from data/, duplicates, and metadata fabrication",
                })
            elif ent.defect in {DefectCode.CORRUPT_PDF, DefectCode.ENCRYPTED_PDF, DefectCode.SCAN_NO_TEXT_LAYER}:
                uncertainties.append({
                    "kind": ent.defect.value.lower(), "item": ent.source_rel,
                    "detail": ent.defect_detail,
                    "resolution": "Quarantined raw bytes to _quarantine/; offline repair/OCR required",
                })
            if ent.hash_truncated:
                uncertainties.append({
                    "kind": "hash_truncated", "item": ent.source_rel,
                    "detail": f"File {ent.bytes_size} B exceeds {cfg.hash_cap_bytes} B prefix cap",
                    "resolution": "Excluded from dedup/version grouping; manifest marks hash_truncated=true",
                })
            if ent.text_engine == "unavailable":
                uncertainties.append({
                    "kind": "content_extraction_unavailable", "item": ent.source_rel,
                    "detail": f"Text extraction unavailable for {ent.ext}; bytes still hashed and archived",
                    "resolution": "Left unextractable fields null without guessing content",
                })

        global_table = self._load_companion_metadata_tables()
        self._assign_provenance_metadata(entries, sidecar_lookup, matched_sidecars, global_table, citations, case_obj, cfg)

        for sc_ent in valid_sidecar_entries:
            if sc_ent.source_rel not in matched_sidecars:
                skips.append({
                    "source_rel": sc_ent.source_rel,
                    "reason": "orphan_sidecar",
                    "detail": "Valid sidecar JSON has no matching primary file in corpus",
                })
                uncertainties.append({
                    "kind": "orphan_sidecar", "item": sc_ent.source_rel,
                    "detail": "No matching primary file found for sidecar",
                    "resolution": "Preserved in _metadata/ and logged in skips",
                })

        files_read = [e.source_rel for e in entries if e.readable and not e.hash_truncated]
        not_read = [e.source_rel for e in entries if (not e.readable) or e.hash_truncated]

        return CorpusInventory(
            input_dir=self.input_dir, case_path=self.case_path, case_valid=case_valid,
            case_error=case_error, case_obj=case_obj, task_text=task_text, config=cfg,
            entries=entries, skips=skips, uncertainties=uncertainties, citations=citations,
            coverage={"files_read": files_read, "not_read": not_read},
            pre_snapshot=pre_snap, zero_byte_count=zero_count, cap_triggered=cap_triggered,
        )

    def _assign_provenance_metadata(
        self,
        entries: list[InventoryEntry],
        sidecar_lookup: dict[str, InventoryEntry],
        matched_sidecars: set[str],
        global_table: dict[str, dict[str, Any]],
        citations: dict[str, dict[str, Any]],
        case_obj: dict[str, Any],
        cfg: VaultConfig,
    ) -> None:
        cmeta = case_obj.get("metadata") if isinstance(case_obj.get("metadata"), dict) else {}
        case_defaults: dict[str, Any] = {}
        if cfg.has_explicit_project:
            case_defaults["project"] = cfg.project
        if cfg.instrument:
            case_defaults["instrument"] = cfg.instrument
        if cfg.apply_to_all:
            for k in ("title", "authors", "year", "journal", "doi"):
                val = cmeta.get(k) if cmeta.get(k) is not None else case_obj.get(k)
                if val is not None:
                    case_defaults[k] = val

        for ent in entries:
            if ent.needs_quarantine or not ent.readable:
                ent.metadata = {k: FieldProvenance(None, None, 0) for k in ALL_METADATA_FIELDS}
                ent.dublin_core = {DUBLIN_CORE_KEYS[k]: None for k in ALL_METADATA_FIELDS}
                ent.unresolved_fields = list(cfg.required_metadata) if not ent.is_sidecar else []
                continue

            paired = (
                sidecar_lookup.get(ent.source_rel.lower())
                or sidecar_lookup.get(ent.filename.lower())
                or sidecar_lookup.get(Path(ent.filename).stem.lower())
            )
            if paired is not None and not ent.is_sidecar:
                matched_sidecars.add(paired.source_rel)
                if paired.declared_supersedes:
                    ent.declared_supersedes.extend(paired.declared_supersedes)
                if paired.declared_symmetric:
                    ent.declared_symmetric.extend(paired.declared_symmetric)

            sc_map = paired.sidecar_data if (paired and not ent.is_sidecar) else (ent.sidecar_data if ent.is_sidecar else None)
            tbl_map = global_table.get(ent.source_rel.lower()) or global_table.get(ent.filename.lower())
            content_map = self._extract_head_metadata(ent.extracted_text, ent.pre_extracted_meta) if (ent.extracted_text or ent.pre_extracted_meta) else {}
            bib_map = self._find_matching_bib(ent, citations, content_map)
            fn_map = self._extract_filename_hints(ent.filename)

            ordered_tiers: tuple[tuple[SourceTier, dict[str, Any] | None], ...] = (
                (SourceTier.SIDECAR, sc_map),
                (SourceTier.METADATA_TABLE, tbl_map),
                (SourceTier.BIBTEX, bib_map),
                (SourceTier.CONTENT, content_map),
                (SourceTier.FILENAME, fn_map),
                (SourceTier.CASE_JSON, case_defaults),
            )

            resolved: dict[str, FieldProvenance] = {}
            low_conf: list[str] = []
            for fld in ALL_METADATA_FIELDS:
                prov = FieldProvenance(None, None, 0)
                for tier, mapping in ordered_tiers:
                    if not mapping:
                        continue
                    val = mapping.get(fld)
                    if fld == "authors" and val is None:
                        val = mapping.get("author")
                    if val is None or val == "" or val == []:
                        continue
                    if fld == "authors" and isinstance(val, str):
                        val = [a.strip() for a in re.split(r"[;；,，]|\s+and\s+", val) if a.strip()]
                    elif fld == "year" and not isinstance(val, int):
                        ym = YEAR_EXPR.search(str(val))
                        val = int(ym.group(1)) if ym else val
                    conf = PROVENANCE_CONFIDENCE[tier]
                    prov = FieldProvenance(val, tier.value, conf)
                    if conf == "low":
                        low_conf.append(fld)
                    break
                resolved[fld] = prov

            ent.metadata = resolved
            ent.dublin_core = {DUBLIN_CORE_KEYS[k]: resolved[k].value for k in ALL_METADATA_FIELDS}
            ent.low_confidence_fields = low_conf
            if not ent.is_sidecar:
                ent.unresolved_fields = [f for f in cfg.required_metadata if resolved.get(f, FieldProvenance()).value is None]
