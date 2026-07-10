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

## Testing

Requires Docker (for the ephemeral test PostgreSQL container):

```bash
pytest
```
