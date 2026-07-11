"""enquiry agent schema

Revision ID: 0003
Revises: 0002
Create Date: 2026-07-11
"""
from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE enquiries (
          id                 serial PRIMARY KEY,
          mailbox            text NOT NULL,
          source_message_id  text NOT NULL,
          client_id          int REFERENCES clients(client_id),
          status             text NOT NULL,
          created_at         timestamptz NOT NULL DEFAULT now(),
          processed_at       timestamptz,
          UNIQUE (mailbox, source_message_id)
        )
        """
    )

    op.execute(
        """
        CREATE TABLE enquiry_drafts (
          id                   serial PRIMARY KEY,
          enquiry_id           int NOT NULL REFERENCES enquiries(id),
          retrieved_holdings   jsonb,
          retrieved_chunk_ids  int[],
          draft_text           text NOT NULL,
          model_used           text NOT NULL,
          draft_message_id     text NOT NULL,
          outcome              text NOT NULL DEFAULT 'pending',
          outcome_checked_at   timestamptz,
          created_at           timestamptz NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE enquiry_drafts")
    op.execute("DROP TABLE enquiries")
