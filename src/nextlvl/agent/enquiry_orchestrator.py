from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from nextlvl.agent.client_matcher import match_client_by_email
from nextlvl.agent.loader import get_existing_enquiry, record_enquiry_and_draft, record_failed_enquiry
from nextlvl.agent.retriever import fetch_latest_holdings, holdings_to_dicts, search_content
from nextlvl.indexing.loader import get_sync_state, update_sync_state

logger = logging.getLogger(__name__)

TRIGGER_CATEGORY = "Draft-Reply"

DRAFT_SYSTEM_PROMPT = (
    "You are drafting an email reply on behalf of an asset management company "
    "employee, to a client enquiry. Write a professional, concise reply using "
    "only the holdings data and document excerpts provided below. Do not "
    "invent figures, account details, or facts that are not present in the "
    "provided context. If the context is insufficient to fully answer the "
    "enquiry, say so plainly rather than guessing. This draft will be "
    "reviewed by a human employee before being sent -- it is not sent "
    "automatically."
)

NO_CLIENT_MATCH_NOTE = (
    "NOTE FOR REVIEWER: I could not identify which client sent this enquiry "
    "from their email address. Please confirm the client's identity before "
    "sending this reply.\n\n"
)


def run_full_enquiry_sync(session, delta_client, embedder, drafter, alert_client, ops_alert_email) -> None:
    for mailbox in delta_client.list_mail_users():
        try:
            sync_enquiries_for_mailbox(
                session, delta_client, embedder, drafter, alert_client, ops_alert_email, mailbox
            )
        except Exception as exc:
            session.rollback()
            logger.exception("Failed to sync enquiries for mailbox %s", mailbox)
            try:
                alert_client.send_mail(
                    to=ops_alert_email,
                    subject=f"Enquiry agent: failed to sync mailbox {mailbox}",
                    body=f"Could not process enquiries for mailbox {mailbox}:\n{exc}",
                )
            except Exception:
                logger.exception("Failed to send ops alert for mailbox %s", mailbox)


def sync_enquiries_for_mailbox(
    session: Session, delta_client, embedder, drafter, alert_client, ops_alert_email: str, mailbox: str
) -> None:
    state = get_sync_state(session, "enquiry_flag", mailbox)
    delta_token = state.delta_token if state else None

    try:
        items, new_delta_token = delta_client.sync_mailbox_messages(mailbox, delta_token)
    except Exception as exc:
        logger.exception("Failed to fetch enquiry delta for %s", mailbox)
        try:
            alert_client.send_mail(
                to=ops_alert_email,
                subject=f"Enquiry agent: failed to sync mailbox {mailbox}",
                body=f"Could not fetch changes for mailbox {mailbox}:\n{exc}",
            )
        except Exception:
            logger.exception("Failed to send ops alert for enquiry delta fetch %s", mailbox)
        return

    for item in items:
        _process_enquiry_item(session, delta_client, embedder, drafter, alert_client, ops_alert_email, mailbox, item)

    update_sync_state(
        session, source_type="enquiry_flag", source_owner=mailbox, delta_token=new_delta_token, status="success"
    )


def _process_enquiry_item(session, delta_client, embedder, drafter, alert_client, ops_alert_email, mailbox, item) -> None:
    client = None
    try:
        if item.deleted:
            return

        categories = item.raw.get("categories", [])
        if TRIGGER_CATEGORY not in categories:
            return

        if get_existing_enquiry(session, mailbox, item.item_id) is not None:
            return

        sender_email = item.raw.get("from", {}).get("emailAddress", {}).get("address", "")
        client = match_client_by_email(session, sender_email)

        holdings_dicts: list[dict] = []
        if client is not None:
            snapshots = fetch_latest_holdings(session, client.client_id)
            holdings_dicts = holdings_to_dicts(snapshots)

        subject, body = delta_client.download_message(mailbox, item.item_id)
        enquiry_text = f"Subject: {subject}\n\n{body}"

        chunks = search_content(session, embedder, enquiry_text)

        user_prompt = _build_user_prompt(enquiry_text, client, holdings_dicts, chunks)
        draft_text = drafter.draft_reply(system_prompt=DRAFT_SYSTEM_PROMPT, user_prompt=user_prompt)

        if client is None:
            draft_text = NO_CLIENT_MATCH_NOTE + draft_text

        draft_message_id = delta_client.create_draft_reply(mailbox, item.item_id, draft_text)

        record_enquiry_and_draft(
            session,
            mailbox=mailbox,
            source_message_id=item.item_id,
            client_id=client.client_id if client is not None else None,
            status="drafted" if client is not None else "no_client_match",
            retrieved_holdings=holdings_dicts,
            retrieved_chunk_ids=[c.chunk_id for c in chunks],
            draft_text=draft_text,
            model_used=drafter.model,
            draft_message_id=draft_message_id,
        )
    except Exception as exc:
        session.rollback()
        logger.exception("Failed to process enquiry %s in %s", item.item_id, mailbox)
        try:
            record_failed_enquiry(
                session,
                mailbox=mailbox,
                source_message_id=item.item_id,
                client_id=client.client_id if client is not None else None,
                error_message=str(exc),
            )
        except Exception:
            session.rollback()
            logger.exception("Failed to record failed-enquiry audit row for %s", item.item_id)
        try:
            alert_client.send_mail(
                to=ops_alert_email,
                subject=f"Enquiry agent: failed to draft reply for {item.item_id}",
                body=f"Mailbox {mailbox}, message {item.item_id}:\n{exc}",
            )
        except Exception:
            logger.exception("Failed to send ops alert for enquiry %s", item.item_id)


def _build_user_prompt(enquiry_text: str, client, holdings_dicts: list[dict], chunks: list) -> str:
    parts = [f"Client enquiry:\n{enquiry_text}", ""]

    if client is not None:
        parts.append(f"Client: {client.display_name}")
    else:
        parts.append("Client: could not be identified from the sender's email address.")
    parts.append("")

    if holdings_dicts:
        parts.append("Current holdings:")
        for h in holdings_dicts:
            parts.append(
                f"- {h['instrument_name']} ({h['instrument_id']}): "
                f"{h['quantity']} units @ {h['price']} {h['currency']}, "
                f"market value {h['market_value']} {h['currency']} as of {h['as_of_date']}"
            )
    else:
        parts.append("Current holdings: no holdings data available.")
    parts.append("")

    if chunks:
        parts.append("Relevant document excerpts:")
        for chunk in chunks:
            parts.append(f"- {chunk.content}")
    else:
        parts.append("Relevant document excerpts: none found.")

    return "\n".join(parts)
