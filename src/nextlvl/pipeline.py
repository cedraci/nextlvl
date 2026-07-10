from __future__ import annotations

import logging
import tempfile
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from nextlvl.graph_client import GraphClient
from nextlvl.loader import already_ingested, compute_file_hash, load_holdings, record_failed_run
from nextlvl.parser import ParserValidationError, parse_holdings_file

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

        except ParserValidationError as exc:
            record_failed_run(
                session,
                file_name=attachment.file_name,
                file_hash=None,
                source_message_id=attachment.message_id,
                error_message=str(exc),
            )
            graph_client.send_mail(
                to=ops_alert_email,
                subject=f"Ingestion failed: {attachment.file_name}",
                body=f"Failed to ingest {attachment.file_name} from message {attachment.message_id}:\n{exc}",
            )
        finally:
            tmp_path.unlink(missing_ok=True)

    return processed
