from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta, timezone

from nextlvl.config import Settings
from nextlvl.db.session import make_session_factory
from nextlvl.graph_client import GraphClient
from nextlvl.loader import get_last_successful_run_time
from nextlvl.pipeline import run_pipeline

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the custodian holdings ingestion pipeline")
    parser.add_argument(
        "--dry-run", action="store_true", help="Parse and validate only, do not write to the database"
    )
    args = parser.parse_args()

    settings = Settings.from_env()
    session_factory = make_session_factory(settings.database_url)
    graph_client = GraphClient(
        tenant_id=settings.graph_tenant_id,
        client_id=settings.graph_client_id,
        client_secret=settings.graph_client_secret,
        mailbox=settings.custodian_mailbox,
    )

    with session_factory() as session:
        since = get_last_successful_run_time(session) or (datetime.now(timezone.utc) - timedelta(days=2))
        processed = run_pipeline(
            session,
            graph_client,
            since=since,
            ops_alert_email=settings.ops_alert_email,
            dry_run=args.dry_run,
        )
        logger.info("Processed %d file(s): %s", len(processed), processed)


if __name__ == "__main__":
    main()
