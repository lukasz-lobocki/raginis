"""Source links: RAGINIS_*_PUBLIC_URL decides the address cited in answers, not the address
raginis crawls with."""

from __future__ import annotations

from xml.etree import ElementTree as ET

import pytest

from raginis.config import settings
from raginis.db import Hit, StoredDoc
from raginis.ingest import rebuild_uri
from raginis.retrieval import build_context
from raginis.sources import SourceItem
from raginis.sources.nextcloud import NextcloudSource
from raginis.sources.paperless import PaperlessSource

NC_PROPFIND = """<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:response>
    <d:href>/remote.php/dav/files/bertrand/Documents/invoice.pdf</d:href>
    <d:propstat><d:prop>
      <d:getetag>"abc123"</d:getetag><d:getcontenttype>application/pdf</d:getcontenttype>
      <d:getcontentlength>1234</d:getcontentlength><d:resourcetype/>
      <oc:fileid>4242</oc:fileid>
    </d:prop></d:propstat>
  </d:response>
</d:multistatus>"""


@pytest.fixture
def nc_settings(monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_url", "http://nexidi.lan/")
    monkeypatch.setattr(settings, "nextcloud_public_url", "")
    monkeypatch.setattr(settings, "nextcloud_user", "bertrand")
    monkeypatch.setattr(settings, "nextcloud_password", "app-password")
    monkeypatch.setattr(settings, "nextcloud_folders", ["/Documents"])
    monkeypatch.setattr(settings, "nextcloud_exclude", [])


@pytest.fixture
def pl_settings(monkeypatch):
    monkeypatch.setattr(settings, "paperless_url", "http://dock.lan:8081/")
    monkeypatch.setattr(settings, "paperless_public_url", "")
    monkeypatch.setattr(settings, "paperless_token", "tok")


def _items(source: NextcloudSource, body: str = NC_PROPFIND):
    source._propfind = lambda path: ET.fromstring(body)
    return list(source.list())


def test_nextcloud_link_falls_back_to_crawled_url(nc_settings):
    src = NextcloudSource()
    try:
        assert _items(src)[0].uri == "http://nexidi.lan/f/4242"
    finally:
        src.close()


def test_nextcloud_link_uses_public_url(nc_settings, monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_public_url", "https://cloud.example.org/")
    src = NextcloudSource()
    try:
        assert _items(src)[0].uri == "https://cloud.example.org/f/4242"
        # crawling itself still goes to the internal address
        assert src.client.base_url.host == "nexidi.lan"
    finally:
        src.close()


def test_nextcloud_file_without_fileid_has_no_link(nc_settings):
    src = NextcloudSource()
    try:
        items = _items(src, NC_PROPFIND.replace("<oc:fileid>4242</oc:fileid>", ""))
        assert items[0].uri is None
    finally:
        src.close()


def test_paperless_link_falls_back_to_queried_url(pl_settings):
    src = PaperlessSource()
    try:
        item = src._to_item({"id": 77, "title": "Invoice", "tags": []})
        assert item.uri == "http://dock.lan:8081/documents/77/details"
    finally:
        src.close()


def test_paperless_link_uses_public_url(pl_settings, monkeypatch):
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.org")
    src = PaperlessSource()
    try:
        item = src._to_item({"id": 77, "title": "Invoice", "tags": []})
        assert item.uri == "https://docs.example.org/documents/77/details"
        assert src.client.base_url.host == "dock.lan"
    finally:
        src.close()


def test_context_and_sources_carry_the_link():
    hit = Hit(
        chunk_id=1, document_id=2, ord=0, heading=None, content="body text",
        title="Invoice", uri="https://cloud.example.org/f/4242", source="nextcloud",
        source_id="/Documents/invoice.pdf", score=0.5,
    )
    context, sources = build_context([hit])
    assert "<https://cloud.example.org/f/4242>" in context
    assert sources[0]["uri"] == "https://cloud.example.org/f/4242"


def test_source_item_defaults_to_no_link():
    item = SourceItem(source="nextcloud", source_id="/x.txt", title="x", name="x.txt", version="v")
    assert item.uri is None


# --refresh-uris rebuilds stored links from metadata alone: no crawling, no credentials.


def test_rebuild_uri_nextcloud_from_metadata(nc_settings, monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_public_url", "https://cloud.example.org")
    doc = StoredDoc(id=1, source_id="/Documents/invoice.pdf", uri=None, metadata={"fileid": "4242"})
    assert rebuild_uri("nextcloud", doc) == "https://cloud.example.org/f/4242"


def test_rebuild_uri_nextcloud_without_fileid(nc_settings):
    doc = StoredDoc(id=1, source_id="/x.txt", uri="http://old/x.txt", metadata={})
    assert rebuild_uri("nextcloud", doc) is None


def test_rebuild_uri_paperless_from_source_id(pl_settings, monkeypatch):
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.org")
    doc = StoredDoc(id=7, source_id="77", uri=None, metadata={})
    assert rebuild_uri("paperless", doc) == "https://docs.example.org/documents/77/details"


def test_rebuild_uri_unknown_source():
    with pytest.raises(ValueError):
        rebuild_uri("dropbox", StoredDoc(id=1, source_id="x", uri=None, metadata={}))
