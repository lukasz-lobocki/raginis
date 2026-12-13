"""Nextcloud WebDAV source. Files are streamed into memory only for the duration of
extraction; nothing is written to disk."""

from __future__ import annotations

import logging
import posixpath
from collections.abc import Iterator
from pathlib import PurePosixPath
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree as ET

import httpx

from raginis.config import settings
from raginis.sources import Payload, SourceItem

log = logging.getLogger(__name__)

NS = {"d": "DAV:", "oc": "http://owncloud.org/ns", "nc": "http://nextcloud.org/ns"}
PROPFIND_BODY = """<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.org/ns">
  <d:prop>
    <d:getetag/><d:getlastmodified/><d:getcontenttype/><d:getcontentlength/>
    <d:resourcetype/><oc:fileid/>
  </d:prop>
</d:propfind>"""


def citation_link(fileid: str) -> str:
    """Deep link to a file as shown in citations, built from RAGINIS_NEXTCLOUD_PUBLIC_URL.

    Independent of RAGINIS_NEXTCLOUD_URL, which stays the address raginis crawls."""
    return f"{settings.nextcloud_public_base}/f/{fileid}"


class NextcloudSource:
    name = "nextcloud"

    def __init__(self) -> None:
        if not settings.nextcloud_user or not settings.nextcloud_password:
            raise RuntimeError("RAGINIS_NEXTCLOUD_USER / RAGINIS_NEXTCLOUD_PASSWORD are required")
        self.base = settings.nextcloud_url.rstrip("/")
        self.user = settings.nextcloud_user
        self.dav_root = f"/remote.php/dav/files/{quote(self.user)}"
        self.client = httpx.Client(
            base_url=self.base,
            auth=(self.user, settings.nextcloud_password),
            headers={"User-Agent": settings.user_agent, "OCS-APIRequest": "true"},
            timeout=httpx.Timeout(60.0, read=600.0),
            follow_redirects=True,
        )
        self.exts = {e.lower() for e in settings.extensions}
        self.exclude = [self._norm(p) for p in settings.nextcloud_exclude]

    @staticmethod
    def _norm(path: str) -> str:
        path = "/" + path.strip("/")
        return path if path == "/" else path + "/"

    def _dav_url(self, path: str) -> str:
        return self.dav_root + quote(path, safe="/")

    def _href_to_path(self, href: str) -> str:
        path = unquote(urlsplit(href).path)
        prefix = unquote(self.dav_root)
        path = path.removeprefix(prefix)
        return "/" + path.strip("/")

    def _propfind(self, path: str) -> ET.Element:
        r = self.client.request(
            "PROPFIND",
            self._dav_url(path if path.endswith("/") else path + "/"),
            content=PROPFIND_BODY,
            headers={"Depth": "1", "Content-Type": "application/xml"},
        )
        if r.status_code == 404:
            raise FileNotFoundError(path)
        r.raise_for_status()
        return ET.fromstring(r.content)

    def list(self) -> Iterator[SourceItem]:
        seen: set[str] = set()
        for folder in settings.nextcloud_folders:
            yield from self._walk(self._norm(folder).rstrip("/") or "/", seen)

    def _walk(self, folder: str, seen: set[str]) -> Iterator[SourceItem]:
        if any(self._norm(folder).startswith(ex) for ex in self.exclude):
            return
        try:
            tree = self._propfind(folder)
        except FileNotFoundError:
            log.warning("nextcloud folder not found: %s", folder)
            return
        subfolders: list[str] = []
        for resp in tree.findall("d:response", NS):
            href = resp.findtext("d:href", default="", namespaces=NS)
            path = self._href_to_path(href)
            if path == folder or path in seen:
                continue
            prop = resp.find("d:propstat/d:prop", NS)
            if prop is None:
                continue
            is_dir = prop.find("d:resourcetype/d:collection", NS) is not None
            if is_dir:
                subfolders.append(path)
                continue
            seen.add(path)
            ext = PurePosixPath(path).suffix.lower()
            if ext not in self.exts:
                continue
            size = int(prop.findtext("d:getcontentlength", default="0", namespaces=NS) or 0)
            if size > settings.max_file_bytes:
                log.warning("skipping %s: %d bytes exceeds limit", path, size)
                continue
            etag = (prop.findtext("d:getetag", default="", namespaces=NS) or "").strip('"')
            fileid = prop.findtext("oc:fileid", default="", namespaces=NS)
            yield SourceItem(
                source=self.name,
                source_id=path,
                title=PurePosixPath(path).name,
                name=PurePosixPath(path).name,
                version=etag or prop.findtext("d:getlastmodified", default="", namespaces=NS),
                uri=citation_link(fileid) if fileid else None,
                mime=prop.findtext("d:getcontenttype", default=None, namespaces=NS),
                size=size,
                metadata={
                    "path": path,
                    "folder": posixpath.dirname(path),
                    "fileid": fileid,
                    "modified": prop.findtext("d:getlastmodified", default="", namespaces=NS),
                },
            )
        for sub in subfolders:
            yield from self._walk(sub, seen)

    def fetch(self, item: SourceItem) -> Payload:
        r = self.client.get(self._dav_url(item.source_id))
        r.raise_for_status()
        return Payload(data=r.content)

    def close(self) -> None:
        self.client.close()
