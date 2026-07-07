# Phase 1: Data Foundation — Design Spec

**Date:** 2026-07-07
**Status:** Approved for implementation planning

## Context

This is Phase 1 of a larger initiative: an AI agent that answers client
information requests about their financial portfolios by drawing on
(1) employee Outlook mailboxes, (2) SharePoint document libraries, and
(3) a database of portfolio holdings. The company currently has no
database and no automated processes for any of this.

Phase 1 builds the foundational piece everything else depends on: a
PostgreSQL database populated with client/account/holdings data sourced
from the custodian's daily export files. It does not include the AI
agent, email intake, or document indexing — those are separate phases
to be designed afterward.

## Scope decisions (from brainstorming)

- **Agent behavior (applies to later phases, noted here for context):**
  the agent will only draft replies; a human always reviews and sends.
  No auto-send in this system.
- **Source of truth for holdings:** custodian/PMS export files (not
  scattered across emails).
- **Custodian scope:** one custodian, CSV/Excel format, to start.
- **Delivery mechanism:** files arrive as email attachments to a
  mailbox, roughly daily.
- **Data content:** holdings/positions only (no transactions or
  performance returns yet).
- **History:** full daily snapshot history is retained, not just the
  latest.
- **Client/account identity:** derived from the custodian file itself
  (custodian account/client IDs); client email addresses are added
  separately by staff as a manual enrichment step.
- **Environment:** Microsoft 365 (Exchange Online + SharePoint Online),
  Graph API access via an app registration is obtainable from IT.
- **Scale:** medium — 50-500 clients, tens of employees, daily volume.
  PostgreSQL is the right database choice (not SQLite).
- **AI provider (for later phases):** Azure OpenAI, to keep client
  financial data inside the Microsoft/Azure compliance boundary.
- **Deployment:** Azure (VM or App Service / Azure Function).

## Architecture

A single Python script, run on a daily schedule (Azure Function timer
trigger, or cron on an Azure VM):

1. Authenticates to Microsoft Graph API using an Azure AD app
   registration (client-credentials flow), with `Mail.Read` permission
   scoped to the custodian mailbox only via an application access
   policy (not tenant-wide mail access).
2. Lists messages with attachments received since the last successful
   run.
3. For each new attachment: downloads it, computes a file hash, and
   skips it if that hash has already been ingested (idempotency).
4. Parses the file with `pandas`/`openpyxl`, mapping custodian-specific
   columns to a standard internal shape.
5. Validates the parsed data (expected columns present, numeric fields
   actually numeric) before touching the database.
6. Upserts client/account reference data, then inserts a new holdings
   snapshot for that as-of date, all within a single DB transaction per
   file.
7. Records the outcome (success/failure, row count, error) in an
   ingestion log table.
8. On any failure, alerts a designated ops contact (email/Teams) with
   the file name and error; validation failures do not retry
   automatically, transient API/DB errors do (with backoff).

The custodian-specific parsing logic is isolated in its own function/
module so that adding a second custodian later means writing a second
parser, not touching the rest of the pipeline.

Database access uses SQLAlchemy; schema changes are managed with
Alembic migrations.

## Data model

```sql
clients (
  client_id           serial PRIMARY KEY,
  custodian_client_id text UNIQUE NOT NULL,
  display_name        text NOT NULL,
  email                text,               -- filled in manually by staff
  created_at           timestamptz NOT NULL DEFAULT now()
);

accounts (
  account_id            serial PRIMARY KEY,
  client_id             int NOT NULL REFERENCES clients(client_id),
  custodian_account_id  text UNIQUE NOT NULL,
  account_name          text,
  currency              text
);

holdings_snapshot (
  id              bigserial PRIMARY KEY,
  account_id      int NOT NULL REFERENCES accounts(account_id),
  as_of_date      date NOT NULL,
  instrument_id   text NOT NULL,
  instrument_name text,
  quantity        numeric NOT NULL,
  price           numeric NOT NULL,
  market_value    numeric NOT NULL,
  currency        text,
  ingested_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (account_id, as_of_date, instrument_id)
);

ingestion_runs (
  id                 serial PRIMARY KEY,
  run_at             timestamptz NOT NULL DEFAULT now(),
  source_message_id  text,
  file_name          text,
  file_hash          text UNIQUE,
  status             text NOT NULL,   -- 'success' | 'failed'
  rows_loaded        int,
  error_message      text
);
```

Notes:
- `clients` and `accounts` are upserted from the custodian file on
  every run; new accounts appear automatically as the custodian starts
  reporting them.
- `holdings_snapshot` accumulates one row per instrument per account
  per day — this is what gives full historical lookback for later
  questions ("what did I hold in March") and is a prerequisite for any
  future performance calculation, without needing to backfill later.
- `ingestion_runs.file_hash` is the idempotency guard: re-running the
  pipeline against an already-processed file is a safe no-op.

## Error handling

- Each file is loaded inside one DB transaction: all its rows commit,
  or none do. No partial loads.
- Schema validation happens before any DB write. If the custodian
  changes their file format, the pipeline fails loudly and logs the
  error rather than loading malformed data.
- Transient errors (Graph API timeout, DB connection drop) are retried
  with backoff. Validation errors are not retried — they require a
  human to look at the file.
- Every failure triggers an alert (email/Teams) to a designated ops
  contact, including the file name and error detail.

## Testing strategy

- Unit tests for the parser using fixture files, including at least
  one malformed fixture (missing column, empty file) to confirm
  validation catches it.
- Unit tests for the upsert logic asserting that reprocessing the same
  file is a no-op (idempotency).
- An integration test running the full pipeline against a local
  Dockerized PostgreSQL instance with a mocked Graph API client.
- A manual "dry-run" mode that parses and validates a file without
  writing to the database, so a new/changed file can be checked safely
  before trusting the automated path.

## Out of scope for this phase

- The AI agent, retrieval logic, and email-reply drafting.
- Indexing of Outlook emails or SharePoint documents.
- Transaction history and performance return calculations.
- Support for a second custodian or file format.
- The client-facing email intake mailbox (separate from the custodian
  data-feed mailbox used here).

These are addressed in later phases, each to be brainstormed and
spec'd separately.
