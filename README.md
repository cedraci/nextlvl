# nextlvl — Data Foundation

Phase 1 of the client-portfolio-request assistant: ingests daily
custodian holdings exports (emailed CSV/Excel attachments) into a
PostgreSQL database.

## Local setup

```bash
pip install -e ".[dev]"
cp .env.example .env   # fill in real values
alembic upgrade head
```

## Running

```bash
nextlvl-ingest             # normal run: fetch, load, log
nextlvl-ingest --dry-run   # parse and validate only, no DB writes
```

## Scheduled deployment

**Azure VM cron** — run daily at 07:00 UTC:

```
0 7 * * * cd /opt/nextlvl && /opt/nextlvl/.venv/bin/nextlvl-ingest >> /var/log/nextlvl-ingest.log 2>&1
```

**Azure Function (timer trigger)** — wrap `nextlvl.cli.main` in a
timer-triggered function with a daily CRON schedule
(`0 0 7 * * *`). The function wrapper itself is not part of this
phase; `main()` is already side-effect-free enough to call directly
from one with no changes.

## Running the content indexing pipeline

### Prerequisites

- Ollama installed and running, with the embedding model pulled:
  ```bash
  ollama pull mxbai-embed-large
  ```
- Tesseract OCR installed (for scanned PDF pages):
  - Windows: `choco install tesseract`
  - Linux: `apt install tesseract-ocr`
- The `vector` PostgreSQL extension available (the `pgvector/pgvector:pg16`
  Docker image, or an equivalent managed Postgres with pgvector support).

### Running

```bash
alembic upgrade head       # applies the documents/document_chunks/sync_state schema
nextlvl-index               # syncs all mailboxes and SharePoint sites since last run
```

### Scheduled deployment

Same pattern as the custodian ingestion pipeline (see above) — add a cron
entry or Azure Function timer trigger calling `nextlvl-index` on a schedule
(e.g. hourly, since this pipeline uses incremental delta sync and is safe
to run more frequently than the once-daily custodian job).

## Running the email enquiry agent

### Prerequisites

- Everything the content indexing pipeline needs (Ollama, Tesseract, pgvector),
  plus a larger local model pulled for drafting replies:
  ```bash
  ollama pull llama3.3:70b
  ```
  This is a 70B-class model — it needs a GPU with at least ~40GB of VRAM to
  run at a reasonable quantization. If your hardware is smaller, a lighter
  model (e.g. a 14B or 32B-class instruction-tuned model) can be substituted
  by changing `OLLAMA_DRAFTING_MODEL` — no code change required.

### How employees flag an enquiry

Apply the `Draft-Reply` category to any email (in your own mailbox) that
needs an AI-drafted reply. The agent checks every employee mailbox hourly;
flagged emails get a draft reply created directly in your Drafts folder,
threaded to the original message. **Review it before sending — it is never
sent automatically.** If the agent couldn't tell which client the enquiry
was from, the draft will say so at the top.

### Running

```bash
alembic upgrade head   # applies the enquiries/enquiry_drafts schema
nextlvl-agent           # checks flagged emails, drafts replies, and reconciles prior drafts' outcomes
```

### Scheduled deployment

Same pattern as the other two pipelines — add an hourly cron entry or Azure
Function timer trigger calling `nextlvl-agent`.

## Testing

Requires Docker (for the ephemeral test PostgreSQL container):

```bash
pytest
```
