from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol

# Names stored in documents.source; the API validates filters against these.
SOURCE_NAMES: tuple[str, ...] = ("nextcloud", "paperless")


@dataclass
class SourceItem:
    """A document as advertised by a source, before any content is fetched."""

    source: str
    source_id: str
    title: str
    name: str  # file name with extension, drives the extractor
    version: str  # etag / modified timestamp; change => re-index
    uri: str | None = None
    mime: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class Source(Protocol):
    name: str

    @staticmethod
    def rebuild_uri(source_id: str, metadata: dict[str, Any]) -> str | None:
        """Citation link of an indexed document from stored data alone; None to keep the old."""
        ...

    def list(self) -> Iterator[SourceItem]: ...

    def fetch(self, item: SourceItem) -> bytes:
        """Raw bytes of the document named `item.name`, to be run through the extractor.
        Ingestion calls this from several threads at once; it must be thread-safe."""
        ...

    def close(self) -> None: ...
