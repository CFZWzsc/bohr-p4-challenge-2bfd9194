"""Read-only corpus scanner, streaming SHA-256 digester, quarantine triage, and guarded parsers."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import stat
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# Gate-C guarded optional dependencies (strict pure-stdlib fallback if absent)
try:
    import fitz as _OPT_FITZ  # type: ignore
except ImportError:
    _OPT_FITZ = None

try:
    import pypdf as _OPT_PYPDF  # type: ignore
except ImportError:
    _OPT_PYPDF = None

try:
    import docx as _OPT_DOCX  # type: ignore
except ImportError:
    _OPT_DOCX = None

try:
    import openpyxl as _OPT_OPENPYXL  # type: ignore
except ImportError:
    _OPT_OPENPYXL = None

CHUNK_BYTES = 1024 * 1024
DEFAULT_HASH_CAP = 64 * 1024 * 1024
DEFAULT_MAX_FILES = 5000
DEFAULT_MAX_DEPTH = 32
TEXT_SNIFF_LIMIT = 16384

SKIP_DIR_NAMES = frozenset({
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".cache",
    ".pytest_cache",
})
META_SKIP_ROOT_FILES = frozenset({"case.json", "task.md"})
PLAIN_TEXT_SUFFIXES = frozenset({
    ".md",
    ".txt",
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".bib",
    ".tex",
    ".rst",
    ".ini",
    ".cfg",
    ".toml",
    ".py",
    ".r",
    ".sh",
    ".sql",
})

EXT_BUCKET_TABLE: dict[str, str] = {
    ".pdf": "documents",
    ".md": "documents",
    ".txt": "documents",
    ".doc": "documents",
    ".docx": "documents",
    ".rtf": "documents",
    ".tex": "documents",
    ".odt": "documents",
    ".bib": "documents",
    ".csv": "data",
    ".tsv": "data",
    ".xlsx": "data",
    ".xls": "data",
    ".json": "data",
    ".jsonl": "data",
    ".parquet": "data",
    ".h5": "data",
    ".hdf5": "data",
    ".nc": "data",
    ".dat": "data",
    ".yaml": "data",
    ".yml": "data",
    ".png": "images",
    ".jpg": "images",
    ".jpeg": "images",
    ".tif": "images",
    ".tiff": "images",
    ".svg": "images",
    ".eps": "images",
    ".webp": "images",
    ".bmp": "images",
    ".zip": "archives",
    ".tar": "archives",
    ".gz": "archives",
    ".tgz": "archives",
    ".bz2": "archives",
    ".xz": "archives",
    ".7z": "archives",
    ".py": "code",
    ".r": "code",
    ".m": "code",
    ".jl": "code",
    ".sh": "code",
    ".sql": "code",
    ".ipynb": "code",
    ".c": "code",
    ".cpp": "code",
    ".h": "code",
}

DOI_PATTERN = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")
YEAR_PATTERN = re.compile(r"(?<!\d)(19[5-9]\d|20[0-3]\d)(?!\d)")
PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
PDF_LIT_TEXT_RE = re.compile(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)")


@dataclass
class ScanPolicy:
    hash_cap_bytes: int = DEFAULT_HASH_CAP
    max_files: int = DEFAULT_MAX_FILES
    max_depth: int = DEFAULT_MAX_DEPTH
    max_stem_chars: int = 120
    max_rel_target_chars: int = 240
    target_template: str = "{project}/{category}/{filename}"
    archive_template: str = "{project}/_archive/{category}/{filename}"
    sidecar_template: str = "{project}/_metadata/{filename}"
    quarantine_template: str = "{project}/_quarantine/{filename}"
    allow_move_requested: bool = False
    required_metadata: list[str] = field(default_factory=lambda: ["title", "authors", "year"])

    @classmethod
    def from_case(cls, case_obj: dict[str, Any]) -> "ScanPolicy":
        pol_raw = case_obj.get("policy") if isinstance(case_obj.get("policy"), dict) else {}
        req_raw = case_obj.get("required_metadata")
        req_fields = (
            [str(x).strip() for x in req_raw if str(x).strip()]
            if isinstance(req_raw, list) and req_raw
            else ["title", "authors", "year"]
        )
        return cls(
            hash_cap_bytes=max(1024, int(pol_raw.get("max_hash_bytes", DEFAULT_HASH_CAP))),
            max_files=max(1, int(pol_raw.get("max_files", DEFAULT_MAX_FILES))),
            max_depth=max(1, int(pol_raw.get("max_depth", DEFAULT_MAX_DEPTH))),
            max_stem_chars=max(24, int(pol_raw.get("max_stem_chars", 120))),
            max_rel_target_chars=max(80, int(pol_raw.get("max_target_path_chars", 240))),
            target_template=str(pol_raw.get("target_template") or "{project}/{category}/{filename}"),
            archive_template=str(pol_raw.get("archive_template") or "{project}/_archive/{category}/{filename}"),
            sidecar_template=str(pol_raw.get("sidecar_template") or "{project}/_metadata/{filename}"),
            quarantine_template=str(pol_raw.get("quarantine_template") or "{project}/_quarantine/{filename}"),
            allow_move_requested=bool(pol_raw.get("allow_move", False)),
            required_metadata=req_fields,
        )


@dataclass
class FileSpecimen:
    source_rel: str
    abs_path: Path
    size_bytes: int
    mtime_ns: int
    mtime_iso: str
    mode_octal: str
    writable: bool
    depth: int
    suffix: str
    category: str
    readable: bool
    sha256: str | None
    hash_truncated: bool
    is_sidecar: bool = False
    sidecar_valid: bool | None = None
    sidecar_payload: dict[str, Any] | None = None
    quarantine_code: str | None = None
    quarantine_note: str | None = None
    content_status: str = "not_applicable"
    content_text: str = ""
    content_hints: dict[str, Any] = field(default_factory=dict)


@dataclass
class CorpusSnapshot:
    input_dir: Path
    materials_roots: list[Path]
    case_obj: dict[str, Any]
    case_error: str | None
    task_text: str
    policy: ScanPolicy
    specimens: list[FileSpecimen]
    skipped: list[dict[str, Any]]
    quarantine: list[dict[str, Any]]
    uncertainty: list[dict[str, Any]]
    global_meta_table: dict[str, dict[str, Any]]
    immutability_baseline: dict[str, dict[str, Any]]
    caps_triggered: list[str]
    extractor_backends: dict[str, str]


def iso_from_ns(ns: int) -> str:
    sec = ns / 1_000_000_000.0
    dt = datetime.fromtimestamp(sec, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_extension(name: str) -> str:
    low = name.lower()
    if low.endswith(".meta.json"):
        return "metadata"
    suf = Path(low).suffix
    return EXT_BUCKET_TABLE.get(suf, "other")


def stream_sha256(path: Path, cap_bytes: int) -> tuple[str | None, bool, str | None]:
    """Compute streaming 1 MiB SHA-256 with optional prefix cap. Never raises."""
    digest = hashlib.sha256()
    consumed = 0
    truncated = False
    try:
        st_size = path.stat().st_size
        with path.open("rb") as fh:
            while True:
                remaining = cap_bytes - consumed
                if remaining <= 0:
                    if st_size > consumed:
                        truncated = True
                    break
                block = fh.read(min(CHUNK_BYTES, remaining))
                if not block:
                    break
                digest.update(block)
                consumed += len(block)
            if not truncated and st_size > consumed:
                truncated = True
        return digest.hexdigest(), truncated, None
    except OSError as exc:
        return None, False, f"{type(exc).__name__}: {str(exc)[:200]}"


def decode_utf8_fallback(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_bibtex_text(text: str) -> dict[str, Any]:
    """Pure-stdlib BibTeX key/field harvester for .bib files."""
    entries: list[dict[str, str]] = []
    block_re = re.compile(r"@([A-Za-z]+)\s*\{\s*([^,\s]+)\s*,(.*?)\n\}", re.DOTALL)
    field_re = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:\{((?:[^{}]|\{[^{}]*\})*)\}|\"([^\"]*)\"|(\d+))")
    for m in block_re.finditer(text):
        rec: dict[str, str] = {"entry_type": m.group(1).lower(), "cite_key": m.group(2).strip()}
        for fm in field_re.finditer(m.group(3)):
            k = fm.group(1).lower()
            v = next((g for g in fm.groups()[1:] if g is not None), "").strip()
            rec[k] = re.sub(r"\s+", " ", v)
        entries.append(rec)
    hints: dict[str, Any] = {"bib_entry_count": len(entries)}
    if entries:
        first = entries[0]
        if first.get("title"):
            hints["title"] = first["title"].strip("{}")
        if first.get("author"):
            hints["authors"] = [a.strip() for a in re.split(r"\s+and\s+", first["author"]) if a.strip()]
        if first.get("year") and first["year"].isdigit():
            hints["year"] = int(first["year"])
        if first.get("journal"):
            hints["journal"] = first["journal"]
        if first.get("doi"):
            hints["doi"] = first["doi"]
        hints["bib_keys"] = [e["cite_key"] for e in entries[:12]]
    return hints


def inspect_pdf_bytes(path: Path) -> tuple[str, str | None, str, dict[str, Any]]:
    """Return (content_status, quarantine_code, extracted_text, hints) with pure-stdlib fallback."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return "unreadable", "unreadable", "", {"error": str(exc)[:180]}

    if len(raw) == 0:
        return "zero_byte", "zero_byte", "", {}

    head = raw[:1024]
    if b"%PDF-" not in head:
        return "corrupt_pdf", "corrupt_pdf", "", {"detail": "Missing %PDF- header magic"}

    if b"/Encrypt" in raw[: min(len(raw), 262144)]:
        return "encrypted_pdf", "encrypted_pdf", "", {"detail": "PDF contains /Encrypt dictionary"}

    if b"%%EOF" not in raw[-min(len(raw), 4096) :] and len(raw) < 256:
        return "corrupt_pdf", "corrupt_pdf", "", {"detail": "Truncated PDF lacking %%EOF trailer"}

    extracted = ""
    backend = "stdlib_pdf"
    if _OPT_FITZ is not None:
        try:
            doc = _OPT_FITZ.open(str(path))
            if getattr(doc, "is_encrypted", False):
                doc.close()
                return "encrypted_pdf", "encrypted_pdf", "", {"detail": "Encrypted PDF (PyMuPDF)"}
            chunks = [page.get_text("text") or "" for page in doc[:6]]
            doc.close()
            extracted = "\n".join(chunks).strip()
            backend = "fitz"
        except Exception:
            extracted = ""
    if not extracted and _OPT_PYPDF is not None:
        try:
            reader = _OPT_PYPDF.PdfReader(str(path))
            if getattr(reader, "is_encrypted", False):
                return "encrypted_pdf", "encrypted_pdf", "", {"detail": "Encrypted PDF (pypdf)"}
            chunks = [(pg.extract_text() or "") for pg in reader.pages[:6]]
            extracted = "\n".join(chunks).strip()
            backend = "pypdf"
        except Exception:
            extracted = ""
    if not extracted:
        # Pure-stdlib FlateDecode + literal string PDF extractor
        pieces: list[str] = []
        for sm in PDF_STREAM_RE.finditer(raw[: 2 * 1024 * 1024]):
            payload = sm.group(1)
            candidate = payload
            try:
                candidate = zlib.decompress(payload)
            except Exception:
                pass
            if b"Tj" in candidate or b"TJ" in candidate or b"BT" in candidate:
                for tm in PDF_LIT_TEXT_RE.finditer(candidate):
                    s = tm.group(1).replace(rb"\(", b"(").replace(rb"\)", b")").replace(rb"\\", b"\\")
                    txt = decode_utf8_fallback(s).strip()
                    if len(txt) >= 2:
                        pieces.append(txt)
        extracted = "\n".join(pieces).strip()

    if len(extracted) < 12:
        has_image_marker = (b"/Subtype /Image" in raw) or (b"/XObject" in raw) or (b"scanned" in path.name.lower().encode())
        if b"%%EOF" not in raw and len(raw) < 512:
            return "corrupt_pdf", "corrupt_pdf", "", {"detail": "Invalid PDF structure without EOF"}
        if has_image_marker or b"/Type /Page" in raw:
            return "scanned_no_text_layer", "scanned_no_text_layer", "", {"backend": backend, "detail": "No extractable text layer"}
        return "corrupt_pdf", "corrupt_pdf", "", {"detail": "PDF lacks readable page objects"}

    return "extracted", None, extracted[:TEXT_SNIFF_LIMIT], {"backend": backend}


def inspect_docx_file(path: Path) -> tuple[str, str | None, str, dict[str, Any]]:
    try:
        if path.stat().st_size == 0:
            return "zero_byte", "zero_byte", "", {}
    except OSError as exc:
        return "unreadable", "unreadable", "", {"error": str(exc)[:160]}

    if _OPT_DOCX is not None:
        try:
            doc = _OPT_DOCX.Document(str(path))
            txt = "\n".join(p.text.strip() for p in doc.paragraphs if p.text.strip())
            return "extracted", None, txt[:TEXT_SNIFF_LIMIT], {"backend": "python-docx"}
        except Exception:
            pass
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if "word/document.xml" not in zf.namelist():
                return "corrupt_office", "corrupt_office", "", {"detail": "Missing word/document.xml"}
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        texts = [el.text.strip() for el in root.iter() if el.tag.endswith("}t") and el.text and el.text.strip()]
        return "extracted", None, "\n".join(texts)[:TEXT_SNIFF_LIMIT], {"backend": "stdlib_zipfile"}
    except Exception as exc:
        return "corrupt_office", "corrupt_office", "", {"detail": f"DOCX parse failed: {str(exc)[:140]}"}


def inspect_xlsx_file(path: Path) -> tuple[str, str | None, str, dict[str, Any]]:
    try:
        if path.stat().st_size == 0:
            return "zero_byte", "zero_byte", "", {}
    except OSError as exc:
        return "unreadable", "unreadable", "", {"error": str(exc)[:160]}
    if _OPT_OPENPYXL is not None:
        try:
            wb = _OPT_OPENPYXL.load_workbook(str(path), read_only=True, data_only=True)
            lines: list[str] = []
            for sheet in wb.sheetnames[:3]:
                ws = wb[sheet]
                for idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if idx >= 12:
                        break
                    vals = [str(v) for v in row if v is not None]
                    if vals:
                        lines.append(", ".join(vals))
            wb.close()
            return "extracted", None, "\n".join(lines)[:TEXT_SNIFF_LIMIT], {"backend": "openpyxl"}
        except Exception:
            pass
    try:
        with zipfile.ZipFile(path, "r") as zf:
            shared: list[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                shared = [el.text.strip() for el in root.iter() if el.tag.endswith("}t") and el.text and el.text.strip()]
            return "extracted", None, "\n".join(shared[:80])[:TEXT_SNIFF_LIMIT], {"backend": "stdlib_zipfile"}
    except Exception as exc:
        return "corrupt_office", "corrupt_office", "", {"detail": f"XLSX parse failed: {str(exc)[:140]}"}


def harvest_text_hints(text: str, suffix: str) -> dict[str, Any]:
    hints: dict[str, Any] = {}
    if not text.strip():
        return hints
    if suffix == ".bib":
        return parse_bibtex_text(text)

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    # Explicit key-value headers (Title:, Authors:, Year:, Journal:, DOI:, Project:, Instrument:)
    kv_map = {
        "title": re.compile(r"^(?:title|标题|题名)\s*[:：]\s*(.+)$", re.I),
        "authors": re.compile(r"^(?:authors?|作者)\s*[:：]\s*(.+)$", re.I),
        "year": re.compile(r"^(?:year|年份|出版年)\s*[:：]\s*(\d{4})\b", re.I),
        "journal": re.compile(r"^(?:journal|venue|期刊)\s*[:：]\s*(.+)$", re.I),
        "doi": re.compile(r"^(?:doi)\s*[:：]\s*(10\.\d{4,9}/\S+)", re.I),
        "project": re.compile(r"^(?:project|课题|项目)\s*[:：]\s*(.+)$", re.I),
        "instrument": re.compile(r"^(?:instrument|仪器|设备)\s*[:：]\s*(.+)$", re.I),
    }
    for ln in lines[:40]:
        cleaned = ln.lstrip("#*- ").strip()
        for field_key, pat in kv_map.items():
            if field_key in hints:
                continue
            m = pat.match(cleaned)
            if not m:
                continue
            val = m.group(1).strip()
            if field_key == "authors":
                hints[field_key] = [a.strip() for a in re.split(r"[;,，、]|\band\b", val) if a.strip()]
            elif field_key == "year":
                hints[field_key] = int(val)
            else:
                hints[field_key] = val

    if "title" not in hints and suffix in {".md", ".txt", ".tex", ".rst"}:
        for ln in lines[:12]:
            if ln.startswith("#"):
                candidate = ln.lstrip("# ").strip()
                if 3 <= len(candidate) <= 180:
                    hints["title"] = candidate
                    break
        if "title" not in hints and lines and suffix in {".md", ".txt"}:
            first_ln = lines[0]
            if not first_ln.startswith("{") and "," not in first_ln[:40] and 4 <= len(first_ln) <= 160:
                hints["title"] = first_ln

    if "doi" not in hints:
        dm = DOI_PATTERN.search(text[:4096])
        if dm:
            hints["doi"] = dm.group(1).rstrip(".,;)")
    if "year" not in hints:
        ym = YEAR_PATTERN.search(text[:2048])
        if ym:
            hints["year"] = int(ym.group(1))
    return hints


def load_global_metadata_tables(roots: list[Path], input_dir: Path) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    table: dict[str, dict[str, Any]] = {}
    issues: list[dict[str, Any]] = []
    search_dirs = list(dict.fromkeys([input_dir, *roots]))
    for d in search_dirs:
        if not d.is_dir():
            continue
        mj = d / "metadata.json"
        if mj.is_file() and not mj.is_symlink():
            try:
                raw = json.loads(mj.read_text(encoding="utf-8-sig"))
                mapping = raw.get("files") if isinstance(raw, dict) and isinstance(raw.get("files"), dict) else raw
                if isinstance(mapping, dict):
                    for k, v in mapping.items():
                        if isinstance(v, dict):
                            norm_k = str(k).replace("\\", "/").lstrip("./")
                            table[norm_k] = v
                            table[Path(norm_k).name] = v
            except Exception as exc:
                issues.append({"source_rel": mj.relative_to(input_dir).as_posix(), "reason": "invalid_metadata_table", "detail": str(exc)[:160]})
        mc = d / "metadata.csv"
        if mc.is_file() and not mc.is_symlink():
            try:
                text = decode_utf8_fallback(mc.read_bytes())
                reader = csv.DictReader(io.StringIO(text))
                for row in reader:
                    key = (row.get("source_rel") or row.get("file") or row.get("path") or row.get("filename") or "").strip()
                    if not key:
                        continue
                    norm_k = key.replace("\\", "/").lstrip("./")
                    clean_row = {k.strip(): v.strip() for k, v in row.items() if k and v and v.strip()}
                    table[norm_k] = clean_row
                    table[Path(norm_k).name] = clean_row
            except Exception as exc:
                issues.append({"source_rel": mc.relative_to(input_dir).as_posix(), "reason": "invalid_metadata_csv", "detail": str(exc)[:160]})
    return table, issues


def resolve_material_roots(input_dir: Path, case_obj: dict[str, Any]) -> list[Path]:
    """Locate configured material directories or default to /input/materials -> /input."""
    candidates: list[Path] = []
    for key in ("materials", "materials_dir", "input_dir", "data_dir", "library_dir", "inbox"):
        val = case_obj.get(key)
        raw_items = val if isinstance(val, list) else ([val] if isinstance(val, str) else [])
        for item in raw_items:
            if not isinstance(item, str) or not item.strip():
                continue
            p = Path(item)
            resolved = p if p.is_absolute() else (input_dir / p)
            if resolved.exists():
                candidates.append(resolved)
    if candidates:
        return list(dict.fromkeys(candidates))
    default_mat = input_dir / "materials"
    if default_mat.is_dir():
        return [default_mat]
    return [input_dir] if input_dir.is_dir() else []


def _walk_dfs_sorted(
    root: Path,
    input_dir: Path,
    policy: ScanPolicy,
    skipped: list[dict[str, Any]],
    caps_triggered: list[str],
) -> Iterator[tuple[Path, str, int]]:
    """Deterministic DFS traversal (ascending directory entry order, never follows symlinks)."""
    seen_files = 0

    def _recurse(curr: Path, depth: int) -> Iterator[tuple[Path, str, int]]:
        nonlocal seen_files
        if curr.is_symlink():
            rel = _safe_rel(curr, input_dir)
            skipped.append({"source_rel": rel, "reason": "symlink", "detail": "Symlink skipped per read-only safety rule"})
            return
        if curr.is_file():
            if seen_files >= policy.max_files:
                if "file_cap_reached" not in caps_triggered:
                    caps_triggered.append("file_cap_reached")
                return
            rel = _safe_rel(curr, input_dir)
            if depth == 0 and curr.name in META_SKIP_ROOT_FILES:
                return
            seen_files += 1
            yield curr, rel, depth
            return
        if not curr.is_dir():
            return
        if depth > policy.max_depth:
            if "depth_cap" not in caps_triggered:
                caps_triggered.append("depth_cap")
            skipped.append({"source_rel": _safe_rel(curr, input_dir), "reason": "depth_cap", "detail": f"Exceeded max_depth={policy.max_depth}"})
            return
        try:
            entries = sorted(curr.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            skipped.append({"source_rel": _safe_rel(curr, input_dir), "reason": "unreadable_directory", "detail": str(exc)[:180]})
            return

        effective_children = [e for e in entries if e.name not in SKIP_DIR_NAMES and not (curr == input_dir and e.name in META_SKIP_ROOT_FILES)]
        if not effective_children and curr != input_dir:
            skipped.append({"source_rel": _safe_rel(curr, input_dir), "reason": "empty_directory", "detail": "Empty directory recorded without silent omission"})
            return

        for entry in effective_children:
            if entry.is_symlink():
                skipped.append({"source_rel": _safe_rel(entry, input_dir), "reason": "symlink", "detail": "Symlink not followed"})
                continue
            if entry.is_dir():
                yield from _recurse(entry, depth + 1)
            elif entry.is_file():
                if seen_files >= policy.max_files:
                    if "file_cap_reached" not in caps_triggered:
                        caps_triggered.append("file_cap_reached")
                    skipped.append({"source_rel": _safe_rel(entry, input_dir), "reason": "file_cap_reached", "detail": f"Exceeded max_files={policy.max_files}"})
                    continue
                seen_files += 1
                yield entry, _safe_rel(entry, input_dir), depth

    yield from _recurse(root, 0)


def _safe_rel(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except Exception:
        try:
            return path.relative_to(base).as_posix()
        except Exception:
            return path.name


def scan_corpus(input_dir: Path) -> CorpusSnapshot:
    """Execute read-only forensic scan of /input and collect immutable pre-run baseline."""
    case_obj: dict[str, Any] = {}
    case_error: str | None = None
    task_text = ""

    if not input_dir.exists() or not input_dir.is_dir():
        case_error = "input_directory_missing"
        return CorpusSnapshot(
            input_dir=input_dir,
            materials_roots=[],
            case_obj={},
            case_error=case_error,
            task_text="",
            policy=ScanPolicy(),
            specimens=[],
            skipped=[{"source_rel": ".", "reason": "missing_input_dir", "detail": "Input directory does not exist"}],
            quarantine=[],
            uncertainty=[{"kind": "missing_input", "item": ".", "detail": "Input directory unavailable", "resolution": "Report failed/insufficient_input honestly"}],
            global_meta_table={},
            immutability_baseline={},
            caps_triggered=[],
            extractor_backends=_backend_summary(),
        )

    case_path = input_dir / "case.json"
    if not case_path.is_file():
        case_error = "case_json_missing"
    else:
        try:
            parsed = json.loads(case_path.read_text(encoding="utf-8-sig"))
            if isinstance(parsed, dict):
                case_obj = parsed
            else:
                case_error = "case_json_not_object"
        except Exception as exc:
            case_error = f"case_json_corrupt: {str(exc)[:140]}"

    task_path = input_dir / "task.md"
    if task_path.is_file() and not task_path.is_symlink():
        task_text = decode_utf8_fallback(task_path.read_bytes()[:65536])

    policy = ScanPolicy.from_case(case_obj)
    roots = resolve_material_roots(input_dir, case_obj)
    skipped: list[dict[str, Any]] = []
    quarantine: list[dict[str, Any]] = []
    uncertainty: list[dict[str, Any]] = []
    caps_triggered: list[str] = []

    if policy.allow_move_requested:
        uncertainty.append({
            "kind": "policy_allow_move_overridden",
            "item": "case.json.policy.allow_move",
            "detail": "Case requested allow_move=true, but read-only safety invariant enforces non-destructive copy.",
            "resolution": "Files are copied exclusively into /app/output/library with source inputs preserved untouched.",
        })

    global_meta, table_issues = load_global_metadata_tables(roots, input_dir)
    skipped.extend(table_issues)

    # Check declared_files existence upfront
    declared = case_obj.get("declared_files")
    if isinstance(declared, list):
        for decl in declared:
            if not isinstance(decl, str) or not decl.strip():
                continue
            cand = input_dir / decl
            if not cand.exists():
                skipped.append({
                    "source_rel": decl.replace("\\", "/"),
                    "reason": "declared_but_missing",
                    "detail": "Declared in case.json.declared_files but absent on disk",
                })

    specimens: list[FileSpecimen] = []
    immutability_baseline: dict[str, dict[str, Any]] = {}
    seen_rels: set[str] = set()

    for root in roots:
        for fpath, rel, depth in _walk_dfs_sorted(root, input_dir, policy, skipped, caps_triggered):
            if rel in seen_rels:
                continue
            seen_rels.add(rel)

            try:
                st = fpath.lstat()
                sz = int(st.st_size)
                mtime_ns = int(st.st_mtime_ns)
                mode_oct = f"0{stat.S_IMODE(st.st_mode):03o}"
                writable = bool(st.st_mode & stat.S_IWUSR)
            except OSError as exc:
                skipped.append({"source_rel": rel, "reason": "unreadable", "detail": str(exc)[:180]})
                continue

            sha, trunc, hash_err = stream_sha256(fpath, policy.hash_cap_bytes)
            readable = hash_err is None and sha is not None
            immutability_baseline[rel] = {
                "size_bytes": sz,
                "mtime_ns": mtime_ns,
                "sha256": sha,
                "hash_truncated": trunc,
            }

            suffix = fpath.suffix.lower()
            is_sidecar = fpath.name.lower().endswith(".meta.json")
            cat = classify_extension(fpath.name)

            spec = FileSpecimen(
                source_rel=rel,
                abs_path=fpath,
                size_bytes=sz,
                mtime_ns=mtime_ns,
                mtime_iso=iso_from_ns(mtime_ns),
                mode_octal=mode_oct,
                writable=writable,
                depth=depth,
                suffix=suffix,
                category=cat,
                readable=readable,
                sha256=sha,
                hash_truncated=trunc,
                is_sidecar=is_sidecar,
            )

            if not readable:
                spec.quarantine_code = "unreadable"
                spec.quarantine_note = hash_err or "Permission denied or file locked"
                skipped.append({"source_rel": rel, "reason": "unreadable", "detail": spec.quarantine_note})
                quarantine.append({"source_rel": rel, "category": "unreadable", "sha256": None, "bytes": sz, "detail": spec.quarantine_note})
                specimens.append(spec)
                continue

            if trunc:
                uncertainty.append({
                    "kind": "hash_truncated",
                    "item": rel,
                    "detail": f"File size {sz} B exceeds {policy.hash_cap_bytes} B cap; only prefix hashed.",
                    "resolution": "Excluded from exact deduplication and version clustering; marked hash_truncated=true.",
                })

            if sz == 0:
                spec.quarantine_code = "zero_byte"
                spec.quarantine_note = "0-byte file isolated from duplicate grouping"
                spec.content_status = "zero_byte"
                quarantine.append({
                    "source_rel": rel,
                    "category": "zero_byte",
                    "sha256": sha,
                    "bytes": 0,
                    "detail": spec.quarantine_note,
                })
                uncertainty.append({
                    "kind": "zero_byte_file",
                    "item": rel,
                    "detail": "File has 0 bytes (empty content).",
                    "resolution": "Preserved non-destructively in quarantine zone; excluded from duplicate groups.",
                })
                specimens.append(spec)
                continue

            # Parse sidecars / documents / text safely
            if is_sidecar:
                try:
                    raw_sc = json.loads(decode_utf8_fallback(fpath.read_bytes()))
                    if isinstance(raw_sc, dict):
                        spec.sidecar_valid = True
                        spec.sidecar_payload = raw_sc
                        spec.content_status = "sidecar_parsed"
                    else:
                        spec.sidecar_valid = False
                        spec.quarantine_code = "invalid_sidecar_json"
                        spec.quarantine_note = "Sidecar JSON root is not an object"
                except Exception as exc:
                    spec.sidecar_valid = False
                    spec.quarantine_code = "invalid_sidecar_json"
                    spec.quarantine_note = f"Malformed sidecar JSON: {str(exc)[:140]}"
                if spec.sidecar_valid is False:
                    skipped.append({"source_rel": rel, "reason": "invalid_sidecar_json", "detail": spec.quarantine_note})
                    quarantine.append({"source_rel": rel, "category": "invalid_sidecar_json", "sha256": sha, "bytes": sz, "detail": spec.quarantine_note})
            elif suffix == ".pdf":
                c_stat, q_code, c_txt, c_info = inspect_pdf_bytes(fpath)
                spec.content_status = c_stat
                spec.content_text = c_txt
                if q_code:
                    spec.quarantine_code = q_code
                    spec.quarantine_note = str(c_info.get("detail") or q_code)
                    quarantine.append({"source_rel": rel, "category": q_code, "sha256": sha, "bytes": sz, "detail": spec.quarantine_note})
                    uncertainty.append({
                        "kind": q_code,
                        "item": rel,
                        "detail": spec.quarantine_note,
                        "resolution": "Byte-verified archival preserved without fabricating text or metadata.",
                    })
                elif c_txt:
                    spec.content_hints = harvest_text_hints(c_txt, suffix)
            elif suffix == ".docx":
                c_stat, q_code, c_txt, c_info = inspect_docx_file(fpath)
                spec.content_status = c_stat
                spec.content_text = c_txt
                if q_code:
                    spec.quarantine_code = q_code
                    spec.quarantine_note = str(c_info.get("detail") or q_code)
                    quarantine.append({"source_rel": rel, "category": q_code, "sha256": sha, "bytes": sz, "detail": spec.quarantine_note})
                elif c_txt:
                    spec.content_hints = harvest_text_hints(c_txt, suffix)
            elif suffix == ".xlsx":
                c_stat, q_code, c_txt, c_info = inspect_xlsx_file(fpath)
                spec.content_status = c_stat
                spec.content_text = c_txt
                if q_code:
                    spec.quarantine_code = q_code
                    spec.quarantine_note = str(c_info.get("detail") or q_code)
                    quarantine.append({"source_rel": rel, "category": q_code, "sha256": sha, "bytes": sz, "detail": spec.quarantine_note})
            elif suffix in PLAIN_TEXT_SUFFIXES:
                try:
                    raw_head = fpath.read_bytes()[:TEXT_SNIFF_LIMIT]
                    if b"\x00" in raw_head:
                        spec.content_status = "binary_content"
                    else:
                        txt = decode_utf8_fallback(raw_head)
                        spec.content_status = "extracted"
                        spec.content_text = txt
                        if suffix == ".json":
                            try:
                                json.loads(decode_utf8_fallback(fpath.read_bytes()))
                            except Exception as exc:
                                spec.quarantine_code = "corrupt_json"
                                spec.quarantine_note = f"Malformed JSON document: {str(exc)[:140]}"
                                quarantine.append({"source_rel": rel, "category": "corrupt_json", "sha256": sha, "bytes": sz, "detail": spec.quarantine_note})
                        if not spec.quarantine_code:
                            spec.content_hints = harvest_text_hints(txt, suffix)
                except OSError as exc:
                    spec.content_status = "unavailable"
                    uncertainty.append({"kind": "content_extraction_unavailable", "item": rel, "detail": str(exc)[:140], "resolution": "Archived by SHA-256 without guessing text"})

            specimens.append(spec)

    specimens.sort(key=lambda s: s.source_rel)
    skipped.sort(key=lambda x: (str(x.get("source_rel", "")), str(x.get("reason", ""))))
    quarantine.sort(key=lambda x: (str(x.get("source_rel", "")), str(x.get("category", ""))))

    return CorpusSnapshot(
        input_dir=input_dir,
        materials_roots=roots,
        case_obj=case_obj,
        case_error=case_error,
        task_text=task_text,
        policy=policy,
        specimens=specimens,
        skipped=skipped,
        quarantine=quarantine,
        uncertainty=uncertainty,
        global_meta_table=global_meta,
        immutability_baseline=immutability_baseline,
        caps_triggered=sorted(caps_triggered),
        extractor_backends=_backend_summary(),
    )


def verify_input_immutability(input_dir: Path, baseline: dict[str, dict[str, Any]], cap_bytes: int) -> dict[str, Any]:
    """Re-verify every input file's size, mtime_ns, and sha256 against pre-intake snapshot."""
    drifts: list[dict[str, Any]] = []
    checked = 0
    for rel, expected in sorted(baseline.items()):
        p = input_dir / rel
        checked += 1
        if not p.is_file():
            drifts.append({"source_rel": rel, "issue": "missing_after_run"})
            continue
        try:
            st = p.lstat()
        except OSError:
            drifts.append({"source_rel": rel, "issue": "stat_failed"})
            continue
        sha_now, trunc_now, _ = stream_sha256(p, cap_bytes)
        if (
            int(st.st_size) != expected["size_bytes"]
            or int(st.st_mtime_ns) != expected["mtime_ns"]
            or sha_now != expected["sha256"]
            or trunc_now != expected["hash_truncated"]
        ):
            drifts.append({"source_rel": rel, "issue": "mutated"})
    return {
        "inputs_modified": bool(drifts),
        "source_mutation": "none" if not drifts else "detected",
        "files_checked": checked,
        "drifts": drifts,
    }


def _backend_summary() -> dict[str, str]:
    return {
        "pdf": "fitz" if _OPT_FITZ else ("pypdf" if _OPT_PYPDF else "stdlib_pdf"),
        "docx": "python-docx" if _OPT_DOCX else "stdlib_zipfile",
        "xlsx": "openpyxl" if _OPT_OPENPYXL else "stdlib_zipfile",
    }
