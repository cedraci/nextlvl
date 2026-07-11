from __future__ import annotations

import hashlib
import logging
import tempfile
from pathlib import Path

from sqlalchemy.orm import Session

from nextlvl.graph_client import GraphClient
from nextlvl.indexing.chunker import chunk_text
from nextlvl.indexing.embedder import OllamaEmbedder
from nextlvl.indexing.graph_delta_client import DeltaItem, GraphDeltaClient
from nextlvl.indexing.loader import (
    get_existing_content_hash,
    get_sync_state,
    soft_delete_document,
    update_sync_state,
    upsert_document,
)
from nextlvl.indexing.parsers import parse_docx, parse_email_body, parse_pdf, parse_xlsx

logger = logging.getLogger(__name__)

PARSERS_BY_EXTENSION = {
    ".pdf": parse_pdf,
    ".docx": parse_docx,
    ".xlsx": parse_xlsx,
}


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sync_mailbox(
    session: Session,
    delta_client: GraphDeltaClient,
    embedder: OllamaEmbedder,
    alert_client: GraphClient,
    ops_alert_email: str,
    mailbox: str,
) -> None:
    state = get_sync_state(session, "email", mailbox)
    delta_token = state.delta_token if state else None

    try:
        items, new_delta_token = delta_client.sync_mailbox_messages(mailbox, delta_token)
    except Exception as exc:
        logger.exception("Failed to fetch mailbox delta for %s", mailbox)
        try:
            alert_client.send_mail(
                to=ops_alert_email,
                subject=f"Indexing: failed to sync mailbox {mailbox}",
                body=f"Could not fetch changes for mailbox {mailbox}:\n{exc}",
            )
        except Exception:
            logger.exception("Failed to send ops alert for mailbox delta fetch %s", mailbox)
        return

    for item in items:
        _process_mailbox_item(
            session, delta_client, embedder, alert_client, ops_alert_email, mailbox, item
        )

    # The delta token advances once the batch has been fully attempted, even if
    # individual items failed along the way. Per-item failures are caught, logged,
    # and alerted on inside _process_mailbox_item; they are treated as "given up
    # on for this cycle" rather than something that should block the whole mailbox
    # from progressing (a later Graph delta re-sync would otherwise never move on
    # from a single item that could keep failing indefinitely).
    update_sync_state(
        session,
        source_type="email",
        source_owner=mailbox,
        delta_token=new_delta_token,
        status="success",
    )


def _process_mailbox_item(
    session: Session,
    delta_client: GraphDeltaClient,
    embedder: OllamaEmbedder,
    alert_client: GraphClient,
    ops_alert_email: str,
    mailbox: str,
    item: DeltaItem,
) -> None:
    try:
        if item.deleted:
            soft_delete_document(session, "email", item.item_id)
            return

        subject, body = delta_client.download_message(mailbox, item.item_id)
        extracted = parse_email_body(subject=subject, body=body)
        content_hash = _content_hash(extracted.text)

        if get_existing_content_hash(session, "email", item.item_id) == content_hash:
            return

        chunks = chunk_text(extracted.text)
        embeddings = embedder.embed_batch([c.content for c in chunks]) if chunks else []

        upsert_document(
            session,
            source_type="email",
            source_item_id=item.item_id,
            source_owner=mailbox,
            title=subject,
            author=mailbox,
            file_type="email",
            content_hash=content_hash,
            chunks=chunks,
            embeddings=embeddings,
        )
    except Exception as exc:
        # A failure can occur after a pending (uncommitted) write has already
        # been sent to the shared session (e.g. the Document upsert statement
        # succeeds but a subsequent chunk insert raises before the per-item
        # commit in _do_upsert_document runs). Without rolling back here, that
        # pending write would sit in the session and get silently flushed by
        # whatever the next successful commit happens to be, leaving a
        # phantom, unsearchable, never-retried Document row behind. Roll back
        # unconditionally so the session starts clean for the next item.
        session.rollback()
        logger.exception("Failed to index mailbox item %s in %s", item.item_id, mailbox)
        try:
            alert_client.send_mail(
                to=ops_alert_email,
                subject=f"Indexing: failed to index email {item.item_id}",
                body=f"Mailbox {mailbox}, message {item.item_id}:\n{exc}",
            )
        except Exception:
            logger.exception("Failed to send ops alert for mailbox item %s", item.item_id)


def sync_site(
    session: Session,
    delta_client: GraphDeltaClient,
    embedder: OllamaEmbedder,
    alert_client: GraphClient,
    ops_alert_email: str,
    site_id: str,
) -> None:
    state = get_sync_state(session, "sharepoint_file", site_id)
    delta_token = state.delta_token if state else None

    try:
        items, new_delta_token = delta_client.sync_site_drive_items(site_id, delta_token)
    except Exception as exc:
        logger.exception("Failed to fetch SharePoint delta for site %s", site_id)
        try:
            alert_client.send_mail(
                to=ops_alert_email,
                subject=f"Indexing: failed to sync SharePoint site {site_id}",
                body=f"Could not fetch changes for site {site_id}:\n{exc}",
            )
        except Exception:
            logger.exception("Failed to send ops alert for site delta fetch %s", site_id)
        return

    for item in items:
        _process_site_item(
            session, delta_client, embedder, alert_client, ops_alert_email, site_id, item
        )

    # Same "advance regardless of per-item failures" contract as sync_mailbox.
    update_sync_state(
        session,
        source_type="sharepoint_file",
        source_owner=site_id,
        delta_token=new_delta_token,
        status="success",
    )


def _process_site_item(
    session: Session,
    delta_client: GraphDeltaClient,
    embedder: OllamaEmbedder,
    alert_client: GraphClient,
    ops_alert_email: str,
    site_id: str,
    item: DeltaItem,
) -> None:
    try:
        if item.deleted:
            soft_delete_document(session, "sharepoint_file", item.item_id)
            return

        name = item.raw.get("name", "")
        extension = Path(name).suffix.lower()
        parser = PARSERS_BY_EXTENSION.get(extension)
        if parser is None:
            logger.info("Skipping unsupported file type: %s", name)
            return

        content = delta_client.download_drive_item_content(site_id, item.item_id)
        with tempfile.NamedTemporaryFile(suffix=extension, delete=False) as tmp:
            tmp.write(content)
            tmp_path = Path(tmp.name)
        # The `with` block above has exited by this point, so the file handle is
        # fully closed before the parser opens the same path. On Windows a second
        # handle/process cannot always open a file that another handle still has
        # open, so this ordering matters (not just on POSIX where it wouldn't).

        try:
            extracted = parser(tmp_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        content_hash = _content_hash(extracted.text)
        if get_existing_content_hash(session, "sharepoint_file", item.item_id) == content_hash:
            return

        chunks = chunk_text(extracted.text)
        embeddings = embedder.embed_batch([c.content for c in chunks]) if chunks else []

        upsert_document(
            session,
            source_type="sharepoint_file",
            source_item_id=item.item_id,
            source_owner=site_id,
            title=name,
            author=item.raw.get("createdBy", {}).get("user", {}).get("displayName"),
            file_type=extracted.file_type,
            content_hash=content_hash,
            chunks=chunks,
            embeddings=embeddings,
        )
    except Exception as exc:
        # See the matching comment in _process_mailbox_item: without an
        # unconditional rollback here, a pending (uncommitted) write left in
        # the shared session by a mid-upsert failure would be silently
        # flushed by a later, unrelated commit.
        session.rollback()
        logger.exception("Failed to index SharePoint item %s in site %s", item.item_id, site_id)
        try:
            alert_client.send_mail(
                to=ops_alert_email,
                subject=f"Indexing: failed to index file {item.item_id}",
                body=f"Site {site_id}, item {item.item_id}:\n{exc}",
            )
        except Exception:
            logger.exception("Failed to send ops alert for site item %s", item.item_id)


def run_full_sync(
    session: Session,
    delta_client: GraphDeltaClient,
    embedder: OllamaEmbedder,
    alert_client: GraphClient,
    ops_alert_email: str,
) -> None:
    for mailbox in delta_client.list_mail_users():
        try:
            sync_mailbox(session, delta_client, embedder, alert_client, ops_alert_email, mailbox)
        except Exception as exc:
            # sync_mailbox already isolates per-item failures internally, but
            # nothing protects run_full_sync from an exception escaping the
            # whole call (e.g. a DB error from get_sync_state/update_sync_state,
            # which run outside any try/except). Without this, one broken
            # mailbox would abort the entire run and silently skip every
            # remaining mailbox/site, violating the "sources sync
            # independently" design intent.
            session.rollback()
            logger.exception("Failed to sync mailbox %s; continuing with remaining sources", mailbox)
            try:
                alert_client.send_mail(
                    to=ops_alert_email,
                    subject=f"Indexing: mailbox sync {mailbox} failed unexpectedly",
                    body=f"Syncing mailbox {mailbox} raised an unhandled error:\n{exc}",
                )
            except Exception:
                logger.exception("Failed to send ops alert for mailbox sync failure %s", mailbox)

    for site_id in delta_client.list_sharepoint_sites():
        try:
            sync_site(session, delta_client, embedder, alert_client, ops_alert_email, site_id)
        except Exception as exc:
            session.rollback()
            logger.exception("Failed to sync SharePoint site %s; continuing with remaining sources", site_id)
            try:
                alert_client.send_mail(
                    to=ops_alert_email,
                    subject=f"Indexing: SharePoint site sync {site_id} failed unexpectedly",
                    body=f"Syncing site {site_id} raised an unhandled error:\n{exc}",
                )
            except Exception:
                logger.exception("Failed to send ops alert for site sync failure %s", site_id)
