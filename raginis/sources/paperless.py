"""Paperless-ngx REST source. Uses the already OCR'd `content` field, so no file bytes are
ever transferred or stored; raginis only keeps chunks + metadata."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import httpx

from raginis.config import settings
from raginis.sources import SourceItem

log = logging.getLogger(__name__)

FIELDS = (
    "id,title,content,created,modified,added,original_file_name,archive_serial_number,"
    "correspondent,document_type,tags,storage_path,page_count"
)


def citation_link(document_id: str | int) -> str:
    """Deep link to a document as shown in citations, built from RAGINIS_PAPERLESS_PUBLIC_URL.

    Independent of RAGINIS_PAPERLESS_URL, which stays the address raginis queries."""
    return f"{settings.paperless_public_base}/documents/{document_id}/details"


class PaperlessSource:
    name = "paperless"

    @staticmethod
    def rebuild_uri(source_id: str, metadata: dict[str, Any]) -> str | None:
        """Citation link from stored data only (for `raginis-ingest --refresh-uris`)."""
        return citation_link(source_id)

    def __init__(self) -> None:
        if not settings.paperless_token:
            raise RuntimeError("RAGINIS_PAPERLESS_TOKEN is required")
        self.client = httpx.Client(
            base_url=settings.paperless_url.rstrip("/"),
            headers={
                "Authorization": f"Token {settings.paperless_token}",
                "Accept": "application/json; version=9",
                "User-Agent": settings.user_agent,
            },
            timeout=httpx.Timeout(60.0, read=300.0),
            follow_redirects=True,
        )
        self._names: dict[str, dict[int, str]] = {}
        # OCR text of listed documents, keyed by source_id, handed out once by fetch(); kept out
        # of SourceItem.metadata so it can never end up in the documents.metadata jsonb.
        self._content: dict[str, str] = {}

    # Resolve ids -> names once per run so chunks carry human-readable metadata.
    def _lookup(self, endpoint: str) -> dict[int, str]:
        if endpoint not in self._names:
            names: dict[int, str] = {}
            url: str | None = f"/api/{endpoint}/?page_size=1000"
            while url:
                r = self.client.get(url)
                r.raise_for_status()
                data = r.json()
                names.update({row["id"]: row["name"] for row in data.get("results", [])})
                url = data.get("next")
            self._names[endpoint] = names
        return self._names[endpoint]

    def list(self) -> Iterator[SourceItem]:
        url: str | None = (
            f"/api/documents/?page_size={settings.paperless_page_size}&ordering=id&fields={FIELDS}"
        )
        while url:
            r = self.client.get(url)
            r.raise_for_status()
            data = r.json()
            for d in data.get("results", []):
                yield self._to_item(d)
            url = data.get("next")

    def _to_item(self, d: dict[str, Any]) -> SourceItem:
        tags = [self._lookup("tags").get(t, str(t)) for t in d.get("tags") or []]
        corr = d.get("correspondent")
        dtype = d.get("document_type")
        source_id = str(d["id"])
        self._content[source_id] = d.get("content") or ""
        meta = {
            "created": d.get("created"),
            "added": d.get("added"),
            "original_file_name": d.get("original_file_name"),
            "asn": d.get("archive_serial_number"),
            "correspondent": self._lookup("correspondents").get(corr) if corr else None,
            "document_type": self._lookup("document_types").get(dtype) if dtype else None,
            "tags": tags,
            "page_count": d.get("page_count"),
        }
        return SourceItem(
            source=self.name,
            source_id=source_id,
            title=d.get("title") or d.get("original_file_name") or f"document {d['id']}",
            name=f"paperless-{d['id']}.md",
            version=str(d.get("modified") or ""),
            uri=citation_link(d["id"]),
            mime="text/markdown",
            metadata=meta,
        )

    def fetch(self, item: SourceItem) -> bytes:
        """Already OCR'd text wrapped in a small Markdown header; `item.name` ends in .md."""
        content = self._content.pop(item.source_id, "")
        header = [f"# {item.title}"]
        for key in ("correspondent", "document_type", "created"):
            if item.metadata.get(key):
                header.append(f"- {key.replace('_', ' ')}: {item.metadata[key]}")
        if item.metadata.get("tags"):
            header.append(f"- tags: {', '.join(item.metadata['tags'])}")
        return ("\n".join(header) + "\n\n" + content).encode("utf-8")

    def close(self) -> None:
        self.client.close()
