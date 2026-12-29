from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from raginis import __version__


class Settings(BaseSettings):
    """All runtime configuration. Every field maps to the env var RAGINIS_<NAME>."""

    model_config = SettingsConfigDict(env_prefix="RAGINIS_", env_file=".env", extra="ignore")

    # --- database -----------------------------------------------------------
    database_url: str = "postgresql://raginis:raginis@db:5432/raginis"

    # --- inference (OpenAI-compatible server) --------------------------------
    openai_base_url: str = "http://dock.lan:4000/v1"
    openai_api_key: str = "sk-none"
    user_agent: str = f"raginis/{__version__}"
    embedding_model: str = "embed-gemma:300m"
    embedding_dimensions: int = 768
    embedding_batch_size: int = 32
    # Embedding batches of one document posted to the server at the same time (ingestion).
    embed_concurrency: int = 4
    chat_model: str = "Qwen3.8-Flash"
    # "off" injects chat_template_kwargs.enable_thinking=false, "on" forces it on,
    # "passthrough" leaves whatever the client sent.
    thinking: Literal["off", "on", "passthrough"] = "off"
    upstream_timeout_s: float = 300.0

    # --- exposed API ---------------------------------------------------------
    served_model_id: str = "raginis"
    api_key: str | None = None  # bearer token Open WebUI must send; None = no auth
    host: str = "0.0.0.0"
    port: int = 8080

    # --- retrieval -----------------------------------------------------------
    top_k: int = 8
    candidate_k: int = 40  # per-retriever candidates before fusion
    hybrid: bool = True  # vector + full-text fusion (RRF)
    min_similarity: float = 0.0
    max_context_chars: int = 24000
    # tsvector config; "simple" is language agnostic, "english"/"polish" (if installed) add stemming
    fts_config: str = "simple"

    # --- tool API limits (Open WebUI tool plugin) ------------------------------
    # Largest k / limit a client may ask for on /v1/search, /v1/documents, /v1/related, /v1/stats
    tool_max_limit: int = 50
    # Default per-chunk character cap returned by /v1/search and /v1/documents/{id}
    tool_default_chars: int = 4000

    # --- chunking ------------------------------------------------------------
    chunk_max_chars: int = 1800  # ~450 tokens, well under EmbeddingGemma's 2048-token input
    chunk_min_chars: int = 200
    chunk_overlap_chars: int = 150

    # --- Nextcloud -----------------------------------------------------------
    nextcloud_url: str = "http://nexidi.lan"  # address raginis crawls over WebDAV
    nextcloud_public_url: str = ""  # address cited in links; "" = nextcloud_url
    nextcloud_user: str = ""
    nextcloud_password: str = ""  # use an app password
    nextcloud_folders: list[str] = Field(default_factory=lambda: ["/"])
    nextcloud_exclude: list[str] = Field(default_factory=list)  # path prefixes or globs to skip

    # --- Paperless-ngx -------------------------------------------------------
    paperless_url: str = "http://dock.lan:8081"  # address raginis queries over REST
    paperless_public_url: str = ""  # address cited in links; "" = paperless_url
    paperless_token: str = ""
    paperless_page_size: int = 100

    # --- ingestion -----------------------------------------------------------
    extensions: list[str] = Field(
        default_factory=lambda: [".msg", ".eml", ".pdf", ".docx", ".pptx", ".txt", ".md"]
    )
    max_file_bytes: int = 100 * 1024 * 1024
    # Documents fetched + extracted in parallel during ingestion; all DB work stays on the
    # main thread. 1 = fully sequential.
    ingest_workers: int = 4
    log_level: str = "INFO"

    # --- citation link bases ---------------------------------------------------
    @property
    def nextcloud_public_base(self) -> str:
        """Base of the Nextcloud links shown to the user; falls back to the crawled address."""
        return (self.nextcloud_public_url or self.nextcloud_url).rstrip("/")

    @property
    def paperless_public_base(self) -> str:
        """Base of the Paperless links shown to the user; falls back to the queried address."""
        return (self.paperless_public_url or self.paperless_url).rstrip("/")


settings = Settings()
