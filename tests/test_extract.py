"""Offline extraction/chunking tests: build small fixtures on the fly for every supported format."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from raginis.config import settings
from raginis.extract import ExtractionError, extract_chunks, pdf_to_markdown


def _docx() -> bytes:
    import docx

    d = docx.Document()
    d.add_heading("Quarterly report", level=1)
    d.add_paragraph("Revenue grew by twelve percent compared to last year.")
    d.add_heading("Risks", level=2)
    d.add_paragraph("Supply chain delays remain the main risk.")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _pptx() -> bytes:
    from pptx import Presentation

    p = Presentation()
    s = p.slides.add_slide(p.slide_layouts[1])
    s.shapes.title.text = "Roadmap 2026"
    s.placeholders[1].text = "Ship raginis to the homelab"
    buf = io.BytesIO()
    p.save(buf)
    return buf.getvalue()


def _pdf() -> bytes:
    # minimal single-page PDF with a text layer; offsets in the xref table are recomputed below
    content = b"BT /F1 12 Tf 50 750 Td (Hello from a PDF text layer) Tj ET"
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        b"<< /Length %d >>stream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    trailer = b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
    out.write(trailer % (len(objs) + 1, xref))
    return out.getvalue()


def _msg() -> bytes:
    # Real Outlook .msg fixture (MIT, from python-oxmsg; see tests/fixtures/LICENSE-python-oxmsg)
    return (Path(__file__).parent / "fixtures" / "no-attachments.msg").read_bytes()


def _eml() -> bytes:
    from email.message import EmailMessage

    m = EmailMessage()
    m["Subject"] = "Weekly sync"
    m["From"] = "alice@neverland.com"
    m["To"] = "bob@neverland.com"
    m.set_content("Let's meet on Tuesday to review the raginis rollout plan.")
    return m.as_bytes()


def _eml_legacy(cte: str) -> bytes:
    # Legacy charset (iso-8859-2) with a non-ASCII body under each common transfer encoding.
    import base64
    import quopri

    raw = "Zażółć gęślą jaźń".encode("iso-8859-2")
    body = {
        "8bit": raw,
        "quoted-printable": quopri.encodestring(raw),
        "base64": base64.encodebytes(raw),
    }[cte]
    headers = (
        b"Subject: Spotkanie\r\n"
        b"From: alice@neverland.com\r\n"
        b"To: bob@neverland.com\r\n"
        b"Content-Type: text/plain; charset=iso-8859-2\r\n"
        b"Content-Transfer-Encoding: " + cte.encode() + b"\r\n"
        b"\r\n"
    )
    return headers + body


@pytest.mark.parametrize(
    "name,data,needle",
    [
        ("report.docx", _docx(), "twelve percent"),
        ("deck.pptx", _pptx(), "raginis"),
        ("notes.md", b"# Notes\n\nBuy milk and **eggs**.\n", "milk"),
        ("plain.txt", b"just a plain text file\n\nwith two paragraphs", "plain text"),
        ("mail.msg", _msg(), "peterpan@neverland.com"),
        ("mail.eml", _eml(), "raginis rollout"),
        ("doc.pdf", _pdf(), "PDF text layer"),
    ],
)
def test_extract_every_format(name, data, needle):
    chunks = extract_chunks(name, data, title="T")
    assert chunks, f"no chunks for {name}"
    joined = " ".join(c.text for c in chunks).lower()
    assert needle.lower() in joined
    assert all(c.embed_text.startswith("T") for c in chunks)


def test_pdf_without_text_layer_raises():
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument.new()
    pdf.new_page(100, 100)
    buf = io.BytesIO()
    pdf.save(buf)
    assert pdf_to_markdown(buf.getvalue()) == ""
    with pytest.raises(ExtractionError):
        extract_chunks("blank.pdf", buf.getvalue())


@pytest.mark.parametrize("cte", ["8bit", "quoted-printable", "base64"])
def test_eml_legacy_charset_is_decoded(cte):
    chunks = extract_chunks("mail.eml", _eml_legacy(cte), title="T")
    joined = " ".join(c.text for c in chunks)
    assert "Zażółć gęślą jaźń" in joined


def test_unsupported_extension():
    with pytest.raises(ExtractionError):
        extract_chunks("image.png", b"\x89PNG")


def test_chunks_respect_max_and_pack_small(monkeypatch):
    monkeypatch.setattr(settings, "chunk_max_chars", 300)
    monkeypatch.setattr(settings, "chunk_min_chars", 100)
    monkeypatch.setattr(settings, "chunk_overlap_chars", 20)
    long_para = ("Sentence number one is here. " * 40).strip()
    md = "# H\n\n" + "\n\n".join(f"tiny {i}." for i in range(20)) + "\n\n## Long\n\n" + long_para
    chunks = extract_chunks("x.md", md.encode())
    assert all(len(c.text) <= 300 for c in chunks)
    # the 20 tiny paragraphs must have been packed together, not emitted one by one
    assert sum(1 for c in chunks if c.heading == "H") < 5
    assert any(c.heading == "H > Long" for c in chunks)
    assert [c.ord for c in chunks] == list(range(len(chunks)))
