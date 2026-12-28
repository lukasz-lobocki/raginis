"""
title: raginis
author: lukasz-lobocki
description: Search the raginis pgvector index (Nextcloud + Paperless-ngx documents) on demand.
version: 1.1.0
license: MIT
categories: [rag, documents, search]
---
Tool for Open WebUI that queries a running raginis server through its read-only JSON API.

Unlike the `raginis` chat model, which retrieves automatically on every message, these functions
are called by the model itself: it can search, browse what is indexed, open a whole document,
find related material and check how fresh the index is.

Install
-------
Admin Panel -> Functions -> "+" -> type **Tool** -> paste this file -> Save -> switch it on.
Then open the tool's settings and set **Base URL**, e.g. `http://dock.lan:8080/v1`
(or `http://raginis:8080/v1` when Open WebUI shares the raginis Docker network), plus the
**Api Key** if `RAGINIS_API_KEY` is set.

Sandbox notes (this file is written to pass the Monty tool sandbox)
------------------------------------------------------------------
* every public method is `async def`, there are no third-party imports and no `requirements:`
  frontmatter, both of which the sandbox rejects at save time;
* the only way out of the sandbox is the injected
  `http_request(method, url, params=None, headers=None, json=None, data=None)`, which validates the
  URL. Reaching a **private / LAN** raginis address therefore needs `ENABLE_LOCAL_WEB_FETCH=true`
  (or a matching `WEB_FETCH_FILTER_LIST` entry) in the Open WebUI container, otherwise requests are
  refused before they leave it;
* Valves defaults must be plain literals, so configuration lives here only - `os.getenv` is not
  available inside the sandbox.

Nothing here writes to the index; ingestion stays `scripts/ingest.sh`.
"""

from pydantic import BaseModel, Field


class Tools:
    class Valves(BaseModel):
        base_url: str = Field(
            default="http://localhost:8080/v1",
            description="raginis API root, including /v1, e.g. http://dock.lan:8080/v1",
        )
        api_key: str = Field(
            default="",
            description="Bearer token matching RAGINIS_API_KEY; empty when auth is disabled",
        )
        top_k: int = Field(
            default=6,
            description="Passages returned by raginis_search when the model does not ask for k",
        )
        max_chars: int = Field(
            default=1200,
            description="Character cap per passage, keeps the model context small",
        )
        show_links: bool = Field(
            default=True,
            description="Include Nextcloud / Paperless deep links in results",
        )

    def __init__(self) -> None:
        self.valves = self.Valves()

    # ---------------------------------------------------------------- internals

    def _url(self, path: str) -> str:
        return self.valves.base_url.rstrip("/") + path

    def _headers(self) -> dict:
        if self.valves.api_key:
            return {"Authorization": "Bearer " + self.valves.api_key}
        return {}

    async def _get(self, path: str, params: dict) -> tuple:
        """GET one endpoint through the sandbox network bridge -> (data, error_message)."""
        # The sandbox bridge only accepts str/int/float query values, so bools go as "true"/"false".
        clean = {
            k: (str(v).lower() if isinstance(v, bool) else v)
            for k, v in params.items()
            if v is not None
        }
        try:
            resp = await http_request(  # noqa: F821 - injected by the Open WebUI tool sandbox
                "GET", self._url(path), params=clean, headers=self._headers()
            )
        except NameError:
            return None, (
                "http_request() is not available: enable the Open WebUI tool sandbox (Monty) "
                "for tools, or run this function unsandboxed with a network library."
            )
        except Exception as e:  # DNS, connection refused, timeout, URL filtered by SSRF checks ...
            return None, f"cannot reach raginis at {self._url(path)}: {e}"

        status = resp.get("status") or 0
        data = resp.get("json")
        if status < 200 or status >= 300:
            detail = ""
            if isinstance(data, dict):
                detail = str((data.get("error") or {}).get("message") or "")
            return None, f"raginis returned HTTP {status}" + (f": {detail}" if detail else "")
        if data is None:
            return None, "raginis answered with non-JSON text (is the Base URL pointing at /v1?)"
        return data, None

    def _passages(self, hits: list) -> str:
        lines = []
        cap = self.valves.max_chars
        for i, h in enumerate(hits, start=1):
            title = h.get("title") or h.get("source_id") or "(untitled)"
            head = f"[{i}] {title} - {h.get('source')}/{h.get('source_id')}"
            if h.get("heading"):
                head += f" § {h['heading']}"
            if self.valves.show_links and h.get("uri"):
                head += f" ({h['uri']})"
            if h.get("score") is not None:
                head += f" [score {round(float(h['score']), 4)}]"
            body = h.get("content") or ""
            if cap and len(body) > cap:
                body = body[:cap] + "…"
            lines.append(head + "\n" + body)
        return "\n\n".join(lines)

    def _document_line(self, d: dict) -> str:
        title = d.get("title") or d.get("source_id") or "(untitled)"
        bits = [f"id={d.get('id')}", title, f"{d.get('source')}/{d.get('source_id')}"]
        if d.get("mime"):
            bits.append(str(d["mime"]))
        bits.append(f"{d.get('chunk_count', 0)} chunks")
        if d.get("indexed_at"):
            bits.append(f"indexed {str(d['indexed_at'])[:10]}")
        if self.valves.show_links and d.get("uri"):
            bits.append(str(d["uri"]))
        return " · ".join(bits)

    # ---------------------------------------------------------------- tools

    async def raginis_search(self, query: str, k: int = 0, source: str = "") -> str:
        """
        Hybrid semantic + keyword search over the user's personal documents (Nextcloud files and
        the Paperless-ngx archive) indexed in raginis. Use it for any question about those
        documents. Returns numbered passages to cite as [n].

        Args:
            query: What to look for, in the language of the user's question, phrased as the
                information needed rather than as keywords.
            k: How many passages to return; 0 uses the tool default.
            source: Restrict to "nextcloud" or "paperless"; empty means both.
        """
        data, err = await self._get(
            "/search",
            {
                "q": query,
                "k": k or self.valves.top_k,
                "max_chars": self.valves.max_chars,
                "source": source or None,
            },
        )
        if err:
            return f"Search failed. {err}"
        hits = data.get("hits") or []
        if not hits:
            return (
                f"No passages found for {query!r}. Try different wording, another source, "
                "or raginis_list_documents / raginis_index_status."
            )
        return f"Found {len(hits)} passage(s) for {query!r}:\n\n" + self._passages(hits)

    async def raginis_list_documents(
        self,
        query: str = "",
        source: str = "",
        mime: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> str:
        """
        List which documents are indexed in raginis, newest first, each with its document id
        (used by raginis_get_document). Use it to see what exists, to inventory a folder or a
        correspondent, or when you do not know the exact wording to search for.

        Args:
            query: Case-insensitive match on document title or path/filename; empty = no filter.
            source: "nextcloud" or "paperless"; empty means both.
            mime: MIME prefix filter, e.g. "application/pdf"; empty = any.
            limit: Maximum number of rows (the server caps it).
            offset: Skip this many rows, to page through a longer list.
        """
        data, err = await self._get(
            "/documents",
            {
                "q": query or None,
                "source": source or None,
                "mime": mime or None,
                "limit": limit,
                "offset": offset,
            },
        )
        if err:
            return f"Listing documents failed. {err}"
        docs = data.get("documents") or []
        if not docs:
            return f"No indexed documents match query={query!r}, source={source or 'any'}."
        start = data.get("offset", offset)
        total = data.get("total", len(docs))
        head = f"{total} matching document(s), showing {start}\u2013{start + len(docs) - 1}:"
        return head + "\n" + "\n".join(self._document_line(d) for d in docs)

    async def raginis_get_document(self, document_id: int, max_chars: int = 0) -> str:
        """
        Read an indexed document in full: metadata, citation link and its chunks in reading order.
        Use it after a search or raginis_list_documents gave you a document id and the retrieved
        passages are not enough to answer.

        Args:
            document_id: The id shown in search or listing results.
            max_chars: Character cap per chunk; 0 uses the server default.
        """
        data, err = await self._get(f"/documents/{document_id}", {"max_chars": max_chars or None})
        if err:
            return f"Could not load document {document_id}. {err}"
        chunks = data.get("chunks") or []
        parts = [self._document_line(data)]
        if not chunks:
            return parts[0] + "\n(no text stored for this document)"
        budget = self.valves.max_chars * 8
        used = 0
        shown = 0
        for c in chunks:
            label = f"--- chunk {c.get('ord')} ---"
            if c.get("heading"):
                label += f" {c['heading']}"
            block = label + "\n" + (c.get("content") or "")
            if used + len(block) > budget and used:
                parts.append(f"(… {len(chunks) - shown} further chunk(s) omitted)")
                break
            used += len(block)
            shown += 1
            parts.append(block)
        return "\n".join(parts)

    async def raginis_related(
        self,
        document_id: int = 0,
        chunk_id: int = 0,
        k: int = 0,
        include_same_document: bool = False,
    ) -> str:
        """
        Find passages related to a document (its chunk embeddings averaged into one vector) or to a
        single chunk. Use it to discover other documents on the same subject, or the rest of the
        material around one promising passage.

        Args:
            document_id: Document to expand on - give this or chunk_id, never both.
            chunk_id: Single chunk to expand on - give this or document_id, never both.
            k: How many passages to return; 0 uses the tool default.
            include_same_document: Also return passages from that same document.
        """
        if bool(document_id) == bool(chunk_id):
            return "Provide exactly one of document_id or chunk_id."
        data, err = await self._get(
            "/related",
            {
                "document_id": document_id or None,
                "chunk_id": chunk_id or None,
                "k": k or self.valves.top_k,
                "max_chars": self.valves.max_chars,
                "same_document": include_same_document,
            },
        )
        if err:
            return f"Looking for related passages failed. {err}"
        hits = data.get("hits") or []
        if not hits:
            return "No related passages found."
        return "Related passages:\n\n" + self._passages(hits)

    async def raginis_index_status(self) -> str:
        """
        Report the state of the raginis index: documents and chunks stored, duplicates, when it was
        last ingested, and the recent ingestion runs including their failures. Use it when results
        look stale or empty, or when the user asks what is indexed or whether ingestion worked.
        """
        data, err = await self._get("/stats", {})
        if err:
            return f"Could not read index status. {err}"
        lines = [
            f"Documents: {data.get('documents')} ({data.get('duplicates')} of them duplicates)",
            f"Chunks: {data.get('chunks')}",
            f"Last ingest: {data.get('last_ingest') or 'never'}",
        ]
        runs = data.get("runs") or []
        if runs:
            lines.append("Recent runs:")
            for r in runs:
                line = (
                    f"- {str(r.get('started_at'))[:19]} {r.get('source')}: seen {r.get('seen')},"
                    f" indexed {r.get('indexed')}, skipped {r.get('skipped')},"
                    f" failed {r.get('failed')}, pruned {r.get('pruned')},"
                    f" {r.get('finished_at') or 'still running'}"
                )
                if r.get("error"):
                    line += f" ERROR: {r['error']}"
                lines.append(line)
        return "\n".join(lines)
