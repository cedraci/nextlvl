from __future__ import annotations

import logging
import tempfile
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from nextlvl.graph_client import GraphClient
from nextlvl.loader import already_ingested, compute_file_hash, load_holdings, record_failed_run
from nextlvl.parser import parse_holdings_file

logger = logging.getLogger(__name__)


def run_pipeline(
    session: Session,
    graph_client: GraphClient,
    *,
    since: datetime,
    ops_alert_email: str,
    dry_run: bool = False,
) -> list[str]:
    processed: list[str] = []
    attachments = graph_client.list_new_attachments(since=since)

    for attachment in attachments:
        with tempfile.NamedTemporaryFile(suffix=Path(attachment.file_name).suffix, delete=False) as tmp:
            tmp.write(attachment.content)
            tmp_path = Path(tmp.name)

        try:
            file_hash = compute_file_hash(tmp_path)

            if already_ingested(session, file_hash):
                logger.info("Skipping already-ingested file: %s", attachment.file_name)
                continue

            rows = parse_holdings_file(tmp_path)

            if dry_run:
                logger.info("Dry run: %s parsed %d rows, not written", attachment.file_name, len(rows))
                processed.append(attachment.file_name)
                continue

            load_holdings(
                session,
                rows,
                file_name=attachment.file_name,
                file_hash=file_hash,
                source_message_id=attachment.message_id,
            )
            processed.append(attachment.file_name)

        except Exception as exc:
            # Broad net by design: a validation failure (ParserValidationError),
            # a DB error surfaced after load_holdings exhausts its retries, a
            # transient GraphAuthError, or any other unexpected failure while
            # processing this one attachment must not crash the whole batch run
            # or skip the ops alert/failure record. Per the design spec, every
            # failure gets an alert and a logged ingestion_runs row, and other
            # attachments in this run must still be processed.
            logger.exception("Failed to process attachment %s", attachment.file_name)

            try:
                record_failed_run(
                    session,
                    file_name=attachment.file_name,
                    file_hash=None,
                    source_message_id=attachment.message_id,
                    error_message=str(exc),
                )
            except Exception:
                logger.exception(
                    "Failed to record failed ingestion run for %s", attachment.file_name
                )

            try:
                graph_client.send_mail(
                    to=ops_alert_email,
                    subject=f"Ingestion failed: {attachment.file_name}",
                    body=f"Failed to ingest {attachment.file_name} from message {attachment.message_id}:\n{exc}",
                )
            except Exception:
                logger.exception(
                    "Failed to send ops alert email for %s", attachment.file_name
                )
        finally:
            tmp_path.unlink(missing_ok=True)

    return processed
