from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol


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
    size: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class Payload:
    """Either raw bytes to run through the extractor, or already extracted text."""

    data: bytes | None = None
    text: str | None = None


class Source(Protocol):
    name: str

    def list(self) -> Iterator[SourceItem]: ...

    def fetch(self, item: SourceItem) -> Payload: ...
