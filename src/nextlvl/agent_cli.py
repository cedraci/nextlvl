from __future__ import annotations

import logging

from nextlvl.agent.drafter import OllamaDrafter
from nextlvl.agent.enquiry_orchestrator import run_full_enquiry_sync
from nextlvl.agent.outcome_checker import check_pending_outcomes
from nextlvl.config import Settings
from nextlvl.db.session import make_session_factory
from nextlvl.graph_client import GraphClient
from nextlvl.indexing.embedder import OllamaEmbedder
from nextlvl.indexing.graph_delta_client import GraphDeltaClient

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def main() -> None:
    settings = Settings.from_env()
    session_factory = make_session_factory(settings.database_url)

    delta_client = GraphDeltaClient(
        tenant_id=settings.graph_tenant_id,
        client_id=settings.graph_client_id,
        client_secret=settings.graph_client_secret,
    )
    embedder = OllamaEmbedder(
        model=settings.ollama_embedding_model, base_url=settings.ollama_base_url
    )
    drafter = OllamaDrafter(
        model=settings.ollama_drafting_model, base_url=settings.ollama_base_url
    )
    alert_client = GraphClient(
        tenant_id=settings.graph_tenant_id,
        client_id=settings.graph_client_id,
        client_secret=settings.graph_client_secret,
        mailbox=settings.alert_sender_mailbox,
    )

    with session_factory() as session:
        run_full_enquiry_sync(
            session, delta_client, embedder, drafter, alert_client, settings.ops_alert_email
        )
        check_pending_outcomes(session, delta_client)
        logger.info("Enquiry agent sync completed")


if __name__ == "__main__":
    main()
