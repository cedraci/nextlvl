# Phase 2: Content Indexing — Design Spec

**Date:** 2026-07-10
**Status:** Approved for implementation planning

## Context

This is Phase 2 of the `nextlvl` initiative. Phase 1 (data foundation)
built a PostgreSQL database and a daily pipeline ingesting custodian
holdings files. This phase builds the second data source the future
AI agent (Phase 3) will draw on: a searchable index of unstructured
company content — employee Outlook mailboxes and company SharePoint
sites (PDF, Word, and Excel files).

This phase does not include the AI agent itself, email intake, or
answer drafting — those remain Phase 3/4, to be brainstormed
separately. This phase's deliverable is: content goes in, a searchable
index comes out.

## Scope decisions (from brainstorming)

- **Cost constraint:** no paid AI/search subscription service (Azure
  AI Search explicitly ruled out for cost reasons). Everything in this
  phase is self-hosted, accepting more hardware/CPU/GPU cost in
  exchange for no recurring per-usage billing.
- **Embedding model:** runs locally via **Ollama** on a GPU server
  (GPU confirmed available). Ollama is used for embeddings only in
  this phase — no generative/summarization AI call happens during
  indexing.
- **Vector storage:** `pgvector` extension on the same PostgreSQL
  instance from Phase 1, combined with PostgreSQL's native full-text
  search (`tsvector`) for hybrid keyword+semantic retrieval. No new
  database service. This was chosen over a dedicated vector database
  (Qdrant) or a search engine (Elasticsearch/OpenSearch) because the
  initial content volume (thousands of documents/emails) doesn't need
  their specialized performance, and avoiding a second service to
  operate directly serves the cost/simplicity goal.
- **Document parsing:** self-hosted, open-source libraries only —
  PyMuPDF + Tesseract OCR for PDFs, `python-docx` for Word,
  `openpyxl`/`pandas` for Excel (same library Phase 1 already uses).
- **Data access:** Microsoft Graph API remains the access layer for
  Outlook and SharePoint — there is no viable open-source alternative
  for reading Microsoft 365 data (EWS is being deprecated by
  Microsoft; IMAP/POP lack SharePoint/calendar access and Microsoft
  has restricted them to OAuth-only). This is not a cost concern:
  Graph API access is included in the existing M365 licensing with no
  separate usage-based billing, unlike Azure AI Search.
- **Indexing scope:** all employee mailboxes and all SharePoint sites,
  to start (broadest coverage for the future agent).
- **Initial volume:** thousands of documents/emails total — small
  enough that a one-time full backfill needs no special
  batching/resumability beyond what the ongoing incremental sync
  already provides.
- **Sync strategy:** Microsoft Graph delta queries (incremental
  "what changed since last time"), not full re-scans, per mailbox and
  per SharePoint site independently.

## Architecture

Extends Phase 1's pattern (scheduled Python script, Graph API client
with retry/backoff, ops alerting on failure) with:

1. **Graph API sync module** — generalizes Phase 1's mailbox polling
   into delta-query-based sync across all employee mailboxes and all
   SharePoint sites/drives. Each source (one mailbox, or one
   site/drive) tracks its own delta token independently in
   `sync_state`, so one broken/slow source never blocks another.
2. **Parser dispatch** — one function per file type (PDF, Word, Excel,
   email body) producing extracted text with structural hints
   (headings, table boundaries) preserved where the format allows it.
3. **Chunker** — splits extracted text into semantically coherent
   pieces (paragraph/heading-based, not blind fixed-size windows),
   each chunk retaining a link to its source document and position.
4. **Embedder** — batches chunk text to Ollama's embedding endpoint
   (local HTTP call), with the same retry-with-backoff idiom Phase 1
   used for Graph API — Ollama is a local network dependency and can
   still hiccup (model reload, GPU contention).
5. **Loader** — upserts into `documents`/`document_chunks`,
   content-hash-based skip for unchanged items, soft-deletes items
   Graph reports as removed.
6. **Sync orchestrator** — the top-level script tying the above
   together per source, alerting ops on failure via the same
   `GraphClient.send_mail` mechanism as Phase 1.

Ollama runs on a GPU-equipped server. PostgreSQL (with `pgvector`
added) is the same instance from Phase 1.

## Data model

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE documents (
  id                 serial PRIMARY KEY,
  source_type        text NOT NULL,       -- 'email' | 'sharepoint_file'
  source_item_id     text NOT NULL,       -- Graph API item id
  source_owner       text NOT NULL,       -- mailbox address, or SharePoint site/drive id
  title              text,                -- email subject, or file name
  author             text,                -- sender, or file author
  file_type          text,                -- 'pdf' | 'docx' | 'xlsx' | 'email' | ...
  content_hash       text NOT NULL,       -- hash of extracted text; skip re-embed if unchanged
  source_modified_at timestamptz,
  indexed_at         timestamptz NOT NULL DEFAULT now(),
  deleted_at         timestamptz,         -- soft-delete when Graph reports removal
  UNIQUE (source_type, source_item_id)
);

CREATE TABLE document_chunks (
  id             bigserial PRIMARY KEY,
  document_id    int NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  chunk_index    int NOT NULL,
  content        text NOT NULL,
  content_tsv    tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
  embedding      vector(1024),            -- dimension matches the chosen Ollama model
  UNIQUE (document_id, chunk_index)
);
CREATE INDEX ON document_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX ON document_chunks USING gin (content_tsv);

CREATE TABLE sync_state (
  source_type    text NOT NULL,
  source_owner   text NOT NULL,           -- mailbox address, or site/drive id
  delta_token    text,                    -- opaque Graph API delta cursor
  last_run_at    timestamptz,
  last_status    text,                    -- 'success' | 'partial' | 'failed'
  PRIMARY KEY (source_type, source_owner)
);
```

Notes:
- `content_hash` lets metadata-only changes (common in SharePoint)
  skip re-embedding entirely, saving GPU time.
- `embedding` (HNSW index) and `content_tsv` (GIN index) live on the
  same table, so retrieval can run one hybrid SQL query rather than
  merging results from two separate systems — the concrete payoff of
  choosing pgvector over a dedicated vector database.
- `sync_state` is keyed per source individually; each mailbox/site
  advances its own delta token independently.
- Soft-delete (`deleted_at`) avoids special-casing an
  accidentally-deleted-then-restored file.

## Data flow

Scheduled run (e.g. hourly) → for each source in `sync_state`: call
the Graph delta endpoint with the stored `delta_token` (or perform a
full initial sync if none exists yet) → for each changed/new item:
download content, compute `content_hash`, skip if unchanged from the
stored hash → parse by file type → chunk → batch-embed via Ollama →
upsert into `documents`/`document_chunks` (replacing that document's
chunks atomically) → for items Graph reports as deleted, soft-delete
the row → only after every item in that source's batch has been
handled (successfully or permanently given up on), advance
`sync_state.delta_token` for that source.

## Error handling

Each item is processed independently within a source's batch: one bad
file (corrupt PDF, unsupported format) is logged and alerts ops (same
`send_mail` pattern as Phase 1) without blocking the rest of the batch
or blocking the delta token from advancing. Transient failures (Graph
API 5xx, a momentary Ollama connection issue, DB `OperationalError`)
retry with backoff, consistent with Phase 1.

One subtlety specific to delta sync: Graph delta tokens are opaque
cursors, not timestamps — they cannot be "rewound." The token only
advances once the entire batch it represents has been fully resolved
(each item either succeeded or was permanently logged as failed),
never mid-batch, to avoid silently skipping an item that simply
hasn't been retried yet.

## Testing strategy

- Unit tests per parser using real small fixture files (PDF, DOCX,
  XLSX, including malformed ones), following Phase 1's parser test
  pattern.
- Unit tests for the chunker verifying boundary and overlap behavior.
- Unit tests for the embedder against a **mocked** Ollama HTTP
  response (`httpx.MockTransport`, the same idiom Phase 1 used for
  Graph API) — the test suite must not require Ollama or a GPU to be
  installed on every developer machine.
- An integration test for the full sync pipeline against real
  PostgreSQL (testcontainers) with mocked Graph API and mocked Ollama,
  proving: a new item creates a document + chunks; a changed item
  re-embeds and replaces old chunks; an unchanged item (same
  `content_hash`) is skipped without calling Ollama at all; a deleted
  item is soft-deleted; the delta token only advances after the batch
  fully resolves.

## Out of scope for this phase

- The AI agent, retrieval-time query logic, and answer drafting
  (Phase 3).
- Enforcing access control at query time (e.g., restricting which
  mailbox/site content a given internal user or client can retrieve)
  — this phase captures enough provenance (`source_owner` on every
  document) to support that later, but does not implement enforcement
  itself.
- Client-facing email intake (Phase 3).
- Choosing the specific Ollama embedding model and its vector
  dimension — left to the implementation plan, since it depends on
  benchmarking against the actual GPU hardware available.
