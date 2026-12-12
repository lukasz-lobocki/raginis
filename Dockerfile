FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    # Belt and braces: nothing may be fetched from Hugging Face at run time.
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    RAGINIS_HOST=0.0.0.0 \
    RAGINIS_PORT=8080

WORKDIR /app

COPY pyproject.toml README.md ./
COPY raginis ./raginis

# docling-slim with only the model-free format backends (no torch, no HF models).
RUN pip install --upgrade pip && pip install .

RUN useradd --system --uid 10001 --create-home raginis
USER raginis

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import httpx,os,sys; sys.exit(0 if httpx.get(f'http://127.0.0.1:{os.environ[\"RAGINIS_PORT\"]}/healthz').status_code==200 else 1)"

CMD ["raginis-server"]
