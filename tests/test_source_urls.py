from raginis.config import settings
from raginis.db import Hit
from raginis.retrieval import build_context
from raginis.sources.nextcloud import NextcloudSource
from raginis.sources.paperless import PaperlessSource


def test_nextcloud_public_url_is_used(monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_user", "raginis")
    monkeypatch.setattr(settings, "nextcloud_password", "secret")
    monkeypatch.setattr(settings, "nextcloud_url", "http://nextcloud.internal")
    monkeypatch.setattr(settings, "nextcloud_public_url", "https://files.example.com")

    source = NextcloudSource()
    assert source.public_base == "https://files.example.com"
    source.close()


def test_paperless_public_url_is_used(monkeypatch):
    monkeypatch.setattr(settings, "paperless_token", "secret")
    monkeypatch.setattr(settings, "paperless_url", "http://paperless.internal")
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.com/")

    source = PaperlessSource()
    assert source.public_base == "https://docs.example.com"

    item = source._to_item(
        {
            "id": 42,
            "title": "Invoice",
            "modified": "2026-12-13",
            "tags": [],
            "correspondent": None,
            "document_type": None,
            "content": "text",
        }
    )
    assert item.uri == "https://docs.example.com/documents/42/details"
    source.close()


def test_public_urls_replace_existing_internal_links(monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_public_url", "https://files.example.com")
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.com")

    hits = [
        Hit(
            chunk_id=1,
            document_id=1,
            ord=0,
            heading=None,
            content="Nextcloud passage",
            title="contract.pdf",
            uri="http://nextcloud.internal/f/123",
            source="nextcloud",
            source_id="/Documents/contract.pdf",
            score=0.9,
        ),
        Hit(
            chunk_id=2,
            document_id=2,
            ord=0,
            heading=None,
            content="Paperless passage",
            title="Invoice",
            uri="http://paperless.internal/documents/42/details",
            source="paperless",
            source_id="42",
            score=0.8,
        ),
    ]

    context, sources = build_context(hits)

    assert "<https://files.example.com/f/123>" in context
    assert "<https://docs.example.com/documents/42/details>" in context
    assert sources[0]["uri"] == "https://files.example.com/f/123"
    assert sources[1]["uri"] == "https://docs.example.com/documents/42/details"
