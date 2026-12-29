"""Read-only OAIS SIP corpus scanner, immutability ledger, and Dublin Core extractor."""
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

CHUNK_BYTES = 1024 * 1024
DEFAULT_HASH_CAP = 64 * 1024 * 1024
DEFAULT_MAX_DEPTH = 32
DEFAULT_MAX_FILES = 5000

EXT_CATEGORY_TABLE: dict[str, str] = {
    ".bib": "references",
    ".ris": "references",
    ".enw": "references",
    ".csl": "references",
    ".csv": "data",
    ".tsv": "data",
    ".dat": "data",
    ".xlsx": "data",
    ".xls": "data",
    ".parquet": "data",
    ".h5": "data",
    ".hdf5": "data",
    ".nc": "data",
    ".json": "data",
    ".pdf": "papers",
    ".docx": "documents",
    ".doc": "documents",
    ".md": "documents",
    ".txt": "documents",
    ".tex": "papers",
    ".rtf": "documents",
    ".odt": "documents",
    ".png": "figures",
    ".jpg": "figures",
    ".jpeg": "figures",
    ".tif": "figures",
    ".tiff": "figures",
    ".svg": "figures",
    ".eps": "figures",
    ".bmp": "figures",
    ".py": "code",
    ".r": "code",
    ".m": "code",
    ".sh": "code",
    ".ipynb": "code",
    ".sql": "code",
    ".yaml": "code",
    ".yml": "code",
    ".zip": "archives",
    ".tar": "archives",
    ".gz": "archives",
    ".7z": "archives",
}

NOTE_DIR_HINTS = ("note", "notes", "log", "logs", "memo", "手记", "记录", "备忘")
PAPER_DIR_HINTS = ("paper", "papers", "manuscript", "manuscripts", "draft", "drafts", "论文", "文稿")
DOI_PATTERN = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")
YEAR_PATTERN = re.compile(r"\b(19\d{2}|20[0-3]\d)\b")
BIB_ENTRY_PATTERN = re.compile(r"@([A-Za-z]+)\s*\{\s*([^,\s]+)\s*,(.*?)\n\s*\}", re.DOTALL)
BIB_FIELD_PATTERN = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:\{((?:[^{}]|\{[^{}]*\})*)\}|\"([^\"]*)\"|(\d+))")
REVISION_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("final", re.compile(r"(?:^|[_\-\s])(final|accepted|published|camera[_\-\s]?ready|定稿|终稿)(?=$|[_\-\s])", re.I)),
    ("rc", re.compile(r"(?:^|[_\-\s])rc[_\-\s]?(\d+)(?=$|[_\-\s])", re.I)),
    ("rev", re.compile(r"(?:^|[_\-\s])(?:rev|revision|r|修订)[_\-\s]?(\d+)(?=$|[_\-\s])", re.I)),
    ("ver", re.compile(r"(?:^|[_\-\s])v(?:er)?[_\-\s]?(\d+)(?:\.(\d+))?(?=$|[_\-\s])", re.I)),
    ("draft", re.compile(r"(?:^|[_\-\s])(draft|prelim|raw|wip|初稿|草稿)(?=$|[_\-\s])", re.I)),
)
DC_FIELD_MAP: dict[str, str] = {
    "title": "dc:title",
    "authors": "dc:creator",
    "year": "dc:date",
    "doi": "dc:identifier",
    "journal": "dc:publisher",
    "project": "dc:relation",
    "instrument": "dc:source",
}


class AnomalyKind(str, Enum):
    NONE = "NONE"
    ZERO_BYTE = "ZERO_BYTE"
    MALFORMED_SIDECAR_JSON = "MALFORMED_SIDECAR_JSON"
    CORRUPT_PDF = "CORRUPT_PDF"
    ENCRYPTED_PDF = "ENCRYPTED_PDF"
    SCAN_NO_TEXT_LAYER = "SCAN_NO_TEXT_LAYER"
    UNREADABLE_FILE = "UNREADABLE_FILE"
    HASH_TRUNCATED = "HASH_TRUNCATED"


class ProvenanceTier(str, Enum):
    SIDECAR = "paired_sidecar"
    METADATA_TABLE = "metadata_table"
    BIBTEX = "bibtex_index"
    CONTENT = "document_content"
    FILENAME = "filename"
    CASE_JSON = "case_json"
    UNRESOLVED = "unresolved"


TIER_CONFIDENCE: dict[ProvenanceTier, str | int] = {
    ProvenanceTier.SIDECAR: "high",
    ProvenanceTier.METADATA_TABLE: "high",
    ProvenanceTier.BIBTEX: "medium",
    ProvenanceTier.CONTENT: "medium",
    ProvenanceTier.FILENAME: "low",
    ProvenanceTier.CASE_JSON: "low",
    ProvenanceTier.UNRESOLVED: 0,
}


@dataclass(slots=True)
class MetadataSlot:
    value: Any = None
    source: str | None = None
    confidence: str | int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"value": self.value, "source": self.source, "confidence": self.confidence}


@dataclass(frozen=True, slots=True)
class VaultPolicy:
    project: str = "ResearchVault"
    instrument: str | None = None
    mode: str = "copy"
    target_template: str = "{project}/{category}/{filename}"
    archive_template: str = "{project}/_archive/{category}/{filename}"
    sidecar_template: str = "{project}/_metadata/{filename}"
    quarantine_template: str = "{project}/_quarantine/{filename}"
    max_depth: int = DEFAULT_MAX_DEPTH
    max_files: int = DEFAULT_MAX_FILES
    hash_cap_bytes: int = DEFAULT_HASH_CAP
    required_metadata: tuple[str, ...] = ("title", "authors", "year")

    @classmethod
    def from_case(cls, case_obj: dict[str, Any]) -> VaultPolicy:
        raw_pol = case_obj.get("policy") if isinstance(case_obj.get("policy"), dict) else {}
        case_meta = case_obj.get("metadata") if isinstance(case_obj.get("metadata"), dict) else {}
        proj_val = case_obj.get("project") or case_meta.get("project") or raw_pol.get("project") or "ResearchVault"
        inst_val = case_obj.get("instrument") or case_meta.get("instrument")
        req_raw = case_obj.get("required_metadata")
        req_tuple = (
            tuple(str(x).strip() for x in req_raw if str(x).strip())
            if isinstance(req_raw, list) and req_raw
            else ("title", "authors", "year")
        )
        return cls(
            project=str(proj_val).strip() or "ResearchVault",
            instrument=str(inst_val).strip() if inst_val else None,
            mode=str(raw_pol.get("mode") or "copy").strip().lower(),
            target_template=str(raw_pol.get("target_template") or "{project}/{category}/{filename}"),
            archive_template=str(raw_pol.get("archive_template") or "{project}/_archive/{category}/{filename}"),
            sidecar_template=str(raw_pol.get("sidecar_template") or "{project}/_metadata/{filename}"),
            quarantine_template=str(raw_pol.get("quarantine_template") or "{project}/_quarantine/{filename}"),
            max_depth=int(raw_pol.get("max_depth") or DEFAULT_MAX_DEPTH),
            max_files=int(raw_pol.get("max_files") or DEFAULT_MAX_FILES),
            hash_cap_bytes=int(raw_pol.get("hash_cap_bytes") or DEFAULT_HASH_CAP),
            required_metadata=req_tuple,
        )


@dataclass(frozen=True, slots=True)
class InputImmutabilitySnapshot:
    root_exists: bool
    file_digests: dict[str, tuple[int, int, str | None]]
    tree_digest: str
    captured_count: int

    def compare_with(self, other: InputImmutabilitySnapshot) -> tuple[bool, list[str]]:
        diffs: list[str] = []
        if self.root_exists != other.root_exists:
            diffs.append(f"root_exists:{self.root_exists}->{other.root_exists}")
        all_keys = sorted(set(self.file_digests) | set(other.file_digests))
        for k in all_keys:
            a = self.file_digests.get(k)
            b = other.file_digests.get(k)
            if a != b:
                diffs.append(f"changed:{k}")
        return (len(diffs) == 0 and self.tree_digest == other.tree_digest), diffs


@dataclass(slots=True)
class FileAuditRecord:
    source_rel: str
    abs_path: Path
    filename: str
    ext: str
    bytes_size: int
    mtime_iso: str
    mtime_ns: int
    sha256: str | None
    hash_truncated: bool
    readable: bool
    mode_octal: str
    writable: bool
    category: str
    is_sidecar: bool
    anomaly: AnomalyKind = AnomalyKind.NONE
    anomaly_detail: str = ""
    extracted_text: str = ""
    text_engine: str = "none"
    page_count: int = 0
    stem_key: str = ""
    rev_label: str | None = None
    rev_rank: tuple[int, int, int] = (0, 0, 0)
    metadata: dict[str, MetadataSlot] = field(default_factory=dict)
    dc_metadata: dict[str, Any] = field(default_factory=dict)
    sidecar_payload: dict[str, Any] | None = None
    declared_supersedes: list[str] = field(default_factory=list)
    unresolved_fields: list[str] = field(default_factory=list)

    @property
    def is_quarantined(self) -> bool:
        return self.anomaly in {
            AnomalyKind.ZERO_BYTE,
            AnomalyKind.MALFORMED_SIDECAR_JSON,
            AnomalyKind.CORRUPT_PDF,
            AnomalyKind.ENCRYPTED_PDF,
            AnomalyKind.SCAN_NO_TEXT_LAYER,
        }


@dataclass(slots=True)
class ScanBundle:
    input_dir: Path
    case_path: Path
    case_loaded: bool
    case_error: str | None
    case_data: dict[str, Any]
    task_text: str
    policy: VaultPolicy
    records: list[FileAuditRecord]
    skips: list[dict[str, Any]]
    uncertainties: list[dict[str, Any]]
    citation_index: dict[str, dict[str, Any]]
    pre_snapshot: InputImmutabilitySnapshot
    cap_triggered: bool = False


class _GuardedExtractor:
    """Optional third-party extractors guarded by ImportError with stdlib fallbacks."""

    @staticmethod
    def _decode_bytes(raw: bytes) -> str:
        for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")

    @classmethod
    def extract_text_file(cls, path: Path, limit_bytes: int = 2 * 1024 * 1024) -> tuple[str, str]:
        with path.open("rb") as fh:
            raw = fh.read(limit_bytes)
        return cls._decode_bytes(raw), "stdlib_text"

    @classmethod
    def extract_docx(cls, path: Path) -> tuple[str, dict[str, Any], str]:
        meta: dict[str, Any] = {}
        try:
            import docx as _docx  # type: ignore
        except ImportError:
            _docx = None
        if _docx is not None:
            try:
                doc = _docx.Document(str(path))
                text = "\n".join(p.text for p in doc.paragraphs if p.text.strip())
                cp = doc.core_properties
                if getattr(cp, "title", None):
                    meta["title"] = str(cp.title).strip()
                if getattr(cp, "author", None):
                    meta["authors"] = [str(cp.author).strip()]
                if getattr(cp, "created", None):
                    meta["year"] = cp.created.year
                return text, meta, "python_docx"
            except Exception:
                pass
        try:
            with zipfile.ZipFile(path, "r") as zf:
                parts: list[str] = []
                if "word/document.xml" in zf.namelist():
                    root = ET.fromstring(zf.read("word/document.xml"))
                    for p_el in root.iter():
                        if p_el.tag.endswith("}p"):
                            runs = [t.text for t in p_el.iter() if t.tag.endswith("}t") and t.text]
                            line = "".join(runs).strip()
                            if line:
                                parts.append(line)
                if "docProps/core.xml" in zf.namelist():
                    croot = ET.fromstring(zf.read("docProps/core.xml"))
                    for el in croot.iter():
                        tag = el.tag.split("}")[-1].lower()
                        txt = (el.text or "").strip()
                        if not txt:
                            continue
                        if tag == "title":
                            meta["title"] = txt
                        elif tag == "creator":
                            meta["authors"] = [txt]
                        elif tag in {"created", "modified"}:
                            ym = YEAR_PATTERN.search(txt)
                            if ym:
                                meta["year"] = int(ym.group(1))
                return "\n".join(parts), meta, "stdlib_ooxml_zip"
        except Exception:
            return "", meta, "unavailable"

    @classmethod
    def inspect_pdf(cls, path: Path, bytes_size: int) -> tuple[AnomalyKind, str, str, int, dict[str, Any], str]:
        if bytes_size == 0:
            return AnomalyKind.ZERO_BYTE, "Zero-byte PDF file", "", 0, {}, "none"
        try:
            with path.open("rb") as fh:
                raw = fh.read(min(bytes_size, 8 * 1024 * 1024))
        except OSError as exc:
            return AnomalyKind.UNREADABLE_FILE, f"PDF read error: {exc}", "", 0, {}, "none"

        if not raw.lstrip().startswith(b"%PDF-"):
            return AnomalyKind.CORRUPT_PDF, "Missing %PDF- magic header", "", 0, {}, "stdlib_pdf_probe"
        if b"/Encrypt" in raw:
            return AnomalyKind.ENCRYPTED_PDF, "PDF contains /Encrypt dictionary", "", 0, {}, "stdlib_pdf_probe"

        pdf_meta: dict[str, Any] = {}
        try:
            import fitz as _fitz  # type: ignore
        except ImportError:
            _fitz = None
        if _fitz is not None:
            try:
                doc = _fitz.open(str(path))
                if getattr(doc, "is_encrypted", False):
                    doc.close()
                    return AnomalyKind.ENCRYPTED_PDF, "Encrypted PDF detected by PyMuPDF", "", 0, {}, "pymupdf"
                pages = len(doc)
                chunks = [doc[i].get_text("text") or "" for i in range(min(pages, 40))]
                md = doc.metadata or {}
                if md.get("title"):
                    pdf_meta["title"] = str(md["title"]).strip()
                if md.get("author"):
                    pdf_meta["authors"] = [a.strip() for a in re.split(r"[;,]", str(md["author"])) if a.strip()]
                ym = YEAR_PATTERN.search(str(md.get("creationDate") or md.get("modDate") or ""))
                if ym:
                    pdf_meta["year"] = int(ym.group(1))
                doc.close()
                text = "\n".join(chunks).strip()
                alnum = sum(1 for ch in text if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
                if alnum < 15:
                    return AnomalyKind.SCAN_NO_TEXT_LAYER, f"Valid PDF ({pages} pages) with no extractable text layer", text, pages, pdf_meta, "pymupdf"
                return AnomalyKind.NONE, "", text, pages, pdf_meta, "pymupdf"
            except Exception as exc:
                if b"%%EOF" not in raw:
                    return AnomalyKind.CORRUPT_PDF, f"Corrupt PDF container: {exc}", "", 0, {}, "pymupdf"

        try:
            import pypdf as _pypdf  # type: ignore
        except ImportError:
            _pypdf = None
        if _pypdf is not None:
            try:
                reader = _pypdf.PdfReader(io.BytesIO(raw))
                if reader.is_encrypted:
                    return AnomalyKind.ENCRYPTED_PDF, "Encrypted PDF detected by pypdf", "", 0, {}, "pypdf"
                pages = len(reader.pages)
                chunks = [(reader.pages[i].extract_text() or "") for i in range(min(pages, 40))]
                info = reader.metadata or {}
                if info.get("/Title"):
                    pdf_meta["title"] = str(info["/Title"]).strip()
                if info.get("/Author"):
                    pdf_meta["authors"] = [str(info["/Author"]).strip()]
                text = "\n".join(chunks).strip()
                alnum = sum(1 for ch in text if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
                if alnum < 15:
                    return AnomalyKind.SCAN_NO_TEXT_LAYER, f"Valid PDF ({pages} pages) with no extractable text layer", text, pages, pdf_meta, "pypdf"
                return AnomalyKind.NONE, "", text, pages, pdf_meta, "pypdf"
            except Exception as exc:
                if b"%%EOF" not in raw:
                    return AnomalyKind.CORRUPT_PDF, f"Corrupt PDF stream: {exc}", "", 0, {}, "pypdf"

        return cls._stdlib_pdf_scan(raw)

    @classmethod
    def _stdlib_pdf_scan(cls, raw: bytes) -> tuple[AnomalyKind, str, str, int, dict[str, Any], str]:
        if b"%%EOF" not in raw and b"endobj" not in raw:
            return AnomalyKind.CORRUPT_PDF, "Truncated PDF lacking endobj/%%EOF markers", "", 0, {}, "stdlib_pdf"
        page_count = max(len(re.findall(rb"/Type\s*/Page\b", raw)), 1 if b"/Pages" in raw else 0)
        pdf_meta: dict[str, Any] = {}
        for key, target in ((rb"/Title\s*\(([^)]{2,240})\)", "title"), (rb"/Author\s*\(([^)]{2,160})\)", "authors")):
            m = re.search(key, raw)
            if m:
                val = m.group(1).decode("latin-1", errors="ignore").strip()
                if val:
                    pdf_meta[target] = [val] if target == "authors" else val
        pieces: list[str] = []
        for sm in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.DOTALL):
            blob = sm.group(1)
            decoded = blob
            try:
                decoded = zlib.decompress(blob)
            except zlib.error:
                pass
            if b"BT" in decoded or b"Tj" in decoded or b"TJ" in decoded:
                for tm in re.finditer(rb"\(([^()\\]{2,400})\)", decoded):
                    seg = tm.group(1).decode("latin-1", errors="ignore").strip()
                    if any(ch.isalpha() for ch in seg):
                        pieces.append(seg)
        text = "\n".join(pieces).strip()
        alnum = sum(1 for ch in text if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
        if alnum < 15:
            has_img = b"/Image" in raw or b"/XObject" in raw or page_count >= 1
            if has_img:
                return AnomalyKind.SCAN_NO_TEXT_LAYER, "Valid PDF container without extractable text stream", text, page_count, pdf_meta, "stdlib_pdf"
            return AnomalyKind.CORRUPT_PDF, "PDF lacks valid page/text/image structures", "", 0, pdf_meta, "stdlib_pdf"
        return AnomalyKind.NONE, "", text, page_count, pdf_meta, "stdlib_pdf"


class SipCorpusScanner:
    """Deterministic read-only scanner producing an OAIS SIP audit bundle."""

    def __init__(self, input_dir: Path, case_path: Path | None = None) -> None:
        self.input_dir = input_dir
        self.case_path = case_path if case_path is not None else (input_dir / "case.json")

    @staticmethod
    def hash_file_streaming(path: Path, cap_bytes: int = DEFAULT_HASH_CAP) -> tuple[str | None, bool, int, str | None]:
        try:
            st = path.stat()
            size = st.st_size
            hasher = hashlib.sha256()
            remaining = cap_bytes if size > cap_bytes else size
            truncated = size > cap_bytes
            with path.open("rb") as fh:
                while remaining > 0:
                    chunk = fh.read(min(CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    hasher.update(chunk)
                    remaining -= len(chunk)
            return hasher.hexdigest(), truncated, size, None
        except OSError as exc:
            return None, False, 0, str(exc)

    def capture_immutability_snapshot(self, cap_bytes: int = DEFAULT_HASH_CAP) -> InputImmutabilitySnapshot:
        if not self.input_dir.is_dir():
            return InputImmutabilitySnapshot(False, {}, hashlib.sha256(b"MISSING").hexdigest(), 0)
        digests: dict[str, tuple[int, int, str | None]] = {}
        tree_hash = hashlib.sha256()
        for rel, fpath in self._walk_all_regular_files(self.input_dir, max_depth=DEFAULT_MAX_DEPTH):
            try:
                st = fpath.stat()
                sha, _, sz, _ = self.hash_file_streaming(fpath, cap_bytes=cap_bytes)
                digests[rel] = (sz, st.st_mtime_ns, sha)
                tree_hash.update(f"{rel}|{sz}|{st.st_mtime_ns}|{sha or 'NONE'}\n".encode("utf-8"))
            except OSError:
                digests[rel] = (-1, -1, None)
                tree_hash.update(f"{rel}|ERR\n".encode("utf-8"))
        return InputImmutabilitySnapshot(True, digests, tree_hash.hexdigest(), len(digests))

    @staticmethod
    def _walk_all_regular_files(root: Path, max_depth: int) -> Iterator[tuple[str, Path]]:
        def _recurse(curr: Path, depth: int) -> Iterator[tuple[str, Path]]:
            if depth > max_depth:
                return
            try:
                entries = sorted(os.scandir(curr), key=lambda e: e.name)
            except OSError:
                return
            for entry in entries:
                ep = Path(entry.path)
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    yield from _recurse(ep, depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    yield ep.relative_to(root).as_posix(), ep

        yield from _recurse(root, 0)

    def _load_case_and_task(self) -> tuple[bool, str | None, dict[str, Any], str]:
        case_data: dict[str, Any] = {}
        case_loaded = False
        case_error: str | None = None
        if not self.case_path.is_file():
            case_error = f"case.json not found at {self.case_path.name}"
        else:
            try:
                parsed = json.loads(self.case_path.read_text(encoding="utf-8-sig"))
                if isinstance(parsed, dict):
                    case_data = parsed
                    case_loaded = True
                else:
                    case_error = "case.json root must be a JSON object"
            except Exception as exc:
                case_error = f"invalid case.json: {exc}"
        task_path = self.input_dir / "task.md"
        task_text = ""
        if task_path.is_file():
            try:
                task_text = task_path.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                task_text = ""
        return case_loaded, case_error, case_data, task_text

    def _discover_material_roots(self, case_data: dict[str, Any]) -> list[Path]:
        if not self.input_dir.is_dir():
            return []
        roots: list[Path] = []
        declared = case_data.get("materials")
        if isinstance(declared, list):
            for item in declared:
                if isinstance(item, str) and item.strip():
                    cand = (self.input_dir / item.strip()).resolve()
                    if cand.exists() and not cand.is_symlink():
                        roots.append(cand)
        if not roots:
            mat = self.input_dir / "materials"
            if mat.is_dir() and not mat.is_symlink():
                roots.append(mat.resolve())
            else:
                roots.append(self.input_dir.resolve())
        return roots

    @staticmethod
    def _classify_category(rel: str, is_sidecar: bool) -> str:
        if is_sidecar:
            return "sidecars"
        parts_low = [p.lower() for p in Path(rel).parts[:-1]]
        ext = Path(rel).suffix.lower()
        base = EXT_CATEGORY_TABLE.get(ext, "misc")
        if base in {"documents", "papers"}:
            if any(any(h in part for h in NOTE_DIR_HINTS) for part in parts_low):
                return "notes"
            if any(any(h in part for h in PAPER_DIR_HINTS) for part in parts_low):
                return "papers"
        return base

    @staticmethod
    def _parse_stem_and_revision(filename: str) -> tuple[str, str | None, tuple[int, int, int]]:
        base = filename[:-10] if filename.lower().endswith(".meta.json") else Path(filename).stem
        norm = unicodedata.normalize("NFC", base)
        stage_rank = 0
        major = 0
        minor = 0
        labels: list[str] = []
        cleaned = norm
        has_final = False
        has_draft = False
        for tag, pat in REVISION_TOKEN_PATTERNS:
            m = pat.search(cleaned)
            if not m:
                continue
            match tag:
                case "final":
                    has_final = True
                    labels.append(m.group(1).lower())
                case "draft":
                    has_draft = True
                    labels.append(m.group(1).lower())
                case "rc":
                    stage_rank = max(stage_rank, 60)
                    major = max(major, int(m.group(1)))
                    labels.append(f"rc{m.group(1)}")
                case "rev":
                    stage_rank = max(stage_rank, 40)
                    major = max(major, int(m.group(1)))
                    labels.append(f"rev{m.group(1)}")
                case "ver":
                    stage_rank = max(stage_rank, 20)
                    major = max(major, int(m.group(1)))
                    minor = max(minor, int(m.group(2) or 0))
                    labels.append(f"v{m.group(1)}" + (f".{m.group(2)}" if m.group(2) else ""))
            cleaned = pat.sub(" ", cleaned)
        if has_final:
            stage_rank = 90 if major > 0 else 95
        elif has_draft:
            stage_rank = 10
        stem_tokens = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", cleaned.lower())
        stem_key = " ".join(stem_tokens).strip() or norm.lower()
        rev_label = "_".join(labels) if labels else None
        return stem_key, rev_label, (stage_rank, major, minor)

    def _load_global_metadata_table(self) -> dict[str, dict[str, Any]]:
        table: dict[str, dict[str, Any]] = {}
        if not self.input_dir.is_dir():
            return table
        for cand_dir in (self.input_dir, self.input_dir / "materials"):
            mj = cand_dir / "metadata.json"
            if mj.is_file() and not mj.is_symlink():
                try:
                    raw = json.loads(mj.read_text(encoding="utf-8-sig"))
                    if isinstance(raw, dict):
                        for k, v in raw.items():
                            if isinstance(v, dict):
                                table[str(k).strip().lower()] = v
                    elif isinstance(raw, list):
                        for row in raw:
                            if isinstance(row, dict):
                                key = row.get("file") or row.get("filename") or row.get("source_rel") or row.get("path")
                                if key:
                                    table[str(key).strip().lower()] = row
                except Exception:
                    pass
            mc = cand_dir / "metadata.csv"
            if mc.is_file() and not mc.is_symlink():
                try:
                    with mc.open("r", encoding="utf-8-sig", newline="") as fh:
                        for row in csv.DictReader(fh):
                            key = row.get("file") or row.get("filename") or row.get("source_rel") or row.get("path")
                            if key:
                                table[str(key).strip().lower()] = {k: v for k, v in row.items() if v}
                except Exception:
                    pass
        return table

    @staticmethod
    def _parse_bibtex(text: str, source_rel: str) -> dict[str, dict[str, Any]]:
        entries: dict[str, dict[str, Any]] = {}
        for m in BIB_ENTRY_PATTERN.finditer(text):
            entry_type = m.group(1).lower()
            cite_key = m.group(2).strip()
            body = m.group(3)
            fields: dict[str, Any] = {"entry_type": entry_type, "citation_key": cite_key, "source_rel": source_rel}
            for fm in BIB_FIELD_PATTERN.finditer(body):
                fk = fm.group(1).strip().lower()
                fv = (fm.group(2) or fm.group(3) or fm.group(4) or "").strip()
                fv = re.sub(r"\s+", " ", fv).replace("{", "").replace("}", "")
                if fk == "author":
                    fields["authors"] = [a.strip() for a in re.split(r"\s+and\s+", fv) if a.strip()]
                elif fk == "year":
                    ym = YEAR_PATTERN.search(fv)
                    fields["year"] = int(ym.group(1)) if ym else fv
                else:
                    fields[fk] = fv
            entries[cite_key] = fields
        return entries

    @staticmethod
    def _extract_content_fields(text: str, pre_meta: dict[str, Any]) -> dict[str, Any]:
        found: dict[str, Any] = dict(pre_meta)
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()][:60]
        for ln in lines:
            if "title" not in found:
                if ln.startswith("# "):
                    found["title"] = ln.lstrip("#").strip()
                else:
                    m_t = re.match(r"^(?:title|标题)\s*[:：]\s*(.+)$", ln, re.I)
                    if m_t:
                        found["title"] = m_t.group(1).strip()
            if "authors" not in found:
                m_a = re.match(r"^(?:authors?|creator|作者)\s*[:：]\s*(.+)$", ln, re.I)
                if m_a:
                    found["authors"] = [a.strip() for a in re.split(r"[;；,，、]|\s+and\s+", m_a.group(1)) if a.strip()]
            if "year" not in found:
                m_y = re.match(r"^(?:year|date|年份|日期)\s*[:：]\s*(.+)$", ln, re.I)
                if m_y:
                    ym = YEAR_PATTERN.search(m_y.group(1))
                    if ym:
                        found["year"] = int(ym.group(1))
            if "journal" not in found:
                m_j = re.match(r"^(?:journal|venue|期刊)\s*[:：]\s*(.+)$", ln, re.I)
                if m_j:
                    found["journal"] = m_j.group(1).strip()
            if "project" not in found:
                m_p = re.match(r"^(?:project|项目)\s*[:：]\s*(.+)$", ln, re.I)
                if m_p:
                    found["project"] = m_p.group(1).strip()
            if "instrument" not in found:
                m_i = re.match(r"^(?:instrument|仪器)\s*[:：]\s*(.+)$", ln, re.I)
                if m_i:
                    found["instrument"] = m_i.group(1).strip()
        dm = DOI_PATTERN.search(text)
        if dm and "doi" not in found:
            found["doi"] = dm.group(1).rstrip(".,;)")
        return found

    @staticmethod
    def _extract_filename_fields(filename: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        stem = Path(filename).stem
        m_struct = re.match(r"^(19\d{2}|20[0-3]\d)[_\-\s]+([A-Za-z\u4e00-\u9fff]{2,24})[_\-\s]+([A-Za-z0-9\u4e00-\u9fff_\-\s]+)$", stem)
        if m_struct:
            out["year"] = int(m_struct.group(1))
            out["authors"] = [m_struct.group(2)]
            raw_topic = re.sub(r"(?:^|[_\-\s])(?:v\d+|rev\d+|final|draft|rc\d+)(?=$|[_\-\s])", " ", m_struct.group(3), flags=re.I)
            topic = re.sub(r"[_\-\s]+", " ", raw_topic).strip()
            if len(topic) >= 3:
                out["title"] = topic
        else:
            ym = YEAR_PATTERN.search(stem)
            if ym:
                out["year"] = int(ym.group(1))
        return out

    @staticmethod
    def _match_bibtex(rec: FileAuditRecord, bib_index: dict[str, dict[str, Any]], content_fields: dict[str, Any]) -> dict[str, Any] | None:
        if not bib_index:
            return None
        c_doi = str(content_fields.get("doi") or "").lower().strip()
        if c_doi:
            for entry in bib_index.values():
                if str(entry.get("doi") or "").lower().strip() == c_doi:
                    return entry
        stem_toks = set(re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", rec.stem_key.lower()))
        if not stem_toks:
            return None
        best_score = 0
        best_entry: dict[str, Any] | None = None
        for entry in bib_index.values():
            hay = " ".join(
                [
                    str(entry.get("citation_key") or ""),
                    str(entry.get("title") or ""),
                    " ".join(entry.get("authors") or []),
                    str(entry.get("year") or ""),
                ]
            ).lower()
            htoks = set(re.findall(r"[a-z0-9]{3,}|[\u4e00-\u9fff]{2,}", hay))
            overlap = len(stem_toks & htoks)
            if overlap >= 2 and overlap > best_score:
                best_score = overlap
                best_entry = entry
        return best_entry

    def scan(self) -> ScanBundle:
        case_loaded, case_error, case_data, task_text = self._load_case_and_task()
        policy = VaultPolicy.from_case(case_data)
        pre_snapshot = self.capture_immutability_snapshot(cap_bytes=policy.hash_cap_bytes)

        records: list[FileAuditRecord] = []
        skips: list[dict[str, Any]] = []
        uncertainties: list[dict[str, Any]] = []
        citation_index: dict[str, dict[str, Any]] = {}
        cap_triggered = False

        if not self.input_dir.is_dir():
            return ScanBundle(
                input_dir=self.input_dir,
                case_path=self.case_path,
                case_loaded=False,
                case_error=case_error or f"input directory missing: {self.input_dir}",
                case_data={},
                task_text="",
                policy=policy,
                records=[],
                skips=[{"source_rel": str(self.input_dir), "reason": "input_dir_missing", "detail": "Input directory does not exist"}],
                uncertainties=[{"kind": "input_dir_missing", "item": str(self.input_dir), "detail": "Cannot scan absent directory"}],
                citation_index={},
                pre_snapshot=pre_snapshot,
            )

        roots = self._discover_material_roots(case_data)
        visited_rels: set[str] = set()
        control_names = {"case.json", "task.md"}

        def _visit_dir(cur: Path, depth: int) -> None:
            nonlocal cap_triggered
            if depth > policy.max_depth:
                cap_triggered = True
                rel_d = cur.relative_to(self.input_dir.resolve()).as_posix()
                skips.append({"source_rel": rel_d, "reason": "depth_cap", "detail": f"Exceeded max_depth={policy.max_depth}"})
                uncertainties.append({"kind": "depth_cap", "item": rel_d, "detail": f"Directory depth > {policy.max_depth}"})
                return
            try:
                entries = sorted(os.scandir(cur), key=lambda e: e.name)
            except OSError as exc:
                rel_d = cur.relative_to(self.input_dir.resolve()).as_posix()
                skips.append({"source_rel": rel_d, "reason": "unreadable_directory", "detail": str(exc)})
                return

            effective_children = 0
            for entry in entries:
                ep = Path(entry.path)
                rel = ep.resolve(strict=False).relative_to(self.input_dir.resolve()).as_posix() if not entry.is_symlink() else (
                    (cur / entry.name).relative_to(self.input_dir.resolve()).as_posix()
                )
                if cur == self.input_dir.resolve() and entry.name in control_names:
                    continue
                effective_children += 1
                if entry.is_symlink():
                    skips.append({"source_rel": rel, "reason": "symlink", "detail": "Symlink not followed for OAIS read-only safety"})
                    continue
                if entry.is_dir(follow_symlinks=False):
                    _visit_dir(ep, depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    if rel in visited_rels:
                        continue
                    if len(records) >= policy.max_files:
                        cap_triggered = True
                        skips.append({"source_rel": rel, "reason": "file_cap_reached", "detail": f"Exceeded max_files={policy.max_files}"})
                        uncertainties.append({"kind": "file_cap_reached", "item": rel, "detail": f"File cap {policy.max_files} reached"})
                        return
                    visited_rels.add(rel)
                    records.append(self._inspect_single_file(ep, rel, policy))

            if effective_children == 0 and cur != self.input_dir.resolve():
                rel_d = cur.relative_to(self.input_dir.resolve()).as_posix()
                skips.append({"source_rel": rel_d, "reason": "empty_directory", "detail": "Directory contains no files"})

        for root in roots:
            if root.is_dir():
                _visit_dir(root, 0)
            elif root.is_file():
                rel = root.relative_to(self.input_dir.resolve()).as_posix()
                if rel not in visited_rels and root.name not in control_names:
                    visited_rels.add(rel)
                    records.append(self._inspect_single_file(root, rel, policy))

        records.sort(key=lambda r: r.source_rel)

        # Populate BibTeX index and sidecar map
        valid_sidecars: dict[str, FileAuditRecord] = {}
        for rec in records:
            if rec.ext == ".bib" and rec.readable and rec.extracted_text:
                citation_index.update(self._parse_bibtex(rec.extracted_text, rec.source_rel))
            if rec.is_sidecar:
                if rec.anomaly == AnomalyKind.MALFORMED_SIDECAR_JSON:
                    skips.append({"source_rel": rec.source_rel, "reason": "invalid_sidecar_json", "detail": rec.anomaly_detail})
                    uncertainties.append({"kind": "invalid_sidecar_json", "item": rec.source_rel, "detail": rec.anomaly_detail})
                elif rec.sidecar_payload is not None:
                    base_target = rec.source_rel[:-10]
                    valid_sidecars[base_target.lower()] = rec
                    valid_sidecars[Path(base_target).name.lower()] = rec
                    valid_sidecars[Path(base_target).stem.lower()] = rec
            if not rec.readable:
                skips.append({"source_rel": rec.source_rel, "reason": "unreadable", "detail": rec.anomaly_detail})
            elif rec.anomaly == AnomalyKind.ZERO_BYTE:
                uncertainties.append({"kind": "zero_byte_file", "item": rec.source_rel, "detail": "Zero-byte file quarantined; excluded from dedup and metadata inference"})
            elif rec.anomaly in {AnomalyKind.CORRUPT_PDF, AnomalyKind.ENCRYPTED_PDF, AnomalyKind.SCAN_NO_TEXT_LAYER}:
                uncertainties.append({"kind": rec.anomaly.value.lower(), "item": rec.source_rel, "detail": rec.anomaly_detail})
            if rec.hash_truncated:
                uncertainties.append({"kind": "hash_truncated", "item": rec.source_rel, "detail": f"File exceeds {policy.hash_cap_bytes} B; prefix SHA-256 only"})

        global_table = self._load_global_metadata_table()
        self._resolve_metadata_for_all(records, valid_sidecars, global_table, citation_index, case_data, policy)

        return ScanBundle(
            input_dir=self.input_dir,
            case_path=self.case_path,
            case_loaded=case_loaded,
            case_error=case_error,
            case_data=case_data,
            task_text=task_text,
            policy=policy,
            records=records,
            skips=skips,
            uncertainties=uncertainties,
            citation_index=citation_index,
            pre_snapshot=pre_snapshot,
            cap_triggered=cap_triggered,
        )

    def _inspect_single_file(self, fpath: Path, source_rel: str, policy: VaultPolicy) -> FileAuditRecord:
        filename = fpath.name
        is_sidecar = filename.lower().endswith(".meta.json")
        ext = ".meta.json" if is_sidecar else fpath.suffix.lower()
        category = self._classify_category(source_rel, is_sidecar)
        stem_key, rev_label, rev_rank = self._parse_stem_and_revision(filename)

        try:
            st = fpath.stat()
            size = st.st_size
            mtime_ns = st.st_mtime_ns
            mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            mode_octal = f"0{stat.S_IMODE(st.st_mode):03o}"
            writable = os.access(fpath, os.W_OK)
        except OSError as exc:
            return FileAuditRecord(
                source_rel=source_rel,
                abs_path=fpath,
                filename=filename,
                ext=ext,
                bytes_size=0,
                mtime_iso="",
                mtime_ns=0,
                sha256=None,
                hash_truncated=False,
                readable=False,
                mode_octal="0000",
                writable=False,
                category=category,
                is_sidecar=is_sidecar,
                anomaly=AnomalyKind.UNREADABLE_FILE,
                anomaly_detail=str(exc),
                stem_key=stem_key,
                rev_label=rev_label,
                rev_rank=rev_rank,
            )

        sha, truncated, _, hash_err = self.hash_file_streaming(fpath, cap_bytes=policy.hash_cap_bytes)
        if hash_err is not None or sha is None:
            return FileAuditRecord(
                source_rel=source_rel,
                abs_path=fpath,
                filename=filename,
                ext=ext,
                bytes_size=size,
                mtime_iso=mtime_iso,
                mtime_ns=mtime_ns,
                sha256=None,
                hash_truncated=False,
                readable=False,
                mode_octal=mode_octal,
                writable=writable,
                category=category,
                is_sidecar=is_sidecar,
                anomaly=AnomalyKind.UNREADABLE_FILE,
                anomaly_detail=hash_err or "unreadable file",
                stem_key=stem_key,
                rev_label=rev_label,
                rev_rank=rev_rank,
            )

        anomaly = AnomalyKind.HASH_TRUNCATED if truncated else AnomalyKind.NONE
        anomaly_detail = "Prefix SHA-256 only (>64 MiB)" if truncated else ""
        extracted_text = ""
        text_engine = "none"
        page_count = 0
        sidecar_payload: dict[str, Any] | None = None
        declared_supersedes: list[str] = []

        if size == 0:
            anomaly = AnomalyKind.ZERO_BYTE
            anomaly_detail = "Zero-byte empty file"
        elif is_sidecar:
            txt, text_engine = _GuardedExtractor.extract_text_file(fpath)
            extracted_text = txt
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, dict):
                    sidecar_payload = parsed
                    for sk in ("supersedes", "replaces", "previous_version", "derived_from"):
                        sv = parsed.get(sk)
                        if isinstance(sv, str) and sv.strip():
                            declared_supersedes.append(sv.strip())
                        elif isinstance(sv, list):
                            declared_supersedes.extend(str(x).strip() for x in sv if str(x).strip())
                else:
                    anomaly = AnomalyKind.MALFORMED_SIDECAR_JSON
                    anomaly_detail = "Sidecar JSON root is not an object"
            except Exception as exc:
                anomaly = AnomalyKind.MALFORMED_SIDECAR_JSON
                anomaly_detail = f"Malformed JSON sidecar: {exc}"
        elif ext == ".pdf":
            pdf_anom, pdf_det, pdf_txt, pages, _, pdf_eng = _GuardedExtractor.inspect_pdf(fpath, size)
            if pdf_anom != AnomalyKind.NONE:
                anomaly = pdf_anom
                anomaly_detail = pdf_det
            extracted_text = pdf_txt
            page_count = pages
            text_engine = pdf_eng
        elif ext == ".docx":
            dtxt, _, deng = _GuardedExtractor.extract_docx(fpath)
            extracted_text = dtxt
            text_engine = deng
        elif ext in {".md", ".txt", ".csv", ".tsv", ".bib", ".json", ".tex", ".yaml", ".yml", ".py", ".r", ".sh", ".sql", ".ris"}:
            extracted_text, text_engine = _GuardedExtractor.extract_text_file(fpath)

        return FileAuditRecord(
            source_rel=source_rel,
            abs_path=fpath,
            filename=filename,
            ext=ext,
            bytes_size=size,
            mtime_iso=mtime_iso,
            mtime_ns=mtime_ns,
            sha256=sha,
            hash_truncated=truncated,
            readable=True,
            mode_octal=mode_octal,
            writable=writable,
            category=category,
            is_sidecar=is_sidecar,
            anomaly=anomaly,
            anomaly_detail=anomaly_detail,
            extracted_text=extracted_text,
            text_engine=text_engine,
            page_count=page_count,
            stem_key=stem_key,
            rev_label=rev_label,
            rev_rank=rev_rank,
            sidecar_payload=sidecar_payload,
            declared_supersedes=declared_supersedes,
        )

    def _resolve_metadata_for_all(
        self,
        records: list[FileAuditRecord],
        valid_sidecars: dict[str, FileAuditRecord],
        global_table: dict[str, dict[str, Any]],
        citation_index: dict[str, dict[str, Any]],
        case_data: dict[str, Any],
        policy: VaultPolicy,
    ) -> None:
        all_fields = ("title", "authors", "year", "doi", "journal", "project", "instrument")
        case_meta = case_data.get("metadata") if isinstance(case_data.get("metadata"), dict) else {}
        case_defaults = {
            "project": case_data.get("project") or case_meta.get("project"),
            "instrument": case_data.get("instrument") or case_meta.get("instrument"),
        }

        for rec in records:
            if rec.is_quarantined or not rec.readable:
                rec.metadata = {k: MetadataSlot(None, None, 0) for k in all_fields}
                rec.dc_metadata = {DC_FIELD_MAP[k]: None for k in all_fields}
                rec.unresolved_fields = list(policy.required_metadata) if not rec.is_sidecar else []
                continue

            paired_sc = (
                valid_sidecars.get(rec.source_rel.lower())
                or valid_sidecars.get(rec.filename.lower())
                or valid_sidecars.get(Path(rec.filename).stem.lower())
            )
            sc_dict = paired_sc.sidecar_payload if (paired_sc and paired_sc.sidecar_payload and not rec.is_sidecar) else (
                rec.sidecar_payload if rec.is_sidecar else None
            )
            if paired_sc and paired_sc.declared_supersedes and not rec.is_sidecar:
                rec.declared_supersedes.extend(paired_sc.declared_supersedes)

            tbl_dict = (
                global_table.get(rec.source_rel.lower())
                or global_table.get(rec.filename.lower())
            )

            pre_doc_meta: dict[str, Any] = {}
            if rec.ext == ".pdf":
                _, _, _, _, pre_doc_meta, _ = _GuardedExtractor.inspect_pdf(rec.abs_path, rec.bytes_size)
            elif rec.ext == ".docx":
                _, pre_doc_meta, _ = _GuardedExtractor.extract_docx(rec.abs_path)
            content_fields = self._extract_content_fields(rec.extracted_text, pre_doc_meta) if rec.extracted_text or pre_doc_meta else {}
            bib_match = self._match_bibtex(rec, citation_index, content_fields)
            fn_fields = self._extract_filename_fields(rec.filename)

            tiers: tuple[tuple[ProvenanceTier, dict[str, Any] | None], ...] = (
                (ProvenanceTier.SIDECAR, sc_dict),
                (ProvenanceTier.METADATA_TABLE, tbl_dict),
                (ProvenanceTier.BIBTEX, bib_match),
                (ProvenanceTier.CONTENT, content_fields),
                (ProvenanceTier.FILENAME, fn_fields),
                (ProvenanceTier.CASE_JSON, case_defaults),
            )

            resolved: dict[str, MetadataSlot] = {}
            for fld in all_fields:
                slot = MetadataSlot(None, None, 0)
                for tier, src_map in tiers:
                    if not src_map:
                        continue
                    val = src_map.get(fld)
                    if fld == "authors" and val is None:
                        val = src_map.get("author")
                    if val is None or val == "" or val == []:
                        continue
                    if fld == "authors" and isinstance(val, str):
                        val = [a.strip() for a in re.split(r"[;；,，]|\s+and\s+", val) if a.strip()]
                    elif fld == "year" and not isinstance(val, int):
                        ym = YEAR_PATTERN.search(str(val))
                        val = int(ym.group(1)) if ym else val
                    slot = MetadataSlot(val, tier.value, TIER_CONFIDENCE[tier])
                    break
                resolved[fld] = slot

            rec.metadata = resolved
            rec.dc_metadata = {DC_FIELD_MAP[k]: resolved[k].value for k in all_fields}
            if not rec.is_sidecar:
                rec.unresolved_fields = [f for f in policy.required_metadata if resolved.get(f, MetadataSlot()).value is None]
