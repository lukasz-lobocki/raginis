"""Document -> DoclingDocument -> packed text chunks.

Everything here runs offline. Docling's model-free SimplePipeline handles DOCX/PPTX/MD/TXT,
Outlook .msg and RFC 822 .eml; PDF text layers are read with pypdfium2 (no layout/OCR models)
and converted to Markdown before being handed to Docling so that chunking is uniform across
all formats.
"""

from __future__ import annotations

import email.generator
import email.policy
import io
import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pypdfium2 as pdfium
from docling.datamodel.base_models import ConversionStatus, DocumentStream, InputFormat
from docling.document_converter import (
    DocumentConverter,
    EmailFormatOption,
    MarkdownFormatOption,
    PowerpointFormatOption,
    WordFormatOption,
)
from docling_core.transforms.chunker.hierarchical_chunker import HierarchicalChunker
from docling_core.types.doc import DoclingDocument

from raginis.config import settings

log = logging.getLogger(__name__)

SUPPORTED = {".docx", ".pptx", ".md", ".txt", ".msg", ".eml", ".pdf"}


class ExtractionError(Exception):
    pass


@dataclass
class Chunk:
    ord: int
    heading: str | None
    text: str  # what is stored and shown to the LLM
    embed_text: str  # heading-contextualised text that is embedded


@lru_cache(maxsize=1)
def _converter() -> DocumentConverter:
    # Only model-free formats are allowed; PDF is deliberately excluded so Docling never tries
    # to initialise (and download) its layout/table models.
    return DocumentConverter(
        allowed_formats=[InputFormat.DOCX, InputFormat.PPTX, InputFormat.MD, InputFormat.EMAIL],
        format_options={
            InputFormat.DOCX: WordFormatOption(),
            InputFormat.PPTX: PowerpointFormatOption(),
            InputFormat.MD: MarkdownFormatOption(),
            InputFormat.EMAIL: EmailFormatOption(),
        },
    )


@lru_cache(maxsize=1)
def _chunker() -> HierarchicalChunker:
    return HierarchicalChunker(merge_list_items=True)


# ----------------------------------------------------------------------------- PDF


def pdf_to_markdown(data: bytes) -> str:
    pdf = pdfium.PdfDocument(data)
    parts: list[str] = []
    try:
        for i in range(len(pdf)):
            page = pdf[i]
            try:
                text = page.get_textpage().get_text_bounded()
            finally:
                page.close()
            text = _normalise_pdf_text(text)
            if text:
                parts.append(f"## Page {i + 1}\n\n{text}")
    finally:
        pdf.close()
    return "\n\n".join(parts)


# ----------------------------------------------------------------------------- email


def eml_to_utf8(data: bytes) -> bytes:
    """Best-effort normalisation of an RFC 822 message to UTF-8.

    RFC 5322 allows legacy charsets (ISO-8859-1, windows-1250, ...); Docling's email backend
    expects UTF-8. Try the charset declared in Content-Type first, then UTF-8 strict, then
    UTF-8 with replacement — never raises.
    """
    try:
        msg = email.message_from_bytes(data, policy=email.policy.default)
        charset = msg.get_param("charset", header="content-type")
    except Exception:
        charset = None
    if charset:
        try:
            # decode the raw bytes ourselves: the policy parser may already have lossily
            # decoded the body using a different (default) charset
            decoded = data.decode(charset)
        except (LookupError, UnicodeDecodeError):
            pass
        else:
            # re-parse with compat32 and drop the now-stale charset header so the body
            # serialises as plain UTF-8 (the default policy would drop non-ASCII)
            try:
                msg = email.message_from_string(decoded, policy=email.policy.compat32)
                if "content-type" in msg:
                    del msg["content-type"]
                buf = io.StringIO()
                email.generator.Generator(buf).flatten(msg)
                return buf.getvalue().encode("utf-8")
            except Exception:
                pass
    try:
        return data.decode("utf-8").encode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace").encode("utf-8")


def _normalise_pdf_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # pdfium emits one newline per visual line; keep blank lines as paragraph breaks and
    # join the rest so paragraphs become single Markdown paragraphs.
    paragraphs = re.split(r"\n\s*\n", text)
    out = []
    for p in paragraphs:
        lines = [ln.strip() for ln in p.split("\n") if ln.strip()]
        if lines:
            out.append(" ".join(lines))
    return "\n\n".join(out).strip()


# ----------------------------------------------------------------------------- conversion


def to_docling_document(name: str, data: bytes) -> DoclingDocument:
    ext = Path(name).suffix.lower()
    if ext not in SUPPORTED:
        raise ExtractionError(f"unsupported extension {ext!r}")
    if ext == ".pdf":
        md = pdf_to_markdown(data)
        if not md.strip():
            raise ExtractionError("PDF has no extractable text layer (scanned? OCR is disabled)")
        name, data = Path(name).stem + ".md", md.encode("utf-8")
    elif ext == ".txt":
        # Docling maps .txt onto its Markdown backend; make sure it is valid UTF-8 first.
        data = data.decode("utf-8", errors="replace").encode("utf-8")
    elif ext == ".eml":
        data = eml_to_utf8(data)
    result = _converter().convert(
        DocumentStream(name=name, stream=io.BytesIO(data)), raises_on_error=False
    )
    if result.status not in (ConversionStatus.SUCCESS, ConversionStatus.PARTIAL_SUCCESS):
        errs = "; ".join(e.error_message for e in result.errors) or str(result.status)
        raise ExtractionError(f"docling conversion failed: {errs}")
    return result.document


# ----------------------------------------------------------------------------- chunk packing


def _split_long(text: str, max_chars: int, overlap: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    pieces: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        if end < len(text):
            # prefer to cut on sentence/line boundaries
            cut = max(text.rfind(". ", start, end), text.rfind("\n", start, end))
            if cut > start + max_chars // 2:
                end = cut + 1
        pieces.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return [p for p in pieces if p]


def chunk_document(doc: DoclingDocument, title: str | None = None) -> list[Chunk]:
    """Docling HierarchicalChunker produces one chunk per structural element; pack small
    neighbours (same heading path) up to chunk_max_chars and split oversize ones."""
    max_chars = settings.chunk_max_chars
    min_chars = settings.chunk_min_chars
    overlap = settings.chunk_overlap_chars
    chunker = _chunker()

    raw: list[tuple[str, str]] = []  # (heading_path, text)
    for ch in chunker.chunk(doc):
        text = (ch.text or "").strip()
        if not text:
            continue
        headings = [h for h in (ch.meta.headings or []) if h]
        heading = " > ".join(headings) if headings else ""
        for piece in _split_long(text, max_chars, overlap):
            raw.append((heading, piece))

    packed: list[tuple[str, str]] = []
    for heading, text in raw:
        if packed:
            ph, pt = packed[-1]
            if ph == heading and len(pt) + len(text) + 2 <= max_chars:
                packed[-1] = (ph, pt + "\n\n" + text)
                continue
            if len(pt) < min_chars and len(pt) + len(text) + 2 <= max_chars:
                merged_heading = ph if ph == heading else (ph or heading)
                packed[-1] = (merged_heading, pt + "\n\n" + text)
                continue
        packed.append((heading, text))

    chunks: list[Chunk] = []
    for i, (heading, text) in enumerate(packed):
        context = " > ".join(x for x in [title, heading] if x)
        embed_text = f"{context}\n\n{text}" if context else text
        chunks.append(Chunk(ord=i, heading=heading or None, text=text, embed_text=embed_text))
    return chunks


def extract_chunks(name: str, data: bytes, title: str | None = None) -> list[Chunk]:
    return chunk_document(to_docling_document(name, data), title)
