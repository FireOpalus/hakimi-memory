"""Multi-format Zone K knowledge ingestor (Markdown, PDF, LaTeX/BibTeX, Image/SVG, Code)."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import zlib
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from ..auth import ApiError, clean_text
from ..config import Settings
from ..storage.knowledge_store import (
    MAX_PREVIEW_DATA_URL_LEN,
    VALID_CATEGORIES,
    VALID_DOC_MODALITIES,
    VALID_ORIGINS,
    KnowledgeStore,
    is_safe_svg_text,
    make_content_dedupe_key,
    sanitize_preview_data_url,
)
from ..vault import is_semantic_blob
from .embedder import EmbeddingService, build_titled_doc_text

log = logging.getLogger("hakimi_memory.knowledge_ingestor")

DEFAULT_MAX_CHUNK_CHARS = 6000
MAX_MULTIMODAL_PDF_PAGES = 6
MAX_PDF_DECOMPRESSED_STREAM_BYTES = 8 * 1024 * 1024

_MD_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^(\s*)(```+|~~~+)")
_DISPLAY_MATH_RE = re.compile(r"\$\$([\s\S]+?)\$\$")
_TEX_SECTION_RE = re.compile(
    r"\\(?P<cmd>chapter|section|subsection)\*?(?:\[[^\]]*\])?\{(?P<title>[^{}]+)\}"
)
_TEX_FORMULA_ENV_RE = re.compile(
    r"\\begin\{(?P<env>equation\*?|align\*?|gather\*?|multline\*?|eqnarray\*?)\}"
    r"(?P<body>[\s\S]*?)"
    r"\\end\{(?P=env)\}"
)
_TEX_BRACKET_MATH_RE = re.compile(r"\\\[([\s\S]+?)\\\]")
_BIB_ENTRY_HEAD_RE = re.compile(r"@([A-Za-z]+)\s*\{\s*([^,\s]+)\s*,")
_BIB_FIELD_RE = re.compile(
    r"\b(title|author|year|journal|booktitle|abstract)\s*=\s*(?:\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}|\"([^\"]*)\"|(\d{4}))",
    re.IGNORECASE,
)
_SVG_TEXT_RE = re.compile(r"<(?:title|desc|text)\b[^>]*>([\s\S]*?)</(?:title|desc|text)>", re.I)
_XML_TAG_RE = re.compile(r"<[^>]+>")
_PDF_STREAM_RE = re.compile(rb"stream\r?\n([\s\S]*?)\r?\n?endstream")
_PDF_OBJ_RE = re.compile(rb"(\d+)\s+(\d+)\s+obj\b([\s\S]*?)\bendobj\b")
_PDF_REF_RE = re.compile(rb"(\d+)\s+(\d+)\s+R\b")
_PDF_OBJSTM_ENTRY_RE = re.compile(rb"\b(\d{1,10})\s+(\d{1,9})\b")
_PDF_PAGE_TYPE_RE = re.compile(rb"/Type\s*/(Catalog|Pages|Page)\b")
_PDF_PAGE_ROOT_RE = re.compile(rb"/Pages\s+(\d+)\s+(\d+)\s+R\b")
_PDF_CONTENTS_RE = re.compile(rb"/Contents\s*(\[[^]]*\]|\d+\s+\d+\s+R\b)")
_PDF_KIDS_RE = re.compile(rb"/Kids\s*(\[[^]]*\]|\d+\s+\d+\s+R\b)")
_PdfRef = tuple[bytes, bytes]

_TEXT_EXTS = frozenset({".md", ".markdown", ".txt"})
_LATEX_EXTS = frozenset({".tex", ".bib"})
_IMAGE_EXT_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}
_CODE_EXTS = frozenset(
    {
        ".py",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".rs",
        ".go",
        ".c",
        ".cpp",
        ".cc",
        ".h",
        ".hpp",
        ".java",
        ".sql",
        ".sh",
        ".bash",
        ".zsh",
        ".yaml",
        ".yml",
        ".json",
        ".toml",
        ".css",
    }
)


def _decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _derive_summary(text: str, *, fallback: str = "", max_chars: int = 260) -> str:
    cleaned = re.sub(r"```[\s\S]*?```", " ", str(text or ""))
    cleaned = re.sub(r"\$\$[\s\S]*?\$\$", " ", cleaned)
    cleaned = re.sub(r"[#>*`_\[\]]+", " ", cleaned)
    flat = " ".join(cleaned.split()).strip()
    if not flat:
        flat = " ".join(str(fallback or "").split()).strip()
    if len(flat) <= max_chars:
        return flat
    return flat[:max_chars].rstrip() + "…"


def _extract_display_math(text: str) -> str:
    formulas: list[str] = []
    for m in _DISPLAY_MATH_RE.finditer(text):
        body = m.group(1).strip()
        if body:
            formulas.append(body)
    return "\n\n".join(formulas)[:4000]


def _split_preserving_blocks(text: str, *, max_chars: int = DEFAULT_MAX_CHUNK_CHARS) -> list[str]:
    """Split text into chunks <= max_chars without cutting inside fenced code or $$ math blocks."""
    raw = str(text or "").strip()
    if not raw:
        return []
    if len(raw) <= max_chars:
        return [raw]

    lines = raw.splitlines(keepends=True)
    atoms: list[str] = []
    buf: list[str] = []
    in_fence: str | None = None
    in_math = False

    def _flush_buf() -> None:
        if buf:
            atoms.append("".join(buf))
            buf.clear()

    for line in lines:
        stripped = line.strip()
        if in_fence is None and not in_math:
            fm = _FENCE_RE.match(line)
            if fm:
                _flush_buf()
                in_fence = fm.group(2)[0]
                buf.append(line)
                continue
            if stripped.startswith("$$"):
                if stripped == "$$" or not (len(stripped) > 2 and stripped.endswith("$$")):
                    _flush_buf()
                    in_math = True
                    buf.append(line)
                    continue
            if not stripped:
                buf.append(line)
                _flush_buf()
                continue
            buf.append(line)
        elif in_fence is not None:
            buf.append(line)
            if stripped.startswith(in_fence * 3):
                in_fence = None
                _flush_buf()
        else:
            buf.append(line)
            if stripped.endswith("$$"):
                in_math = False
                _flush_buf()
    _flush_buf()

    chunks: list[str] = []
    cur = ""
    for atom in atoms:
        if not cur:
            if len(atom) <= max_chars:
                cur = atom
            else:
                # Single atomic block exceeds max_chars; slice safely along line boundaries.
                part = ""
                for ln in atom.splitlines(keepends=True):
                    if part and len(part) + len(ln) > max_chars:
                        chunks.append(part.strip())
                        part = ln
                    else:
                        part += ln
                if part.strip():
                    cur = part
        elif len(cur) + len(atom) <= max_chars:
            cur += atom
        else:
            if cur.strip():
                chunks.append(cur.strip())
            if len(atom) <= max_chars:
                cur = atom
            else:
                part = ""
                for ln in atom.splitlines(keepends=True):
                    if part and len(part) + len(ln) > max_chars:
                        chunks.append(part.strip())
                        part = ln
                    else:
                        part += ln
                cur = part
    if cur.strip():
        chunks.append(cur.strip())
    return chunks or [raw[:max_chars]]


def chunk_markdown(text: str, *, max_chars: int = DEFAULT_MAX_CHUNK_CHARS) -> list[dict[str, Any]]:
    """Heading-aware (#/##/###) Markdown chunker preserving fenced code and $$ math."""
    raw = str(text or "").strip()
    if not raw:
        return []
    sections: list[tuple[str, str]] = []
    cur_heading = ""
    cur_lines: list[str] = []
    in_fence: str | None = None
    in_math = False

    for line in raw.splitlines():
        stripped = line.strip()
        if in_fence is None and not in_math:
            fm = _FENCE_RE.match(line)
            if fm:
                in_fence = fm.group(2)[0]
                cur_lines.append(line)
                continue
            if stripped == "$$" or (stripped.startswith("$$") and not stripped.endswith("$$")):
                in_math = True
                cur_lines.append(line)
                continue
            hm = _MD_HEADING_RE.match(line)
            if hm:
                body = "\n".join(cur_lines).strip()
                if body:
                    sections.append((cur_heading, body))
                cur_heading = hm.group(2).strip()[:200]
                cur_lines = [line]
                continue
            cur_lines.append(line)
        elif in_fence is not None:
            cur_lines.append(line)
            if stripped.startswith(in_fence * 3):
                in_fence = None
        else:
            cur_lines.append(line)
            if stripped.endswith("$$"):
                in_math = False

    tail = "\n".join(cur_lines).strip()
    if tail:
        sections.append((cur_heading, tail))
    if not sections:
        sections = [("", raw)]

    # Merge tiny consecutive sections only when same/empty heading; split oversized ones cleanly.
    out: list[dict[str, Any]] = []
    for heading, body in sections:
        for part_idx, part in enumerate(_split_preserving_blocks(body, max_chars=max_chars)):
            formula = _extract_display_math(part)
            part_heading = (
                f"{heading} (part {part_idx + 1})" if (heading and part_idx > 0) else heading
            )
            out.append(
                {
                    "modality": "text",
                    "section_heading": part_heading[:200],
                    "page_number": None,
                    "text": part,
                    "formula_latex": formula,
                    "caption": "",
                }
            )
    return out


def _extract_tex_formulas(text: str) -> list[str]:
    formulas: list[str] = []
    for m in _TEX_FORMULA_ENV_RE.finditer(text):
        env = m.group("env")
        body = m.group("body").strip()
        if body:
            formulas.append(f"\\begin{{{env}}}\n{body}\n\\end{{{env}}}")
    for m in _TEX_BRACKET_MATH_RE.finditer(text):
        body = m.group(1).strip()
        if body:
            formulas.append(body)
    for m in _DISPLAY_MATH_RE.finditer(text):
        body = m.group(1).strip()
        if body:
            formulas.append(body)
    return formulas


def chunk_latex(text: str, *, max_chars: int = DEFAULT_MAX_CHUNK_CHARS) -> list[dict[str, Any]]:
    """Split LaTeX by \\chapter / \\section / \\subsection and extract equation environments."""
    raw = str(text or "").strip()
    if not raw:
        return []
    matches = list(_TEX_SECTION_RE.finditer(raw))
    sections: list[tuple[str, str]] = []
    if not matches:
        sections.append(("", raw))
    else:
        preamble = raw[: matches[0].start()].strip()
        if preamble and len(preamble) >= 40:
            sections.append(("Preamble / Abstract", preamble))
        for idx, m in enumerate(matches):
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
            heading = clean_text(m.group("title"))[:200]
            body = raw[m.start() : end].strip()
            if body:
                sections.append((heading, body))

    out: list[dict[str, Any]] = []
    for heading, body in sections:
        for part_idx, part in enumerate(_split_preserving_blocks(body, max_chars=max_chars)):
            formulas = _extract_tex_formulas(part)
            joined_formula = "\n\n".join(formulas)[:4000]
            part_heading = (
                f"{heading} (part {part_idx + 1})" if (heading and part_idx > 0) else heading
            )
            mod = (
                "formula"
                if (joined_formula and len(joined_formula) >= 0.45 * len(part))
                else "text"
            )
            out.append(
                {
                    "modality": mod,
                    "section_heading": part_heading[:200],
                    "page_number": None,
                    "text": part,
                    "formula_latex": joined_formula,
                    "caption": "",
                }
            )
    return out


def chunk_bibtex(text: str, *, max_chars: int = DEFAULT_MAX_CHUNK_CHARS) -> list[dict[str, Any]]:
    """Parse BibTeX @entry{key, ...} records cleanly into searchable structured chunks."""
    raw = str(text or "").strip()
    if not raw:
        return []
    entries: list[tuple[str, str]] = []
    pos = 0
    n = len(raw)
    while pos < n:
        m = _BIB_ENTRY_HEAD_RE.search(raw, pos)
        if m is None:
            break
        entry_type = m.group(1).lower()
        cite_key = m.group(2).strip()
        brace_start = raw.find("{", m.start())
        depth = 0
        idx = brace_start
        while idx < n:
            ch = raw[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            idx += 1
        end_pos = min(n, idx + 1)
        block = raw[m.start() : end_pos].strip()
        fields: dict[str, str] = {}
        for fm in _BIB_FIELD_RE.finditer(block):
            k = fm.group(1).lower()
            v = fm.group(2) or fm.group(3) or fm.group(4) or ""
            fields[k] = " ".join(v.replace("{", "").replace("}", "").split()).strip()
        title_s = fields.get("title", "")
        year_s = fields.get("year", "")
        author_s = fields.get("author", "")
        venue_s = fields.get("journal") or fields.get("booktitle") or ""
        heading = f"@{cite_key}" + (f" ({year_s})" if year_s else "")
        summary_lines = [f"[{entry_type}] {cite_key}"]
        if title_s:
            summary_lines.append(f"Title: {title_s}")
        if author_s:
            summary_lines.append(f"Author: {author_s}")
        if venue_s:
            summary_lines.append(f"Venue: {venue_s} {year_s}".strip())
        if fields.get("abstract"):
            summary_lines.append(f"Abstract: {fields['abstract']}")
        summary_lines.append(block)
        entries.append((heading[:200], "\n".join(summary_lines)))
        pos = max(end_pos, m.end())

    if not entries:
        return chunk_markdown(raw, max_chars=max_chars)

    chunks: list[dict[str, Any]] = []
    cur_headings: list[str] = []
    cur_parts: list[str] = []
    cur_len = 0
    for heading, body in entries:
        if cur_parts and cur_len + len(body) + 2 > max_chars:
            sec = ", ".join(cur_headings[:3]) + (" …" if len(cur_headings) > 3 else "")
            chunks.append(
                {
                    "modality": "text",
                    "section_heading": sec[:200],
                    "page_number": None,
                    "text": "\n\n".join(cur_parts),
                    "formula_latex": "",
                    "caption": "",
                }
            )
            cur_headings = []
            cur_parts = []
            cur_len = 0
        cur_headings.append(heading)
        cur_parts.append(body[:max_chars])
        cur_len += len(body) + 2

    if cur_parts:
        sec = ", ".join(cur_headings[:3]) + (" …" if len(cur_headings) > 3 else "")
        chunks.append(
            {
                "modality": "text",
                "section_heading": sec[:200],
                "page_number": None,
                "text": "\n\n".join(cur_parts),
                "formula_latex": "",
                "caption": "",
            }
        )
    return chunks


def chunk_code(
    text: str, *, filename: str = "", max_chars: int = DEFAULT_MAX_CHUNK_CHARS
) -> list[dict[str, Any]]:
    raw = str(text or "").strip()
    if not raw:
        return []
    parts = _split_preserving_blocks(raw, max_chars=max_chars)
    base = Path(filename).name if filename else "code"
    out: list[dict[str, Any]] = []
    for idx, part in enumerate(parts):
        heading = f"{base} · part {idx + 1}" if len(parts) > 1 else base
        out.append(
            {
                "modality": "code",
                "section_heading": heading[:200],
                "page_number": None,
                "text": part,
                "formula_latex": "",
                "caption": "",
            }
        )
    return out


# ---------------------------------------------------------------------------
# Pure-Python PDF Text Extractor (FlateDecode + Tj / TJ / ' / " operators)
# ---------------------------------------------------------------------------


def _decode_pdf_literal_string(raw: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        b = raw[i]
        if b == 0x5C and i + 1 < n:  # backslash escape
            nxt = raw[i + 1]
            escapes = {
                ord("n"): b"\n",
                ord("r"): b"\r",
                ord("t"): b"\t",
                ord("b"): b"\b",
                ord("f"): b"\f",
                ord("("): b"(",
                ord(")"): b")",
                ord("\\"): b"\\",
            }
            if nxt in escapes:
                out.extend(escapes[nxt])
                i += 2
                continue
            if nxt in (0x0A, 0x0D):
                i += 2
                if nxt == 0x0D and i < n and raw[i] == 0x0A:
                    i += 1
                continue
            if ord("0") <= nxt <= ord("7"):
                oct_digits = bytes([nxt])
                j = i + 2
                while j < n and len(oct_digits) < 3 and ord("0") <= raw[j] <= ord("7"):
                    oct_digits += bytes([raw[j]])
                    j += 1
                out.append(int(oct_digits, 8) & 0xFF)
                i = j
                continue
            out.append(nxt)
            i += 2
            continue
        out.append(b)
        i += 1
    data = bytes(out)
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", errors="ignore")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1", errors="ignore")


def _decode_pdf_hex_string(hex_bytes: bytes) -> str:
    cleaned = re.sub(rb"[^0-9A-Fa-f]", b"", hex_bytes)
    if not cleaned:
        return ""
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        data = bytes.fromhex(cleaned.decode("ascii"))
    except ValueError:
        return ""
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", errors="ignore")
    if len(data) >= 2 and len(data) % 2 == 0 and data[0] == 0:
        # Common UTF-16BE without BOM in PDF ToUnicode/CID strings
        decoded16 = data.decode("utf-16-be", errors="ignore")
        if decoded16.strip():
            return decoded16
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1", errors="ignore")


def _extract_text_from_pdf_stream(stream_data: bytes) -> str:
    """Parse PDF content-stream text operators (Tj, TJ, ', \") from decompressed bytes."""
    n = len(stream_data)
    i = 0
    pieces: list[str] = []

    def _read_literal(start: int) -> tuple[bytes, int]:
        depth = 1
        j = start + 1
        buf = bytearray()
        while j < n and depth > 0:
            ch = stream_data[j]
            if ch == 0x5C and j + 1 < n:
                buf.append(ch)
                buf.append(stream_data[j + 1])
                j += 2
                continue
            if ch == ord("("):
                depth += 1
                buf.append(ch)
            elif ch == ord(")"):
                depth -= 1
                if depth > 0:
                    buf.append(ch)
            else:
                buf.append(ch)
            j += 1
        return bytes(buf), j

    def _read_hex(start: int) -> tuple[bytes, int]:
        end = stream_data.find(b">", start + 1)
        if end == -1:
            return b"", n
        return stream_data[start + 1 : end], end + 1

    while i < n:
        ch = stream_data[i]
        if ch == ord("("):
            lit, nxt = _read_literal(i)
            # Check trailing operator (Tj, ', ")
            k = nxt
            while k < n and stream_data[k] in b" \t\r\n":
                k += 1
            if (k + 2 <= n and stream_data[k : k + 2] == b"Tj") or (
                k < n and stream_data[k] in (ord("'"), ord('"'))
            ):
                txt = _decode_pdf_literal_string(lit)
                if txt:
                    pieces.append(txt)
                    if k < n and stream_data[k] in (ord("'"), ord('"')):
                        pieces.append("\n")
                i = k + (2 if stream_data[k : k + 2] == b"Tj" else 1)
                continue
            i = nxt
            continue
        if ch == ord("<") and i + 1 < n and stream_data[i + 1] != ord("<"):
            hx, nxt = _read_hex(i)
            k = nxt
            while k < n and stream_data[k] in b" \t\r\n":
                k += 1
            if k + 2 <= n and stream_data[k : k + 2] == b"Tj":
                txt = _decode_pdf_hex_string(hx)
                if txt:
                    pieces.append(txt)
                i = k + 2
                continue
            i = nxt
            continue
        if ch == ord("["):
            j = i + 1
            arr_parts: list[str] = []
            while j < n and stream_data[j] != ord("]"):
                c = stream_data[j]
                if c == ord("("):
                    lit, j = _read_literal(j)
                    arr_parts.append(_decode_pdf_literal_string(lit))
                elif c == ord("<") and j + 1 < n and stream_data[j + 1] != ord("<"):
                    hx, j = _read_hex(j)
                    arr_parts.append(_decode_pdf_hex_string(hx))
                elif c in b"-0123456789.":
                    num_start = j
                    j += 1
                    while j < n and stream_data[j] in b"0123456789.":
                        j += 1
                    try:
                        kern = float(stream_data[num_start:j])
                        if kern <= -180.0:
                            arr_parts.append(" ")
                    except ValueError:
                        pass
                else:
                    j += 1
            if j < n and stream_data[j] == ord("]"):
                k = j + 1
                while k < n and stream_data[k] in b" \t\r\n":
                    k += 1
                if k + 2 <= n and stream_data[k : k + 2] == b"TJ":
                    joined = "".join(arr_parts)
                    if joined:
                        pieces.append(joined)
                    i = k + 2
                    continue
            i = j + 1
            continue
        if ch == ord("T") and i + 1 < n and stream_data[i + 1] in (ord("*"), ord("d"), ord("D")):
            if pieces and not pieces[-1].endswith("\n"):
                pieces.append("\n")
            i += 2
            continue
        i += 1

    text = "".join(pieces)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return clean_text(text)


def _bounded_zlib_decompress(
    raw_stream: bytes, *, max_bytes: int = MAX_PDF_DECOMPRESSED_STREAM_BYTES
) -> bytes | None:
    """Decompress a PDF FlateDecode stream with a hard output limit against zip bombs."""
    for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
        for src in (raw_stream.strip(), raw_stream):
            decomp = zlib.decompressobj(wbits)
            try:
                out = decomp.decompress(src, max_bytes)
            except zlib.error:
                continue
            if decomp.unconsumed_tail or (not decomp.eof and len(out) >= max_bytes):
                return None
            return out
    return None


def _pdf_objects(raw_bytes: bytes) -> Iterator[tuple[_PdfRef, bytes, bytes | None]]:
    """Yield object references, dictionaries/arrays and optional decoded stream data."""
    for obj_m in _PDF_OBJ_RE.finditer(raw_bytes):
        ref = (obj_m[1], obj_m[2])
        obj_body = obj_m[3]
        sm = _PDF_STREAM_RE.search(obj_body)
        if sm is None:
            yield ref, obj_body, None
            continue
        header_part = obj_body[: sm.start()]
        if re.search(rb"/Subtype\s*/Image\b|/Type\s*/XRef\b", header_part):
            continue
        data = sm[1]
        if b"/FlateDecode" in header_part:
            data = _bounded_zlib_decompress(data)
            if data is None:
                continue
        if not re.search(rb"/Type\s*/ObjStm\b", header_part):
            yield ref, header_part, data
            continue

        # PDF 1.5 can pack page dictionaries into an object stream. Its header
        # lists (object number, offset relative to /First) in storage order.
        first = re.search(rb"/First\s+(\d{1,9})\b", header_part)
        if not first or (base := int(first[1])) > len(data):
            continue
        previous = None
        start = base
        for entry in _PDF_OBJSTM_ENTRY_RE.finditer(data, 0, base):
            end = base + int(entry[2])
            if not start <= end <= len(data):
                break
            if previous is not None:
                yield (previous, b"0"), data[start:end], None
            previous, start = entry[1], end
        else:
            if previous is not None:
                yield (previous, b"0"), data[start:], None


def _read_pdf_pages(raw_bytes: bytes) -> tuple[int, list[str]]:
    """Return the physical page count and text in page order, including blank pages."""
    if b"%PDF-" not in raw_bytes[:1024]:
        raise ApiError(
            422, "invalid_pdf", "Uploaded file is not a valid PDF (%PDF- header missing)."
        )

    try:
        import pypdf  # type: ignore[import-not-found]

        reader = pypdf.PdfReader(io.BytesIO(raw_bytes))
        pages = [clean_text(page.extract_text() or "") for page in reader.pages]
        if pages:
            return len(pages), pages
    except ImportError:
        pass
    except Exception as exc:
        log.debug("event=pypdf_extract_fallback exc=%s", type(exc).__name__)

    # A page's /Contents can be one stream, an array, or a reference to an array.
    # Resolve references after scanning so physical object order does not matter.
    root: _PdfRef | None = None
    pages_by_ref: dict[_PdfRef, bytes] = {}
    page_trees: dict[_PdfRef, bytes] = {}
    arrays: dict[_PdfRef, bytes] = {}
    streams: dict[_PdfRef, str] = {}
    for ref, body, data in _pdf_objects(raw_bytes):
        if data is not None:
            if any(op in data for op in (b"Tj", b"TJ", b"'", b'"')):
                extracted = _extract_text_from_pdf_stream(data)
                if extracted:
                    streams[ref] = extracted
            continue
        if body.lstrip().startswith(b"["):
            arrays[ref] = body
            continue
        kind = _PDF_PAGE_TYPE_RE.search(body)
        if not kind:
            continue
        if kind[1] == b"Page":
            contents = _PDF_CONTENTS_RE.search(body)
            pages_by_ref[ref] = contents[1] if contents else b""
        elif kind[1] == b"Pages":
            kids = _PDF_KIDS_RE.search(body)
            page_trees[ref] = kids[1] if kids else b""
        elif root_match := _PDF_PAGE_ROOT_RE.search(body):
            root = root_match.groups()

    def references(value: bytes) -> list[_PdfRef]:
        indirect = _PDF_REF_RE.fullmatch(value)
        if indirect:
            value = arrays.get(indirect.groups(), value)
        return _PDF_REF_RE.findall(value)

    # Follow the catalog's tree in /Kids order. Earlier revisions can leave
    # unreferenced pages in the file. Guard against cycles in malformed trees.
    pending = [root] if root is not None else list(reversed(page_trees))
    seen: set[_PdfRef] = set()
    ordered: list[_PdfRef] = []
    while pending:
        ref = pending.pop()
        if ref in seen:
            continue
        seen.add(ref)
        if ref in pages_by_ref:
            ordered.append(ref)
        elif ref in page_trees:
            pending.extend(reversed(references(page_trees[ref])))
    if not ordered:
        ordered = list(pages_by_ref)
    if not ordered:
        # Salvage text from an unreadable page tree without treating streams as pages.
        return 0, ["\n".join(streams.values())] if streams else []

    pages = [
        "\n".join(streams[r] for r in references(pages_by_ref[ref]) if r in streams)
        for ref in ordered
    ]
    return len(ordered), pages


def extract_pdf_pages(raw_bytes: bytes) -> list[str]:
    """Return extracted text for the nonempty pages of a PDF."""
    _, pages = _read_pdf_pages(raw_bytes)
    return [page for page in pages if page]


def _validate_image_bytes(ext: str, raw_bytes: bytes) -> tuple[str, str]:
    """Validate image magic bytes (or SVG safety); return (canonical_mime, svg_labels)."""
    expected_mime = _IMAGE_EXT_MIME.get(ext)
    if expected_mime is None:
        raise ApiError(422, "unsupported_image", f"Unsupported image extension: {ext}")
    if expected_mime == "image/png":
        if not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ApiError(422, "invalid_image", "PNG magic header mismatch.")
        return expected_mime, ""
    if expected_mime == "image/jpeg":
        if not raw_bytes.startswith(b"\xff\xd8\xff"):
            raise ApiError(422, "invalid_image", "JPEG magic header mismatch.")
        return expected_mime, ""
    if expected_mime == "image/webp":
        if len(raw_bytes) < 12 or raw_bytes[:4] != b"RIFF" or raw_bytes[8:12] != b"WEBP":
            raise ApiError(422, "invalid_image", "WebP RIFF/WEBP header mismatch.")
        return expected_mime, ""
    # SVG strict validation
    try:
        svg_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApiError(422, "invalid_svg", "SVG file must be valid UTF-8.") from exc
    if not is_safe_svg_text(svg_text):
        raise ApiError(
            422,
            "unsafe_svg",
            "SVG rejected: missing <svg> root or contains forbidden script/event handler markup.",
        )
    labels: list[str] = []
    for m in _SVG_TEXT_RE.finditer(svg_text):
        clean_lbl = clean_text(_XML_TAG_RE.sub(" ", m.group(1)))
        if clean_lbl:
            labels.append(clean_lbl)
    return expected_mime, " ".join(labels)[:4000]


class KnowledgeIngestor:
    """Multi-format parser, chunker, and multimodal embedder for Zone K KnowledgeStore."""

    def __init__(
        self,
        settings: Settings,
        store: KnowledgeStore,
        embedder: EmbeddingService | Any | None = None,
    ) -> None:
        self.s = settings
        self.store = store
        self.embedder = embedder

    async def _embed_text_chunks(
        self,
        doc_title: str,
        chunks: list[dict[str, Any]],
        tags: Sequence[str],
    ) -> None:
        if self.embedder is None or not chunks:
            return
        tag_str = " ".join(str(t) for t in tags if str(t).strip())
        embed_inputs: list[str] = []
        for ch in chunks:
            heading = str(ch.get("section_heading") or "").strip()
            full_title = f"{doc_title} — {heading}" if heading else doc_title
            body = " ".join(
                p
                for p in (
                    str(ch.get("text") or ""),
                    str(ch.get("caption") or ""),
                    str(ch.get("formula_latex") or ""),
                    tag_str,
                )
                if p
            ).strip()
            embed_inputs.append(
                build_titled_doc_text(
                    self.s.embedding_model, full_title, body or full_title, max_chars=12000
                )
            )
        try:
            # STRICT ZONE ISOLATION: Zone K NEVER populates Zone 2 owner.sqlite3 embedding_cache!
            blobs = await self.embedder.embed_texts(
                embed_inputs,
                task_type="RETRIEVAL_DOCUMENT",
                use_owner_cache=False,
            )
            for ch, blob in zip(chunks, blobs, strict=False):
                if is_semantic_blob(blob):
                    ch["vector"] = blob
        except Exception as exc:
            log.warning("event=knowledge_chunk_embed_failed exc=%s", type(exc).__name__)

    async def ingest_text(
        self,
        *,
        title: str,
        content: str,
        summary: str = "",
        origin: str = "manual_note",
        category: str = "concept",
        modality: str = "markdown",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        evidence_event_ids: Sequence[str] = (),
        related_memory_ids: Sequence[str] = (),
        source_uri: str = "",
        formula_latex: str = "",
        preview_data_url: str = "",
        dedupe_key: str | None = None,
        pinned: bool = False,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_title = clean_text(title)[:200]
        raw_content = str(content or "").strip()
        if not clean_title:
            raise ApiError(422, "empty_title", "Title is required.")
        if not raw_content:
            raise ApiError(422, "empty_content", "Content is required.")
        if origin not in VALID_ORIGINS:
            raise ApiError(422, "invalid_origin", f"Invalid origin: {origin!r}")
        if category not in VALID_CATEGORIES:
            raise ApiError(422, "invalid_category", f"Invalid category: {category!r}")
        if modality not in VALID_DOC_MODALITIES:
            raise ApiError(422, "invalid_modality", f"Invalid modality: {modality!r}")

        if modality == "latex":
            chunks = chunk_latex(raw_content)
        elif modality == "code":
            chunks = chunk_code(raw_content, filename=clean_title)
        else:
            chunks = chunk_markdown(raw_content)

        if not chunks:
            chunks = [
                {
                    "modality": "text",
                    "section_heading": "",
                    "page_number": None,
                    "text": raw_content[:DEFAULT_MAX_CHUNK_CHARS],
                    "formula_latex": formula_latex,
                    "caption": "",
                }
            ]
        if formula_latex and not chunks[0].get("formula_latex"):
            chunks[0]["formula_latex"] = formula_latex

        await self._embed_text_chunks(clean_title, chunks, tags)

        eff_summary = clean_text(summary) or _derive_summary(raw_content, fallback=clean_title)
        eff_dkey = dedupe_key or make_content_dedupe_key(
            f"text:{origin}", f"{clean_title}\0{raw_content}"
        )
        res = await asyncio.to_thread(
            self.store.upsert_document_with_chunks,
            title=clean_title,
            chunks=chunks,
            origin=origin,
            category=category,
            modality=modality,
            summary=eff_summary,
            source_uri=source_uri,
            tags=tags,
            entities=entities,
            evidence_event_ids=evidence_event_ids,
            related_memory_ids=related_memory_ids,
            preview_data_url=preview_data_url,
            formula_latex=formula_latex,
            dedupe_key=eff_dkey,
            pinned=pinned,
            meta={"source_chars": len(raw_content), **(meta or {})},
        )
        return {"status": "ok", **res}

    async def ingest_file(
        self,
        filename: str,
        raw_bytes: bytes,
        *,
        mime_type: str | None = None,
        title: str | None = None,
        category: str = "research",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        related_memory_ids: Sequence[str] = (),
        caption: str = "",
        source_uri: str = "",
        preview_data_url: str = "",
        dedupe_key: str | None = None,
        pinned: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(raw_bytes, bytes | bytearray | memoryview):
            raise ApiError(422, "invalid_payload", "Uploaded file payload must be binary bytes.")
        data = bytes(raw_bytes)
        if not data:
            raise ApiError(422, "empty_file", "Uploaded file is empty.")
        if len(data) > self.s.knowledge_max_upload_bytes:
            raise ApiError(
                413,
                "file_too_large",
                "Uploaded file exceeds max allowed size "
                f"({self.s.knowledge_max_upload_bytes} bytes).",
            )
        if category not in VALID_CATEGORIES:
            raise ApiError(422, "invalid_category", f"Invalid category: {category!r}")

        raw_name = str(filename or "").strip()
        if not raw_name or "\x00" in raw_name:
            raise ApiError(422, "invalid_filename", "Filename is required and cannot contain NUL.")
        safe_name = Path(raw_name.replace("\\", "/")).name.strip()
        if not safe_name:
            raise ApiError(422, "invalid_filename", "Invalid filename.")
        ext = Path(safe_name).suffix.lower()
        doc_title = clean_text(title or "")[:200] or Path(safe_name).stem[:200] or safe_name
        eff_dkey = dedupe_key or make_content_dedupe_key("file", data)
        eff_uri = clean_text(source_uri) or safe_name

        # 1. Markdown / Plain text
        if ext in _TEXT_EXTS:
            text = _decode_text_bytes(data)
            chunks = chunk_markdown(text)
            if not chunks:
                raise ApiError(422, "empty_file", "Text document contains no readable content.")
            await self._embed_text_chunks(doc_title, chunks, tags)
            res = await asyncio.to_thread(
                self.store.upsert_document_with_chunks,
                title=doc_title,
                chunks=chunks,
                origin="imported_file",
                category=category,
                modality="markdown",
                summary=clean_text(caption) or _derive_summary(text, fallback=doc_title),
                source_uri=eff_uri,
                filename=safe_name,
                mime_type=mime_type or ("text/markdown" if ext != ".txt" else "text/plain"),
                tags=tags,
                entities=entities,
                related_memory_ids=related_memory_ids,
                dedupe_key=eff_dkey,
                pinned=pinned,
                meta={"bytes": len(data), "source_chars": len(text)},
            )
            return {"status": "ok", **res}

        # 2. LaTeX / BibTeX
        if ext in _LATEX_EXTS:
            text = _decode_text_bytes(data)
            chunks = chunk_bibtex(text) if ext == ".bib" else chunk_latex(text)
            if not chunks:
                raise ApiError(422, "empty_file", "LaTeX/BibTeX file contains no readable content.")
            await self._embed_text_chunks(doc_title, chunks, tags)
            res = await asyncio.to_thread(
                self.store.upsert_document_with_chunks,
                title=doc_title,
                chunks=chunks,
                origin="imported_file",
                category=category,
                modality="latex",
                summary=clean_text(caption) or _derive_summary(text, fallback=doc_title),
                source_uri=eff_uri,
                filename=safe_name,
                mime_type=mime_type or "application/x-tex",
                tags=tags,
                entities=entities,
                related_memory_ids=related_memory_ids,
                dedupe_key=eff_dkey,
                pinned=pinned,
                meta={"bytes": len(data), "source_chars": len(text), "ext": ext},
            )
            return {"status": "ok", **res}

        # 3. Source Code
        if ext in _CODE_EXTS:
            text = _decode_text_bytes(data)
            chunks = chunk_code(text, filename=safe_name)
            if not chunks:
                raise ApiError(422, "empty_file", "Code file is empty.")
            await self._embed_text_chunks(doc_title, chunks, tags)
            res = await asyncio.to_thread(
                self.store.upsert_document_with_chunks,
                title=doc_title,
                chunks=chunks,
                origin="imported_file",
                category=category,
                modality="code",
                summary=clean_text(caption) or _derive_summary(text, fallback=doc_title),
                source_uri=eff_uri,
                filename=safe_name,
                mime_type=mime_type or "text/plain",
                tags=tags,
                entities=entities,
                related_memory_ids=related_memory_ids,
                dedupe_key=eff_dkey,
                pinned=pinned,
                meta={"bytes": len(data), "source_chars": len(text), "ext": ext},
            )
            return {"status": "ok", **res}

        # 4. PDF (magic check + text extraction + native gemini-embedding-2 multimodal PDF embed)
        if ext == ".pdf":
            raw_page_count, pages = await asyncio.to_thread(_read_pdf_pages, data)
            skip_multimodal_page_limit = raw_page_count > MAX_MULTIMODAL_PDF_PAGES
            chunks = []
            for p_idx, page_txt in enumerate(pages, start=1):
                if not page_txt.strip():
                    continue
                for sub_idx, part in enumerate(
                    _split_preserving_blocks(page_txt, max_chars=DEFAULT_MAX_CHUNK_CHARS)
                ):
                    heading = (
                        f"Page {p_idx}" if sub_idx == 0 else f"Page {p_idx} (part {sub_idx + 1})"
                    )
                    chunks.append(
                        {
                            "modality": "pdf_page",
                            "section_heading": heading,
                            "page_number": p_idx,
                            "text": part,
                            "formula_latex": _extract_display_math(part),
                            "caption": clean_text(caption) if p_idx == 1 else "",
                        }
                    )

            if not chunks:
                fallback_body = (
                    clean_text(caption)
                    or f"PDF document {safe_name} ({len(data)} bytes, multimodal indexed)."
                )
                chunks = [
                    {
                        "modality": "pdf_page",
                        "section_heading": "Page 1",
                        "page_number": 1,
                        "text": fallback_body,
                        "formula_latex": "",
                        "caption": clean_text(caption),
                    }
                ]

            media_vec: bytes | None = None
            if (
                not skip_multimodal_page_limit
                and self.embedder is not None
                and hasattr(self.embedder, "embed_media_bytes")
            ):
                try:
                    media_caption = " ".join(
                        p for p in (doc_title, clean_text(caption), " ".join(tags)) if p
                    )[:2000]
                    media_vec = await self.embedder.embed_media_bytes(
                        data,
                        mime_type="application/pdf",
                        caption=media_caption or None,
                    )
                except Exception as exc:
                    log.warning("event=knowledge_pdf_media_embed_failed exc=%s", type(exc).__name__)

            await self._embed_text_chunks(doc_title, chunks, tags)
            if is_semantic_blob(media_vec):
                # Prefer native multimodal PDF embedding on chunk 0 when text extraction was sparse
                # or attach an explicit multimodal PDF vector when no text vector was produced.
                if not pages or not is_semantic_blob(chunks[0].get("vector")):
                    chunks[0]["vector"] = media_vec
                else:
                    # Keep a native multimodal anchor vector on chunk 0.
                    chunks[0]["meta"] = {**chunks[0].get("meta", {}), "multimodal_pdf": True}
                    chunks[0]["vector"] = media_vec

            joined_text = "\n\n".join(c["text"] for c in chunks[:3])
            pdf_meta: dict[str, Any] = {
                "bytes": len(data),
                "page_count": max(1, raw_page_count),
                "pdf_page_count_raw": raw_page_count,
                "multimodal_embedded": is_semantic_blob(media_vec),
            }
            if skip_multimodal_page_limit:
                pdf_meta["multimodal_skipped_page_limit"] = True
            res = await asyncio.to_thread(
                self.store.upsert_document_with_chunks,
                title=doc_title,
                chunks=chunks,
                origin="imported_file",
                category=category,
                modality="pdf",
                summary=clean_text(caption) or _derive_summary(joined_text, fallback=doc_title),
                source_uri=eff_uri,
                filename=safe_name,
                mime_type="application/pdf",
                tags=tags,
                entities=entities,
                related_memory_ids=related_memory_ids,
                preview_data_url=sanitize_preview_data_url(preview_data_url),
                dedupe_key=eff_dkey,
                pinned=pinned,
                meta=pdf_meta,
                asset_bytes=data,
                asset_mime="application/pdf",
                asset_filename=safe_name,
            )
            return {"status": "ok", **res}

        # 5. Images / Figures (.png, .jpg, .jpeg, .webp, .svg)
        if ext in _IMAGE_EXT_MIME:
            canon_mime, svg_labels = _validate_image_bytes(ext, data)
            prefix = f"data:{canon_mime};base64,"
            expected_url_len = len(prefix) + ((len(data) + 2) // 3) * 4
            if expected_url_len <= MAX_PREVIEW_DATA_URL_LEN:
                b64_payload = base64.b64encode(data).decode("ascii")
                preview_url = sanitize_preview_data_url(f"{prefix}{b64_payload}")
            else:
                preview_url = sanitize_preview_data_url(preview_data_url)

            clean_cap = clean_text(caption)
            searchable_text = " ".join(
                p for p in (doc_title, clean_cap, svg_labels, " ".join(tags)) if p
            ).strip()

            img_vec: bytes | None = None
            if (
                canon_mime != "image/svg+xml"
                and self.embedder is not None
                and hasattr(self.embedder, "embed_media_bytes")
            ):
                try:
                    img_vec = await self.embedder.embed_media_bytes(
                        data,
                        mime_type=canon_mime,
                        caption=searchable_text[:2000] or None,
                    )
                except Exception as exc:
                    log.warning(
                        "event=knowledge_image_media_embed_failed exc=%s", type(exc).__name__
                    )

            if not is_semantic_blob(img_vec) and self.embedder is not None and searchable_text:
                try:
                    embed_txt = build_titled_doc_text(
                        self.s.embedding_model, doc_title, searchable_text, max_chars=12000
                    )
                    img_vec = await self.embedder.embed_one(
                        embed_txt,
                        task_type="RETRIEVAL_DOCUMENT",
                        use_owner_cache=False,
                    )
                except Exception as exc:
                    log.warning(
                        "event=knowledge_image_text_embed_failed exc=%s", type(exc).__name__
                    )

            chunk = {
                "modality": "image",
                "section_heading": doc_title[:200],
                "page_number": None,
                "text": searchable_text,
                "formula_latex": "",
                "caption": clean_cap or svg_labels[:600],
                "vector": img_vec,
                "meta": {"mime_type": canon_mime, "bytes": len(data)},
            }
            res = await asyncio.to_thread(
                self.store.upsert_document_with_chunks,
                title=doc_title,
                chunks=[chunk],
                origin="imported_file",
                category=category,
                modality="image",
                summary=clean_cap
                or _derive_summary(svg_labels, fallback=f"{doc_title} ({canon_mime})"),
                source_uri=eff_uri,
                filename=safe_name,
                mime_type=canon_mime,
                tags=tags,
                entities=entities,
                related_memory_ids=related_memory_ids,
                preview_data_url=preview_url,
                dedupe_key=eff_dkey,
                pinned=pinned,
                meta={
                    "bytes": len(data),
                    "mime_type": canon_mime,
                    "has_preview": bool(preview_url),
                },
                asset_bytes=data,
                asset_mime=canon_mime,
                asset_filename=safe_name,
            )
            return {"status": "ok", **res}

        raise ApiError(
            422,
            "unsupported_file_type",
            f"Unsupported file extension '{ext or '(none)'}'. "
            "Supported: .md, .txt, .pdf, .tex, .bib, .png, .jpg, .jpeg, .webp, .svg, code.",
        )
